"""Watch list (`drrepo watch`): repositories to re-audit on demand, with score drops flagged.

The list is `watchlist.json` beside the report store (`reports/` by default): a
JSON list of repository names as `RepoRef.full_name` gives them (`owner/repo`,
`gitlab.com/group/repo`, or a local path). `drrepo watch run` audits each one
through the batch runner (`batch.run_batch`), so the circuit breaker and lookup
cache are shared, and compares it with its previous run in score history. A
repository whose overall score, or any category's, fell by at least `max_drop`
is flagged; the CLI exits 3 when one is, so a scheduled task can alert on it.

Runs are deterministic unless asked otherwise: the same commit then scores the
same, so a drop means the code changed, not a model's mood. Score history
compares a run only with earlier runs of the same mode (`report.history.run_mode`),
so a deterministic watch run is never measured against an LLM-judged audit.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from drrepo.config import Config
from drrepo.log import logger
from drrepo.models import RepoRef
from drrepo.usage import ledger_path

if TYPE_CHECKING:
    from drrepo.batch import BatchResult

WATCH_FILE = "watchlist.json"
_lock = threading.Lock()


def watch_path(config: Config) -> Path:
    """`watchlist.json` beside the score history (`reports/` unless STORE_PATH moves it)."""
    return ledger_path(config).with_name(WATCH_FILE)


def load(path: Path) -> list[str]:
    """The watched repositories, in the order added. A missing or unreadable file is
    an empty list (logged), never an error: the list is a convenience."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        logger.warning(f"Watch list {path} not read ({type(e).__name__}: {e})")
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, str) and item]


def _save(path: Path, repos: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(repos, f, indent=2)
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _key(name: str) -> str:
    """GitHub, GitLab and Bitbucket names are case-insensitive; local paths are kept
    (decided on the text: a watched folder may since have moved)."""
    return name if Path(name).is_absolute() else name.lower()


def add(path: Path, repos: list[str]) -> list[str]:
    """Add `repos` (anything `RepoRef.parse` takes); returns the names newly added.

    Raises:
        ValueError: one of them isn't a repository (nothing is added).
    """
    names = [RepoRef.parse(repo).full_name for repo in repos]
    with _lock:
        current = load(path)
        known = {_key(name) for name in current}
        added = []
        for name in names:
            if _key(name) not in known:
                known.add(_key(name))
                added.append(name)
        if added:
            _save(path, current + added)
    return added


def remove(path: Path, repos: list[str]) -> list[str]:
    """Remove `repos`; returns the names removed (unknown ones are ignored)."""
    wanted = set()
    for repo in repos:
        try:
            wanted.add(_key(RepoRef.parse(repo).full_name))
        except ValueError:
            # Not parseable any more (a watched folder since moved or deleted): match
            # the text as `add` stored it, as given and as an absolute path.
            text = repo.strip()
            wanted.add(_key(text))
            wanted.add(_key(str(Path(text).expanduser().absolute())))  # lexical: no resolve
    with _lock:
        current = load(path)
        kept = [name for name in current if _key(name) not in wanted]
        removed = [name for name in current if _key(name) in wanted]
        if removed:
            _save(path, kept)
    return removed


@dataclass(frozen=True)
class WatchRow:
    repo: str
    score: float | None
    delta: float | None  # overall change since the previous recorded run
    worst_category: str | None  # the category that fell most, if any fell
    worst_delta: float | None
    dropped: bool  # overall or a category fell by at least max_drop
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "repository": self.repo,
            "score": self.score,
            "delta": self.delta,
            "worst_category": self.worst_category,
            "worst_delta": self.worst_delta,
            "dropped": self.dropped,
            "error": self.error,
        }


def check(names: list[str], results: list[BatchResult], max_drop: float) -> list[WatchRow]:
    """One row per watched repository (`results` in the same order as `names`)."""
    rows = []
    for name, result in zip(names, results, strict=True):
        if result.report is None:
            rows.append(WatchRow(name, None, None, None, None, False, result.error))
            continue
        history = result.report.get("score_history") or {}
        delta = history.get("overall_score_delta")
        categories = {
            k: v
            for k, v in (history.get("category_score_deltas") or {}).items()
            if isinstance(v, int | float)
        }
        worst = min(categories, key=lambda k: categories[k], default=None)
        worst_delta = categories[worst] if worst is not None else None
        fell = [d for d in (delta, worst_delta) if isinstance(d, int | float)]
        rows.append(
            WatchRow(
                repo=name,
                score=result.score,
                delta=delta,
                worst_category=worst if worst_delta is not None and worst_delta < 0 else None,
                worst_delta=worst_delta if worst_delta is not None and worst_delta < 0 else None,
                dropped=any(d <= -max_drop for d in fell),
            )
        )
    return rows
