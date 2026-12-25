"""Dependency vulnerability + license audit via OSV.dev and deps.dev.

Reads manifests/lockfiles already in the clone (see `manifests.py`), never
installs anything. Five lookups, each bounded and cached:
1. OSV `querybatch` -> vulnerability ids per exact package version;
2. OSV `vulns/{id}` -> summary, severity, fixed versions (capped);
3. deps.dev version -> declared license and upstream deprecation (no batch
   endpoint, capped; one request serves both);
4. deps.dev package -> the newest release date, for "no release in years";
5. GitHub GraphQL -> whether each runtime package's source repository (from
   deps.dev's SOURCE_REPO link) is archived: one batched query, only with a
   GitHub token (deps.dev has no archived flag).

`data` schema (status OK):
    packages_checked: int, dev_packages: int, unpinned: [name], manifests: [path],
    unsupported: [path]   (dependency files of formats DrRepo can't read),
    packages: [{ecosystem, name, version, scope: "runtime" | "dev"}],
    license_policy: {deny: [spdx], allow: [spdx]}   (from config; empty = built-in heuristic)
    vulnerabilities: [{package, ecosystem, version, dev, vuln_id, summary, severity,
                       aliases, fixed_versions, imported_in}],
    licenses: [{package, ecosystem, version, license}]
    maintenance: [{package, ecosystem, version, deprecated, deprecated_reason,
                   last_release, days_since_release, latest_version,
                   source_repo: "owner/name" | None, archived: bool | None}]   (runtime only)

`days_since_release` is computed at collection time, so the analyst stays a
pure function of this data.

`imported_in` is the number of source files that import the package directly
(None for dev tooling or ecosystems without import detection). Zero usually
means a transitive dependency, which is still reachable through its parent, so
it informs triage and never changes a severity.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from drrepo import cancellation
from drrepo.config import Config
from drrepo.log import logger
from drrepo.models import CollectorResult, CollectorStatus
from drrepo.recon.files import iter_repo_files, read_text_file
from drrepo.recon.manifests import Package, discover, normalize_pypi_name
from drrepo.untrusted import one_line

NAME = "dependency_audit"

OSV_BATCH_URL = "https://api.osv.dev/v1/querybatch"
OSV_VULN_URL = "https://api.osv.dev/v1/vulns/{id}"
DEPS_DEV_URL = "https://api.deps.dev/v3/systems/{system}/packages/{name}/versions/{version}"
DEPS_DEV_PACKAGE_URL = "https://api.deps.dev/v3/systems/{system}/packages/{name}"
_DEPS_DEV_SYSTEM = {"PyPI": "pypi", "npm": "npm", "Go": "go", "crates.io": "cargo"}

MAX_PACKAGES = 500
_OSV_BATCH_SIZE = 500  # API limit is 1000 queries per request
MAX_VULN_DETAIL_LOOKUPS = 40
MAX_LICENSE_LOOKUPS = 30
MAX_MAINTENANCE_LOOKUPS = 30
GITHUB_GRAPHQL_URL = "https://api.github.com/graphql"
# Repositories one GraphQL request asks about (each is one aliased field).
_ARCHIVED_BATCH_SIZE = 50
# A GitHub repository as deps.dev names it: github.com/owner/name.
_GITHUB_PROJECT = re.compile(
    r"^github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100})\Z"
)


# --------------------------------------------------------------- cache ---

_MISSING = object()
CACHE_FILE_VERSION = 2  # 2: version answers carry source_repo; archived answers
MAX_CACHE_FILE_BYTES = 64 * 1024 * 1024


def _is_str_tuple(key: Any, size: int) -> bool:
    return isinstance(key, tuple) and len(key) == size and all(isinstance(k, str) for k in key)


def _optional_dict(value: Any) -> bool:
    return value is None or isinstance(value, dict)


# What each kind may hold, checked when a cache file is read: the file sits in
# `reports/` and is only as trusted as that folder, so a malformed entry is
# dropped rather than handed to the code that reads answers.
_KINDS: dict[str, tuple[Any, Any]] = {
    "osv": (
        lambda k: _is_str_tuple(k, 3),
        lambda v: isinstance(v, list) and all(isinstance(i, str) for i in v),
    ),
    "vuln": (lambda k: isinstance(k, str), lambda v: isinstance(v, dict)),
    "version": (lambda k: _is_str_tuple(k, 3), _optional_dict),
    "package": (lambda k: _is_str_tuple(k, 2), _optional_dict),
    "archived": (
        lambda k: isinstance(k, str) and _GITHUB_PROJECT.match(f"github.com/{k}") is not None,
        lambda v: isinstance(v, bool),
    ),
}


class _Entries:
    """One kind of cached answer: expires after `ttl` seconds, oldest dropped past `cap`.
    Not locked: `DependencyLookupCache` holds its lock around every call."""

    def __init__(self, ttl: float | None, cap: int | None) -> None:
        self._data: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._ttl, self._cap = ttl, cap

    def get(self, key: Any) -> Any:
        entry = self._data.get(key)
        if entry is None:
            return _MISSING
        stored, value = entry
        if self._ttl is not None and time.monotonic() - stored > self._ttl:
            del self._data[key]
            return _MISSING
        return value

    def set(self, key: Any, value: Any, stored: float | None = None) -> None:
        self._data[key] = (time.monotonic() if stored is None else stored, value)
        self._data.move_to_end(key)
        while self._cap is not None and len(self._data) > self._cap:
            self._data.popitem(last=False)

    def __len__(self) -> int:
        return len(self._data)

    def dump(self) -> list[list[Any]]:
        """Unexpired entries, oldest first, as `[key, wall-clock time stored, value]`."""
        now, wall = time.monotonic(), time.time()
        return [
            [list(key) if isinstance(key, tuple) else key, wall - (now - stored), value]
            for key, (stored, value) in self._data.items()
            if self._ttl is None or now - stored <= self._ttl
        ]

    def restore(self, rows: Any, key_ok: Any, value_ok: Any) -> int:
        """Add `dump()` rows that are well formed and unexpired; returns how many."""
        if not isinstance(rows, list):
            return 0
        now, wall, added = time.monotonic(), time.time(), 0
        for row in rows:
            if not (isinstance(row, list) and len(row) == 3):
                continue
            raw, when, value = row
            key = tuple(raw) if isinstance(raw, list) else raw
            if not (isinstance(when, int | float) and key_ok(key) and value_ok(value)):
                continue
            age = wall - when
            if age < 0 or (self._ttl is not None and age > self._ttl):
                continue  # expired, or stamped in the future
            self.set(key, value, stored=now - age)
            added += 1
        return added


class DependencyLookupCache:
    """Thread-safe in-memory cache for OSV and deps.dev lookups.

    Injected explicitly, never global: fresh per CLI run, or one long-lived
    instance owned by `AnalysisService` so a popular package looked up by one
    analysis is a free hit for the next. Answers expire after `ttl_seconds` (a
    new advisory must reach a long-running service) and each kind keeps at most
    `max_entries`; None means no limit. Only definite answers are stored: a
    network error or a 5xx is looked up again next time.
    """

    def __init__(self, *, ttl_seconds: float | None = None, max_entries: int | None = None):
        self._osv = _Entries(ttl_seconds, max_entries)
        self._vuln = _Entries(ttl_seconds, max_entries)
        # deps.dev answers; None records "not covered" (a 404) so it isn't repeated.
        self._version = _Entries(ttl_seconds, max_entries)
        self._package = _Entries(ttl_seconds, max_entries)
        # GitHub: whether "owner/name" is archived.
        self._archived = _Entries(ttl_seconds, max_entries)
        self._lock = threading.Lock()
        self._writes = 0  # answers stored since the cache was created or last saved

    def _kinds(self) -> dict[str, _Entries]:
        return {
            "osv": self._osv,
            "vuln": self._vuln,
            "version": self._version,
            "package": self._package,
            "archived": self._archived,
        }

    @property
    def changed(self) -> bool:
        """Whether an answer was stored since the cache was created or last saved."""
        with self._lock:
            return self._writes > 0

    def save(self, path: Path) -> None:
        """Write the unexpired answers to `path` atomically (a temp file renamed
        into place), so separate CLI runs within the TTL share lookups."""
        with self._lock:
            document = {
                "format": CACHE_FILE_VERSION,
                **{kind: entries.dump() for kind, entries in self._kinds().items()},
            }
            self._writes = 0
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(document, f, separators=(",", ":"), allow_nan=False)
            Path(tmp).replace(path)
        except BaseException:
            with contextlib.suppress(OSError):
                Path(tmp).unlink()
            raise

    def load(self, path: Path) -> int:
        """Add the answers `save` wrote to `path`; returns how many were kept.

        A missing, oversized, unreadable or malformed file adds nothing, and
        malformed or expired entries are skipped: a cache must never fail a run.
        """
        try:
            if path.is_symlink() or path.stat().st_size > MAX_CACHE_FILE_BYTES:
                return 0
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        if not isinstance(document, dict) or document.get("format") != CACHE_FILE_VERSION:
            return 0
        with self._lock:
            return sum(
                entries.restore(document.get(kind), *_KINDS[kind])
                for kind, entries in self._kinds().items()
            )

    def get_osv(self, key: Package) -> list[str] | None:
        """Cached vulnerability ids for `key`, or None on a miss."""
        with self._lock:
            ids = self._osv.get(key)
            return None if ids is _MISSING else list(ids)

    def set_osv(self, key: Package, vuln_ids: list[str]) -> None:
        with self._lock:
            self._osv.set(key, list(vuln_ids))
            self._writes += 1

    def get_vuln(self, vuln_id: str) -> dict[str, Any] | None:
        with self._lock:
            record = self._vuln.get(vuln_id)
            return None if record is _MISSING else record

    def set_vuln(self, vuln_id: str, record: dict[str, Any]) -> None:
        with self._lock:
            self._vuln.set(vuln_id, record)
            self._writes += 1

    def get_version_meta(self, key: Package) -> tuple[bool, dict[str, Any] | None]:
        """`(was_cached, metadata)`; a cached None (not covered) is distinct from a miss."""
        with self._lock:
            value = self._version.get(key)
            return (False, None) if value is _MISSING else (True, value)

    def set_version_meta(self, key: Package, meta: dict[str, Any] | None) -> None:
        with self._lock:
            self._version.set(key, meta)
            self._writes += 1

    def get_package_meta(self, key: tuple[str, str]) -> tuple[bool, dict[str, Any] | None]:
        with self._lock:
            value = self._package.get(key)
            return (False, None) if value is _MISSING else (True, value)

    def set_package_meta(self, key: tuple[str, str], meta: dict[str, Any] | None) -> None:
        with self._lock:
            self._package.set(key, meta)
            self._writes += 1

    def get_archived(self, repo: str) -> bool | None:
        """Whether GitHub repository `repo` ("owner/name") is archived, or None on a miss."""
        with self._lock:
            value = self._archived.get(repo)
            return None if value is _MISSING else bool(value)

    def set_archived(self, repo: str, archived: bool) -> None:
        with self._lock:
            self._archived.set(repo, archived)
            self._writes += 1

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "osv_entries": len(self._osv),
                "vuln_entries": len(self._vuln),
                "version_entries": len(self._version),
                "package_entries": len(self._package),
                "archived_entries": len(self._archived),
            }


# ------------------------------------------------------------- lookups ---


def query_osv_ids(
    client: httpx.Client, packages: list[Package], cache: DependencyLookupCache | None = None
) -> dict[Package, list[str]]:
    """Vulnerability ids per package. Raises httpx.HTTPError on API failure."""
    result: dict[Package, list[str]] = {}
    to_query: list[Package] = []
    for pkg in packages:
        cached = cache.get_osv(pkg) if cache else None
        if cached is not None:
            result[pkg] = cached
        else:
            to_query.append(pkg)

    for start in range(0, len(to_query), _OSV_BATCH_SIZE):
        chunk = to_query[start : start + _OSV_BATCH_SIZE]
        queries = [{"package": {"name": n, "ecosystem": e}, "version": v} for e, n, v in chunk]
        cancellation.check()  # a cancelled run stops between lookups
        resp = client.post(OSV_BATCH_URL, json={"queries": queries})
        resp.raise_for_status()
        results = resp.json().get("results", [])
        # One result per query, in order. A length mismatch would silently
        # pair findings with the wrong package, so fail loudly instead.
        for pkg, entry in zip(chunk, results, strict=True):
            ids = [v["id"] for v in (entry or {}).get("vulns", []) if v.get("id")]
            result[pkg] = ids
            if cache:
                cache.set_osv(pkg, ids)
    return result


def _severity_from_record(record: dict[str, Any]) -> str | None:
    db = record.get("database_specific") or {}
    raw = str(db.get("severity") or "").lower()
    return {
        "critical": "critical",
        "high": "high",
        "moderate": "medium",
        "medium": "medium",
        "low": "low",
    }.get(raw)


def _fixed_versions(record: dict[str, Any], ecosystem: str, name: str) -> list[str]:
    norm = normalize_pypi_name(name) if ecosystem == "PyPI" else name
    fixed: list[str] = []
    for affected in record.get("affected", []) or []:
        pkg = affected.get("package") or {}
        pkg_name = pkg.get("name", "")
        if pkg.get("ecosystem") != ecosystem:
            continue
        if (normalize_pypi_name(pkg_name) if ecosystem == "PyPI" else pkg_name) != norm:
            continue
        for rng in affected.get("ranges", []) or []:
            if rng.get("type") == "GIT":  # a commit hash, not a release to upgrade to
                continue
            fixed.extend(ev["fixed"] for ev in rng.get("events", []) if "fixed" in ev)
    return list(dict.fromkeys(fixed))


def fetch_vuln_record(
    client: httpx.Client, vuln_id: str, cache: DependencyLookupCache | None = None
) -> dict[str, Any] | None:
    cached = cache.get_vuln(vuln_id) if cache else None
    if cached is not None:
        return cached
    try:
        cancellation.check()  # a cancelled run stops between lookups
        resp = client.get(OSV_VULN_URL.format(id=quote(vuln_id, safe="")))
        if resp.status_code != 200:
            return None
        record: dict[str, Any] = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.warning(f"OSV detail lookup failed for {vuln_id}: {e}")
        return None
    if cache:
        cache.set_vuln(vuln_id, record)
    return record


def build_vulnerabilities(
    client: httpx.Client,
    ids_by_package: dict[Package, list[str]],
    cache: DependencyLookupCache | None = None,
    dev_packages: set[Package] | None = None,
) -> list[dict[str, Any]]:
    vulns: list[dict[str, Any]] = []
    detail_budget = MAX_VULN_DETAIL_LOOKUPS
    for (ecosystem, name, version), ids in ids_by_package.items():
        for vuln_id in ids:
            # A cached record is free: only network lookups spend the budget.
            record = cache.get_vuln(vuln_id) if cache else None
            if record is None and detail_budget > 0:
                record = fetch_vuln_record(client, vuln_id, cache)
                detail_budget -= 1
            vulns.append(
                {
                    "package": name,
                    "ecosystem": ecosystem,
                    "version": version,
                    "dev": (ecosystem, name, version) in (dev_packages or set()),
                    "vuln_id": vuln_id,
                    "summary": one_line((record or {}).get("summary"), 300),
                    "severity": _severity_from_record(record) if record else None,
                    "aliases": (record or {}).get("aliases") or [],
                    "fixed_versions": _fixed_versions(record, ecosystem, name) if record else [],
                }
            )
    return vulns


def _deps_dev_get(client: httpx.Client, url: str, what: str) -> tuple[dict[str, Any] | None, bool]:
    """`(body, definite)`: definite is False for a failure worth retrying later
    (network error, rate limit, 5xx), so the cache doesn't keep it."""
    try:
        cancellation.check()  # a cancelled run stops between lookups
        resp = client.get(url)
        if resp.status_code == 200:
            body = resp.json()
            return (body if isinstance(body, dict) else None), True
        if resp.status_code == 429 or resp.status_code >= 500:
            logger.warning(f"deps.dev lookup failed for {what}: HTTP {resp.status_code}")
            return None, False
        return None, True  # 404 and friends: deps.dev doesn't know this package
    except (httpx.HTTPError, ValueError) as e:
        logger.warning(f"deps.dev lookup failed for {what}: {e}")
    return None, False


