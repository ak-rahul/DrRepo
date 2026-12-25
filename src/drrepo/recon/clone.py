"""Shallow, size- and time-limited clone of a public GitHub repository.

Only public repositories are supported. Credentials are never embedded in the
clone URL, and nothing downstream installs, builds, or executes anything from
the clone -- collectors and tools only read text.

Hardening applied to every clone:
- `GIT_TERMINAL_PROMPT=0` + an empty credential helper: a private or missing
  repo fails immediately instead of hanging on a username prompt (or popping a
  credential-manager dialog on Windows).
- `core.symlinks=false`: symlinks are checked out as plain text files, so no
  file inside the clone can point outside it.
- `GIT_LFS_SKIP_SMUDGE=1`: LFS objects are never downloaded.
- `core.fsmonitor=false`: a local repository (`file://`, see `RepoRef`) can't name
  a program for git to run through its own config.
- a requested ref (branch, tag, or commit SHA) is validated against a strict
  pattern before it reaches `git`, and is always passed after `--`.

Every clone records the exact commit it checked out (`commit_sha`), so a report
always says which code it describes. The clone holds one commit, or N+1 with an
opt-in history scan of N commits (`clone_depth`).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from drrepo.config import Config
from drrepo.log import logger
from drrepo.models import CollectorResult, CollectorStatus, RepoRef
from drrepo.recon.clone_cache import CloneCache, resolve_commit
from drrepo.recon.files import dir_size_mb, remove_tree
from drrepo.recon.limits import OverLimit, run_capped, scanner_env

NAME = "repo_clone"

# Branch, tag, or (abbreviated) commit SHA. Deliberately stricter than git's own
# rules: no leading "-", no "..", no "@{", no ".lock" suffix, no whitespace.
_REF_RE = re.compile(r"^(?!.*\.\.)(?!.*@\{)(?!.*\.lock\Z)[A-Za-z0-9][A-Za-z0-9._/-]{0,199}\Z")


_ABBREVIATED_SHA_RE = re.compile(r"^[0-9a-f]{7,39}\Z")


def validate_ref(ref: str) -> str:
    """Return `ref` stripped, or raise ValueError (user-presentable) if it is unsafe."""
    ref = ref.strip()
    if not _REF_RE.match(ref) or ref.endswith("/"):
        raise ValueError(f"{ref!r} is not a valid branch, tag, or commit SHA")
    return ref


@dataclass
class ClonedRepo:
    """A clone on local disk. The caller must call `cleanup()`."""

    path: Path
    repo_url: str

    def cleanup(self) -> None:
        remove_tree(self.path)


def git_env() -> dict[str, str]:
    """The scanner allow-list (`limits.scanner_env`, no API keys) plus settings that
    stop git from ever prompting or fetching LFS objects."""
    env = scanner_env()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_LFS_SKIP_SMUDGE": "1",
            "GCM_INTERACTIVE": "never",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
        }
    )
    return env


def _git(
    args: list[str],
    cwd: Path | None,
    timeout: float,
    over_limit: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git; on a timeout (or `over_limit`) its whole process tree is killed:
    `git-remote-https` and `index-pack` would otherwise keep downloading."""
    return run_capped(
        ["git", "-c", "credential.helper=", *args],
        cwd=cwd,
        timeout=timeout,
        env=git_env(),
        over_limit=over_limit,
    )


def clone_depth(config: Config) -> int:
    """Commits to fetch: 1, or N+1 with a history scan of N commits, so the oldest
    scanned commit still has its parent and shows only what it changed."""
    return config.scan_history_commits + 1 if config.scan_history_commits > 0 else 1


def _clone_commands(clone_url: str, dest: Path, ref: str | None, depth: int = 1) -> list[list[str]]:
    """The git invocations for a shallow checkout of the default branch or of `ref`.

    A named ref uses init + fetch instead of `clone --branch`, because only
    fetch accepts a commit SHA (GitHub serves any reachable commit).
    """
    hardening = [
        *("-c", "core.symlinks=false"),
        *("-c", "core.longpaths=true"),
        *("-c", "core.fsmonitor=false"),
    ]
    if ref is None:
        return [
            [
                *hardening,
                "clone",
                "--depth",
                str(depth),
                "--single-branch",
                "--no-tags",
                "--quiet",
                "--",
                clone_url,
                str(dest),
            ]
        ]
    return [
        ["init", "--quiet", "--", str(dest)],
        [*hardening, "-C", str(dest), "remote", "add", "origin", "--", clone_url],
        [
            *hardening,
            "-C",
            str(dest),
            "fetch",
            "--depth",
            str(depth),
            "--no-tags",
            "--quiet",
            "origin",
            "--",
            ref,
        ],
        [*hardening, "-C", str(dest), "checkout", "--quiet", "--detach", "FETCH_HEAD"],
    ]


def _failed(
    detail: str, status: CollectorStatus = CollectorStatus.ERROR, dest: Path | None = None
) -> tuple[None, CollectorResult]:
    """No clone, and why; removes the partial checkout at `dest`."""
    if dest is not None:
        remove_tree(dest)
    return None, CollectorResult(name=NAME, status=status, detail=detail)


def _clone_failure_hint(stderr: str, ref: str | None) -> str:
    """A short explanation of a failed git command for the report, or ""."""
    if "could not read Username" in stderr or "not found" in stderr.lower():
        return " (repository is private or does not exist)"
    if ref and ("couldn't find remote ref" in stderr or "not our ref" in stderr):
        if _ABBREVIATED_SHA_RE.match(ref):
            return " (abbreviated SHAs can't be fetched; use the full 40-character SHA)"
        return f" (no branch, tag, or commit named {ref!r})"
    return ""


