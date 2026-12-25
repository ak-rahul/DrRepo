"""Where runs and reports are kept: a `ReportStore`.

Two implementations behind one protocol, chosen by `STORE_BACKEND`:

- `JsonFileStore` (`json`, the default): `reports/history.json`, scores only,
  20 runs per repository, plus the latest full report of the 20 most recently
  analyzed repositories in `reports/latest/`.
- `SQLiteStore` (`sqlite`): one database file with every run's scores *and* full
  report (200 runs per repository), which several processes can share. SQLite serializes writers
  itself (WAL mode, a busy timeout), and every call opens its own connection, so
  one store is safe across threads.

History is a convenience: `attach_history` never lets a failed write fail a
finished analysis. A run record is the same dict in both stores (see
`history.run_record`); `runs()` returns them oldest first.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol

from drrepo import paths
from drrepo.config import Config
from drrepo.log import logger
from drrepo.models import RepoRef
from drrepo.report.history import (
    DEFAULT_HISTORY_PATH,
    comparable_runs,
    compute_deltas,
    load_history,
    normalize_repo_key,
    record_run,
    repo_key,
    run_record,
    same_repo,
)

DEFAULT_SQLITE_PATH = Path("reports") / "drrepo.db"
SQLITE_MAX_RUNS_PER_REPO = 200
_BUSY_TIMEOUT_SECONDS = 15.0
_SCHEMA_VERSION = 1


class ReportStore(Protocol):
    """Score history and full reports (where kept)."""

    def runs(self, repo: str | None = None) -> list[dict[str, Any]]:
        """Run records, oldest first: all of them, or one repository's (`repo_key`)."""

    def record(self, report: dict[str, Any]) -> None:
        """Append a finished run. Raises OSError (or sqlite3.Error) if it can't be written."""

    def latest_report(self, repo: str) -> dict[str, Any] | None:
        """The newest full report for a repository, if this store keeps reports."""

    def recent_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        """Repositories whose latest report this store keeps, newest first:
        `{"repository": "owner/name", "overall_score", "generated_at"}`."""


# Latest full report per repository, for the most recently analyzed ones.
JSON_STORE_LATEST_REPORTS = 20


class JsonFileStore:
    """Scores in a JSON file (`history.py`), the latest reports as files."""

    def __init__(self, path: Path = DEFAULT_HISTORY_PATH) -> None:
        self.path = Path(path)

    def __repr__(self) -> str:
        return f"JsonFileStore({str(self.path)!r})"

    def runs(self, repo: str | None = None) -> list[dict[str, Any]]:
        history = load_history(self.path)
        return history if repo is None else [r for r in history if same_repo(r, repo)]

    @property
    def latest_dir(self) -> Path:
        return self.path.parent / "latest"

    def _latest_file(self, repo: str) -> Path:
        digest = hashlib.sha256(normalize_repo_key(repo).encode()).hexdigest()[:24]
        return self.latest_dir / f"{digest}.json"

    def record(self, report: dict[str, Any]) -> None:
        record_run(report, self.path)
        try:
            self._keep_latest(report)
        except OSError as e:  # the scores are recorded; the copy is a convenience
            logger.warning(f"Latest report not kept ({type(e).__name__}: {e})")

    def _keep_latest(self, report: dict[str, Any]) -> None:
        target = self._latest_file(repo_key(report["repository"]))
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        partial.write_text(json.dumps(report, default=str), encoding="utf-8")
        partial.replace(target)
        kept = sorted(self.latest_dir.glob("*.json"), key=_mtime, reverse=True)
        for old in kept[JSON_STORE_LATEST_REPORTS:]:
            with contextlib.suppress(OSError):
                old.unlink()

    def latest_report(self, repo: str) -> dict[str, Any] | None:
        return _read_report(self._latest_file(repo))

    def recent_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        if not self.latest_dir.is_dir():
            return []
        found = []
        for path in sorted(self.latest_dir.glob("*.json"), key=_mtime, reverse=True):
            report = _read_report(path)
            summary = _summary(report) if report is not None else None
            if summary is not None:
                found.append(summary)
            if len(found) >= limit:
                break
        return found


# Every query compares a stored repo_key as `normalize_repo_key` does: hosted URLs
# case-insensitively, a local repository's `file:` URL exactly. The expression is
# written out in each query (literal SQL, no string building), and it must stay
# identical to the index's for the index to serve it:
#   (CASE WHEN lower(substr(repo_key, 1, 5)) = 'file:' THEN repo_key ELSE lower(repo_key) END)