def source_repository(body: dict[str, Any]) -> str | None:
    """The GitHub repository ("owner/name") deps.dev links a version to, if any."""
    for project in body.get("relatedProjects") or []:
        if not isinstance(project, dict) or project.get("relationType") != "SOURCE_REPO":
            continue
        key = str((project.get("projectKey") or {}).get("id") or "").removesuffix(".git")
        if match := _GITHUB_PROJECT.match(key):
            return f"{match.group(1)}/{match.group(2)}"
    return None


def query_archived(
    repos: list[str],
    token: str,
    *,
    timeout: float,
    cache: DependencyLookupCache | None = None,
    client: httpx.Client | None = None,
) -> dict[str, bool]:
    """Whether each GitHub repository ("owner/name") is archived, from batched
    GraphQL queries (50 repositories a request). Needs a token: without one, or
    when a request fails, the unanswered repositories are left out (unknown, not
    "not archived"). A repository GitHub doesn't know is left out too."""
    answers: dict[str, bool] = {}
    missing = []
    for repo in dict.fromkeys(repos):
        cached = cache.get_archived(repo) if cache else None
        if cached is None:
            missing.append(repo)
        else:
            answers[repo] = cached
    if not missing or not token:
        return answers
    owned = client is None
    client = client or httpx.Client(timeout=timeout, headers={"User-Agent": "drrepo"})
    try:
        for start in range(0, len(missing), _ARCHIVED_BATCH_SIZE):
            batch = missing[start : start + _ARCHIVED_BATCH_SIZE]
            # Names come from _GITHUB_PROJECT (no quotes or backslashes), and are
            # sent as JSON strings inside the query all the same.
            fields = " ".join(
                f"r{i}: repository(owner: {json.dumps(r.split('/')[0])}, "
                f"name: {json.dumps(r.split('/')[1])}) {{ isArchived }}"
                for i, r in enumerate(batch)
            )
            cancellation.check()
            try:
                resp = client.post(
                    GITHUB_GRAPHQL_URL,
                    json={"query": f"query {{ {fields} }}"},
                    headers={"Authorization": f"Bearer {token}"},
                )
                body = resp.json() if resp.status_code == 200 else None
            except (httpx.HTTPError, ValueError) as e:
                logger.warning(f"GitHub archived-repository lookup failed: {e}")
                break
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, dict):
                logger.warning(f"GitHub archived-repository lookup failed: HTTP {resp.status_code}")
                break
            for i, repo in enumerate(batch):
                entry = data.get(f"r{i}")
                if isinstance(entry, dict) and isinstance(entry.get("isArchived"), bool):
                    answers[repo] = entry["isArchived"]
                    if cache:
                        cache.set_archived(repo, entry["isArchived"])
    finally:
        if owned:
            client.close()
    return answers