def _cloned(
    repo: RepoRef, dest: Path, commit_sha: str | None, ref: str | None, size_mb: float, **extra: Any
) -> tuple[ClonedRepo, CollectorResult]:
    data = {
        "size_mb": round(size_mb, 1),
        "full_name": repo.full_name,
        "commit_sha": commit_sha,
        "ref": ref,
        **extra,
    }
    return ClonedRepo(path=dest, repo_url=repo.html_url), CollectorResult(
        name=NAME, status=CollectorStatus.OK, data=data
    )


# Files a scanner reads from the tree it scans to skip paths, which no command
# line flag reliably turns off (semgrep's only one is internal).
SCANNER_IGNORE_FILES = frozenset({".semgrepignore"})


def remove_scanner_ignore_files(root: Path) -> list[str]:
    """Delete the scanner ignore files in DrRepo's own clone; returns their paths.

    A repository's `.semgrepignore` would let it exclude its own files from
    semgrep. Removing them from the temporary clone (never anything outside it)
    leaves semgrep its built-in ignore list, the same for every repository.
    """
    removed: list[str] = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in files:
            if name in SCANNER_IGNORE_FILES:
                path = Path(folder) / name
                if path.is_file() and not path.is_symlink():
                    path.unlink()
                    removed.append(path.relative_to(root).as_posix())
    return sorted(removed)


def clone_repo(
    repo_url: str, config: Config, ref: str | None = None
) -> tuple[ClonedRepo | None, CollectorResult]:
    """Shallow-clone `repo_url` (at `ref`, or the default branch) into a temp directory.

    Returns `(ClonedRepo | None, CollectorResult)`. On failure the first element
    is None and the result explains why; downstream clone-dependent collectors
    are then skipped rather than failing the whole run. On success the result's
    data holds `commit_sha` (full SHA of the checked-out commit) and `ref`.
    """
    try:
        repo = RepoRef.parse(repo_url)
        if ref is not None:
            ref = validate_ref(ref)
    except ValueError as e:
        return _failed(str(e))

    if shutil.which("git") is None:
        return _failed("git executable not found on PATH", CollectorStatus.SKIPPED)

    dest = Path(tempfile.mkdtemp(prefix="drrepo_clone_"))
    try:
        return _clone_into(repo, dest, config, ref)
    except BaseException:
        # A cancel (RunCancelled from run_capped) or anything unexpected: the
        # partial checkout must not outlive the run. Re-raised, never swallowed.
        remove_tree(dest)
        raise


def _clone_into(
    repo: RepoRef, dest: Path, config: Config, ref: str | None
) -> tuple[ClonedRepo | None, CollectorResult]:
    target = f"{repo.full_name}@{ref}" if ref else repo.full_name
    depth = clone_depth(config)
    cache = CloneCache.from_config(config)
    cached_sha = (
        resolve_commit(repo.clone_url, ref, config.clone_timeout_seconds) if cache else None
    )
    if cache and cached_sha:
        dest.rmdir()  # copytree creates it
        if cache.checkout(repo.full_name, cached_sha, depth, dest):
            return _cloned(repo, dest, cached_sha, ref, dir_size_mb(dest), cached=True)
        dest.mkdir()

    def too_big() -> bool:
        return dir_size_mb(dest) > config.clone_max_size_mb

    for args in _clone_commands(repo.clone_url, dest, ref, depth):
        try:
            result = _git(args, cwd=None, timeout=config.clone_timeout_seconds, over_limit=too_big)
        except OverLimit:
            logger.warning(f"Clone of {target} stopped at the {config.clone_max_size_mb}MB cap")
            return _failed(
                f"Repository clone grew past the {config.clone_max_size_mb}MB analysis limit;"
                " the download was stopped",
                CollectorStatus.SKIPPED,
                dest,
            )
        except subprocess.TimeoutExpired:
            logger.warning(f"Clone of {target} timed out after {config.clone_timeout_seconds}s")
            return _failed(f"Clone timed out after {config.clone_timeout_seconds}s", dest=dest)
        except OSError as e:
            return _failed(f"Could not run git: {e}", dest=dest)
        if result.returncode != 0:
            stderr = result.stderr.strip()
            logger.warning(f"Clone of {target} failed: {stderr[:300]}")
            hint = _clone_failure_hint(stderr, ref)
            return _failed(f"git clone failed{hint}: {stderr[:300]}", dest=dest)

    try:
        head = _git(["-C", str(dest), "rev-parse", "HEAD"], cwd=None, timeout=30)
        commit_sha = head.stdout.strip() if head.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning(f"Could not read the commit of {target}: {e}")
        commit_sha = None

    size_mb = dir_size_mb(dest)
    if size_mb > config.clone_max_size_mb:
        logger.warning(f"Clone of {target} exceeded size cap: {size_mb:.0f}MB")
        return _failed(
            f"Repository clone is {size_mb:.0f}MB, over the "
            f"{config.clone_max_size_mb}MB analysis limit",
            CollectorStatus.SKIPPED,
            dest,
        )

    logger.info(f"Cloned {target} at {(commit_sha or '?')[:12]} ({size_mb:.1f}MB)")
    if cache and commit_sha:
        cache.store(repo.full_name, commit_sha, depth, dest)
    return _cloned(repo, dest, commit_sha, ref, size_mb)