class SQLiteStore:
    """Runs and full reports in one SQLite database."""

    def __init__(
        self, path: Path = DEFAULT_SQLITE_PATH, max_runs_per_repo: int = SQLITE_MAX_RUNS_PER_REPO
    ) -> None:
        self.path = Path(path)
        self.max_runs_per_repo = max_runs_per_repo
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    repo_key TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    commit_sha TEXT,
                    overall_score REAL,
                    record TEXT NOT NULL,
                    report TEXT
                );
                -- Every lookup matches the key expression: only an index on that exact
                -- expression serves it (the older ones never do).
                DROP INDEX IF EXISTS runs_by_repo;
                DROP INDEX IF EXISTS runs_by_repo_key;
                CREATE INDEX IF NOT EXISTS runs_by_key ON runs (
                    (CASE WHEN lower(substr(repo_key, 1, 5)) = 'file:' THEN repo_key ELSE lower(repo_key) END), id
                );
                """
            )
            db.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(_SCHEMA_VERSION),),
            )

    def __repr__(self) -> str:
        return f"SQLiteStore({str(self.path)!r})"

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=_BUSY_TIMEOUT_SECONDS)
        db.row_factory = sqlite3.Row
        try:
            with db:  # commits, or rolls back on an exception
                yield db
        finally:
            db.close()

    def runs(self, repo: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as db:
            if repo is None:
                rows = db.execute("SELECT id, record FROM runs ORDER BY id").fetchall()
            else:
                rows = db.execute(
                    "SELECT id, record FROM runs WHERE (CASE WHEN lower(substr(repo_key, 1, 5)) = 'file:' THEN repo_key ELSE lower(repo_key) END) = ?"
                    " ORDER BY id",
                    (normalize_repo_key(repo),),
                ).fetchall()
        return [{**json.loads(row["record"]), "run_id": row["id"]} for row in rows]

    def record(self, report: dict[str, Any]) -> None:
        entry = run_record(report)
        with self._connect() as db:
            db.execute(
                "INSERT INTO runs (repo_key, timestamp, commit_sha, overall_score, record, report)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    entry["repo_key"],
                    entry["timestamp"],
                    entry["commit_sha"],
                    entry["overall_score"],
                    json.dumps(entry),
                    json.dumps(report, default=str),
                ),
            )
            db.execute(
                "DELETE FROM runs WHERE (CASE WHEN lower(substr(repo_key, 1, 5)) = 'file:' THEN repo_key ELSE lower(repo_key) END) = ?"
                " AND id NOT IN (SELECT id FROM runs"
                " WHERE (CASE WHEN lower(substr(repo_key, 1, 5)) = 'file:' THEN repo_key ELSE lower(repo_key) END) = ?"
                " ORDER BY id DESC LIMIT ?)",
                (entry["repo_key"], entry["repo_key"], self.max_runs_per_repo),
            )

    def latest_report(self, repo: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT report FROM runs WHERE (CASE WHEN lower(substr(repo_key, 1, 5)) = 'file:' THEN repo_key ELSE lower(repo_key) END) = ?"
                " AND report IS NOT NULL"
                " ORDER BY id DESC LIMIT 1",
                (normalize_repo_key(repo),),
            ).fetchone()
        return json.loads(row["report"]) if row else None

    def recent_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT record FROM runs WHERE id IN ("
                " SELECT max(id) FROM runs WHERE report IS NOT NULL GROUP BY"
                " (CASE WHEN lower(substr(repo_key, 1, 5)) = 'file:' THEN repo_key ELSE lower(repo_key) END))"
                " ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        found = []
        for row in rows:
            record = json.loads(row["record"])
            try:
                name = RepoRef.parse(str(record.get("repo_key", ""))).full_name
            except ValueError:
                continue
            found.append(
                {
                    "repository": name,
                    "overall_score": record.get("overall_score"),
                    "generated_at": record.get("timestamp"),
                }
            )
        return found


def store_path(config: Config) -> Path:
    """STORE_PATH, or the backend's file in the data folder (`drrepo.paths.state_dir`)."""
    if config.store_path:
        return Path(config.store_path)
    default = DEFAULT_SQLITE_PATH if config.store_backend == "sqlite" else DEFAULT_HISTORY_PATH
    return paths.state_dir(config.data_dir) / default.name


def open_store(config: Config) -> ReportStore:
    """The store `STORE_BACKEND` / `STORE_PATH` name (JSON history by default)."""
    if config.store_backend == "sqlite":
        return SQLiteStore(store_path(config))
    return JsonFileStore(store_path(config))


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _read_report(path: Path) -> dict[str, Any] | None:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return report if isinstance(report, dict) else None


def _summary(report: dict[str, Any]) -> dict[str, Any] | None:
    try:
        name = RepoRef.parse(str((report.get("repository") or {}).get("url", ""))).full_name
    except ValueError:
        return None
    return {
        "repository": name,
        "overall_score": report.get("overall_score"),
        "generated_at": report.get("generated_at"),
    }


def attach_history(report: dict[str, Any], store: ReportStore) -> dict[str, Any]:
    """Attach score deltas vs. this repository's previous run (`report["score_history"]`),
    then record this run. Mutates and returns `report`.

    If history can't be read or written (read-only volume, lock timeout, a
    locked database), the finished report is still returned.
    """
    key = repo_key(report["repository"])
    try:
        previous = store.runs(key)
    except (OSError, sqlite3.Error) as e:
        logger.warning(f"Score history not read ({type(e).__name__}: {e})")
        previous = []
    # Only a run of the same mode: an LLM-judged score against a deterministic one
    # moves for reasons the code didn't (`run_mode`).
    previous = comparable_runs(report, previous)
    deltas = compute_deltas(report, previous[-1]) if previous else None
    if deltas is not None:
        report["score_history"] = deltas
    try:
        store.record(report)
    except (OSError, sqlite3.Error) as e:
        logger.warning(f"Score history not recorded ({type(e).__name__}: {e})")
    return report