def version_metadata(
    client: httpx.Client, pkg: Package, cache: DependencyLookupCache | None = None
) -> dict[str, Any] | None:
    """deps.dev facts about one exact version: `{license, deprecated, deprecated_reason,
    source_repo}`, or None when deps.dev doesn't cover the ecosystem or the lookup failed."""
    ecosystem, name, version = pkg
    hit, meta = cache.get_version_meta(pkg) if cache else (False, None)
    if hit:
        return meta
    system = _DEPS_DEV_SYSTEM.get(ecosystem)
    if not system:
        return None
    body, definite = _deps_dev_get(
        client,
        DEPS_DEV_URL.format(
            system=system, name=quote(name, safe=""), version=quote(version, safe="")
        ),
        f"{name}@{version}",
    )
    if body is not None:
        licenses = body.get("licenses") or []
        meta = {
            "license": licenses[0] if licenses else None,
            "deprecated": bool(body.get("isDeprecated")),
            "deprecated_reason": one_line(body.get("deprecatedReason"), 300),
            "source_repo": source_repository(body),
        }
    if cache and definite:
        cache.set_version_meta(pkg, meta)
    return meta


def package_metadata(
    client: httpx.Client, ecosystem: str, name: str, cache: DependencyLookupCache | None = None
) -> dict[str, Any] | None:
    """`{last_release, latest_version}` for a package (all versions, not just the pinned one)."""
    key = (ecosystem, name)
    hit, meta = cache.get_package_meta(key) if cache else (False, None)
    if hit:
        return meta
    system = _DEPS_DEV_SYSTEM.get(ecosystem)
    if not system:
        return None
    body, definite = _deps_dev_get(
        client, DEPS_DEV_PACKAGE_URL.format(system=system, name=quote(name, safe="")), name
    )
    if body is not None:
        versions = [v for v in body.get("versions") or [] if isinstance(v, dict)]
        published = [str(v["publishedAt"]) for v in versions if v.get("publishedAt")]
        default = next((v for v in versions if v.get("isDefault")), None)
        meta = {
            "last_release": max(published) if published else None,
            "latest_version": ((default or {}).get("versionKey") or {}).get("version"),
        }
    if cache and definite:
        cache.set_package_meta(key, meta)
    return meta


def query_licenses(
    client: httpx.Client, packages: list[Package], cache: DependencyLookupCache | None = None
) -> list[dict[str, Any]]:
    """Declared license per package via deps.dev. One failure -> `license: None`."""
    results: list[dict[str, Any]] = []
    for ecosystem, name, version in packages[:MAX_LICENSE_LOOKUPS]:
        meta = version_metadata(client, (ecosystem, name, version), cache) or {}
        results.append(
            {
                "package": name,
                "ecosystem": ecosystem,
                "version": version,
                "license": meta.get("license"),
            }
        )
    return results


def _days_since(timestamp: str | None, now: datetime) -> int | None:
    if not timestamp:
        return None
    try:
        when = datetime.fromisoformat(timestamp)  # 3.11+ parses a trailing Z
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0, (now - when).days)


def query_maintenance(
    client: httpx.Client,
    packages: list[Package],
    cache: DependencyLookupCache | None = None,
    now: datetime | None = None,
    archived: Callable[[list[str]], dict[str, bool]] | None = None,
) -> list[dict[str, Any]]:
    """Upstream deprecation, the newest release and (with `archived`, given the
    source repositories) whether the source repository is archived, per package
    (deps.dev ecosystems only)."""
    now = now or datetime.now(UTC)
    results: list[dict[str, Any]] = []
    covered = [p for p in packages if p[0] in _DEPS_DEV_SYSTEM][:MAX_MAINTENANCE_LOOKUPS]
    for ecosystem, name, version in covered:
        version_meta = version_metadata(client, (ecosystem, name, version), cache)
        package_meta = package_metadata(client, ecosystem, name, cache)
        if version_meta is None and package_meta is None:
            continue
        last_release = (package_meta or {}).get("last_release")
        results.append(
            {
                "package": name,
                "ecosystem": ecosystem,
                "version": version,
                "deprecated": bool((version_meta or {}).get("deprecated")),
                "deprecated_reason": (version_meta or {}).get("deprecated_reason", ""),
                "last_release": last_release,
                "days_since_release": _days_since(last_release, now),
                "latest_version": (package_meta or {}).get("latest_version"),
                "source_repo": (version_meta or {}).get("source_repo"),
                "archived": None,
            }
        )
    repos = [str(r["source_repo"]) for r in results if r["source_repo"]]
    if archived is not None and repos:
        answers = archived(repos)
        for r in results:
            if r["source_repo"] in answers:
                r["archived"] = answers[r["source_repo"]]
    return results


# Distributions whose import name differs from the package name.
_PYPI_IMPORT_ALIASES = {
    "pyyaml": ("yaml",),
    "beautifulsoup4": ("bs4",),
    "pillow": ("PIL",),
    "scikit-learn": ("sklearn",),
    "python-dateutil": ("dateutil",),
    "opencv-python": ("cv2",),
    "pyjwt": ("jwt",),
    "attrs": ("attr", "attrs"),
    "pymysql": ("pymysql",),
    "protobuf": ("google.protobuf",),
    "msgpack-python": ("msgpack",),
}
# Source files each ecosystem's imports are looked for in.
_IMPORT_SUFFIXES = {
    "PyPI": {".py", ".pyi"},
    "npm": {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"},
    "Go": {".go"},
    "crates.io": {".rs"},
}
_MAX_IMPORT_SCAN_FILES = 5000


def _import_pattern(ecosystem: str, name: str) -> re.Pattern[str] | None:
    if ecosystem == "PyPI":
        modules = _PYPI_IMPORT_ALIASES.get(name, (name.replace("-", "_"),))
        alternatives = "|".join(re.escape(m) for m in modules)
        # `[ \t]`, not `\s`: under MULTILINE, `^\s*` runs across line breaks and
        # is quadratic on a file of blank lines (minutes for 80 KB, per package).
        return re.compile(
            rf"^[ \t]*(?:from|import)[ \t]+(?:{alternatives})(?=[\s.,;]|$)", re.MULTILINE
        )
    if ecosystem == "npm":
        quoted = re.escape(name)
        return re.compile(rf"""(?:require\(|from\s+|import\s*\(?)\s*['"]{quoted}(?:/[^'"]*)?['"]""")
    if ecosystem == "Go":  # an import path is the module or one of its packages
        return re.compile(rf"""["`]{re.escape(name)}(?:/[^"`]*)?["`]""")
    if ecosystem == "crates.io":  # `use serde_json::...`, `serde_json::to_string(...)`
        crate = re.escape(name.replace("-", "_"))
        return re.compile(rf"(?<![\w:]){crate}::|\bextern\s+crate\s+{crate}\b")
    return None


def import_evidence(root: Path, packages: list[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """How many source files import each `(ecosystem, name)` directly. One pass over the tree."""
    patterns = {pkg: p for pkg in packages if (p := _import_pattern(*pkg)) is not None}
    counts = dict.fromkeys(patterns, 0)
    if not patterns:
        return counts
    for index, path in enumerate(iter_repo_files(root)):
        if index >= _MAX_IMPORT_SCAN_FILES:
            break
        suffix = path.suffix.lower()
        relevant = [
            (pkg, p) for pkg, p in patterns.items() if suffix in _IMPORT_SUFFIXES.get(pkg[0], ())
        ]
        if not relevant:
            continue
        text = read_text_file(path)
        if not text:
            continue
        for pkg, pattern in relevant:
            if pattern.search(text):
                counts[pkg] += 1
    return counts


def collect_dependency_audit(
    clone_path: str,
    config: Config,
    cache: DependencyLookupCache | None = None,
    http_client: httpx.Client | None = None,
) -> CollectorResult:
    """Audit the clone's dependencies. `http_client` is injectable for tests."""
    if not config.enable_dependency_audit:
        return CollectorResult(
            name=NAME, status=CollectorStatus.SKIPPED, detail="Disabled by config"
        )

    root = Path(clone_path)
    if not root.is_dir():
        return CollectorResult(
            name=NAME, status=CollectorStatus.SKIPPED, detail="No local clone available"
        )

    found = discover(root)
    deps, manifests = found.deps, found.manifests
    # Runtime packages first, so caps (OSV batch, license lookups) drop dev tooling first.
    packages = sorted(deps.packages, key=lambda p: p in deps.dev)[:MAX_PACKAGES]
    runtime = [p for p in packages if p not in deps.dev]
    base = {
        "packages_checked": len(packages),
        "dev_packages": len(packages) - len(runtime),
        "unpinned": deps.unpinned,
        "manifests": manifests,
        "unsupported": found.unsupported,
        "license_policy": {"deny": list(config.license_deny), "allow": list(config.license_allow)},
        "packages": [
            {
                "ecosystem": eco,
                "name": name,
                "version": version,
                "scope": "dev" if (eco, name, version) in deps.dev else "runtime",
            }
            for eco, name, version in packages
        ],
    }
    if not manifests:
        return CollectorResult(
            name=NAME,
            status=CollectorStatus.OK,
            data={**base, "vulnerabilities": [], "licenses": [], "maintenance": []},
            detail="No supported manifest files found",
        )

    # Without the shared cache, a run-local one still lets the license and
    # maintenance passes share deps.dev version lookups.
    lookup_cache = (
        cache
        if config.enable_dependency_lookup_cache and cache
        else DependencyLookupCache(max_entries=config.dependency_cache_max_entries)
    )
    client_cm = (
        contextlib.nullcontext(http_client)
        if http_client is not None
        else httpx.Client(
            timeout=config.collector_timeout_seconds, headers={"User-Agent": "drrepo"}
        )
    )
    with client_cm as client:
        try:
            ids = query_osv_ids(client, packages, lookup_cache)
        except (httpx.HTTPError, ValueError) as e:
            logger.warning(f"OSV.dev query failed: {e}")
            return CollectorResult(
                name=NAME, status=CollectorStatus.ERROR, detail=f"OSV.dev lookup failed: {e}"
            )
        vulnerabilities = build_vulnerabilities(client, ids, lookup_cache, deps.dev)

        # Degraded, not failed: the vulnerability data is still valid, but the
        # report must say what's missing, or an empty list reads as "no problems".
        degraded: list[str] = []
        licenses: list[dict[str, Any]] = []
        if config.enable_license_audit:
            try:
                licenses = query_licenses(client, runtime, lookup_cache)  # dev tools never ship
            except Exception as e:
                logger.warning(f"deps.dev license audit failed: {e}")
                degraded.append(f"license audit failed ({type(e).__name__})")

        maintenance: list[dict[str, Any]] = []
        if config.enable_maintenance_audit:
            try:
                # Shares the license pass's version lookups through the cache.
                maintenance = query_maintenance(
                    client,
                    runtime,
                    lookup_cache,
                    archived=lambda repos: query_archived(
                        repos,
                        config.github_token,
                        timeout=config.collector_timeout_seconds,
                        cache=lookup_cache,
                        client=http_client,
                    ),
                )
            except Exception as e:
                logger.warning(f"deps.dev maintenance audit failed: {e}")
                degraded.append(f"maintenance audit failed ({type(e).__name__})")

    runtime_vulnerable = sorted(
        {(v["ecosystem"], v["package"]) for v in vulnerabilities if not v.get("dev")}
    )
    evidence = import_evidence(root, runtime_vulnerable)
    for v in vulnerabilities:
        v["imported_in"] = None if v.get("dev") else evidence.get((v["ecosystem"], v["package"]))
    return CollectorResult(
        name=NAME,
        status=CollectorStatus.OK,
        data={
            **base,
            "vulnerabilities": vulnerabilities,
            "licenses": licenses,
            "maintenance": maintenance,
        },
        detail="; ".join(degraded) or None,
    )
