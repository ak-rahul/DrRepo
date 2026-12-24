"""GitHub API metadata collector: stars, forks, license, activity, README text.

`data` schema (status OK):
    name, full_name, description, url, stars, forks, watchers, language, topics,
    license, license_spdx_id, created_at, updated_at, pushed_at, size_kb,
    default_branch, open_issues, archived, readme_content, file_structure
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from drrepo.config import Config
from drrepo.log import logger
from drrepo.models import CollectorResult, CollectorStatus, RepoRef
from drrepo.recon.readme import MAX_README_CHARS

if TYPE_CHECKING:
    from github import Github

# PyGithub is imported where it is used: it takes most of a second to load, and
# importing it here would put that on every start of the CLI and terminal UI.

NAME = "github_metadata"
_TIMEOUT_SECONDS = 15


def make_github_client(token: str) -> Github:
    """A PyGithub client with bounded timeouts/retries.

    PyGithub's default retry policy will happily sleep until a rate limit
    resets (potentially an hour); a bounded `retry` keeps a rate-limited run
    failing fast and degrading instead of appearing hung.
    """
    from github import Auth, Github

    auth = Auth.Token(token) if token else None
    return Github(auth=auth, timeout=_TIMEOUT_SECONDS, retry=2)


def _file_structure(repo: Any) -> dict[str, bool]:
    """Root-level hygiene signals from the API. When a clone exists, the richer
    `repo_layout` collector supersedes this (it can see nested test dirs)."""
    structure = {
        "has_tests": False,
        "has_ci": False,
        "has_docs": False,
        "has_license": False,
        "has_contributing": False,
        "has_changelog": False,
    }
    from github import GithubException

    try:
        contents = repo.get_contents("")
    except GithubException as e:
        if e.status in (403, 404):  # rate limited, or an empty repository
            return structure
        raise
    for content in contents if isinstance(contents, list) else [contents]:
        name = content.name.lower()
        if name in ("tests", "test", "__tests__", "spec", "testing"):
            structure["has_tests"] = True
        if name in (
            ".github",
            ".gitlab-ci.yml",
            ".travis.yml",
            ".circleci",
            "azure-pipelines.yml",
            "jenkinsfile",
        ):
            structure["has_ci"] = True
        if name in ("docs", "doc", "documentation"):
            structure["has_docs"] = True
        if name.startswith(("license", "licence", "copying")):
            structure["has_license"] = True
        if name.startswith("contributing"):
            structure["has_contributing"] = True
        if name.startswith(("changelog", "changes", "history", "news")):
            structure["has_changelog"] = True
    return structure


def _readme(repo: Any) -> str:
    from github import GithubException

    try:
        text = repo.get_readme().decoded_content.decode("utf-8", errors="replace")
        return str(text[:MAX_README_CHARS])
    except GithubException as e:
        if e.status == 404:
            return ""
        raise


def _fetch(full_name: str, token: str) -> dict[str, Any]:
    """Every field of `data`. Raises `GithubException` on an API error."""
    repo = make_github_client(token).get_repo(full_name)
    return {
        "name": repo.name,
        "full_name": repo.full_name,
        "description": repo.description or "",
        "url": repo.html_url,
        "stars": repo.stargazers_count,
        "forks": repo.forks_count,
        "watchers": repo.subscribers_count,
        "language": repo.language or "Unknown",
        "topics": repo.get_topics(),
        "license": repo.license.name if repo.license else None,
        "license_spdx_id": repo.license.spdx_id if repo.license else None,
        "created_at": repo.created_at.isoformat() if repo.created_at else None,
        "updated_at": repo.updated_at.isoformat() if repo.updated_at else None,
        "pushed_at": repo.pushed_at.isoformat() if repo.pushed_at else None,
        "size_kb": repo.size,
        "default_branch": repo.default_branch,
        "open_issues": repo.open_issues_count,
        "archived": bool(repo.archived),
        "readme_content": _readme(repo),
        "file_structure": _file_structure(repo),
        "latest_release_at": _latest_release_at(repo),
    }


def _latest_release_at(repo: Any) -> str | None:
    """When the latest GitHub release was published; None without one, or when it
    can't be read: an optional signal, whose lookup failing (rate limit, 5xx,
    network) must not cost the collector the metadata it already has."""
    from github import GithubException

    try:
        release = repo.get_latest_release()
        when = release.published_at or release.created_at
    except (GithubException, OSError) as e:
        status = getattr(e, "status", None)
        if status != 404:  # 404: no release
            logger.info(f"Latest release not read ({type(e).__name__}, status {status})")
        return None
    return when.isoformat() if when else None


def _error_detail(status: int, full_name: str) -> str:
    if status == 404:
        return f"Repository not found (or private): {full_name}"
    if status in (403, 429):
        return "GitHub API rate limit exceeded or access forbidden (set GH_TOKEN to raise limits)"
    if status == 401:
        return "GitHub rejected GH_TOKEN (401 Unauthorized)"
    return f"GitHub API error (status {status})"


def collect_github_metadata(repo_url: str, config: Config) -> CollectorResult:
    """Fetch repository metadata, README text, and root file structure.

    A rejected GH_TOKEN (expired or revoked) is retried without one: public
    repositories need no token, so a stale token costs rate limit, not the signal.
    """
    try:
        ref = RepoRef.parse(repo_url)
    except ValueError as e:
        return CollectorResult(name=NAME, status=CollectorStatus.ERROR, detail=str(e))
    if not ref.is_github:
        where = "a local repository" if ref.host == "local" else ref.host
        return CollectorResult.skipped(NAME, f"not a GitHub repository ({where})")
    from github import GithubException

    detail: str | None = None
    try:
        try:
            data = _fetch(ref.full_name, config.github_token)
        except GithubException as e:
            if e.status != 401 or not config.github_token:
                raise
            logger.warning("github_metadata: GitHub rejected GH_TOKEN (401); retrying without it")
            data = _fetch(ref.full_name, "")
            detail = "GitHub rejected GH_TOKEN (401 Unauthorized); fetched without it"
    except GithubException as e:
        detail = _error_detail(e.status, ref.full_name)
        logger.warning(f"github_metadata: {detail}")
        return CollectorResult(name=NAME, status=CollectorStatus.ERROR, detail=detail)
    except Exception as e:
        logger.error(f"Unexpected error collecting GitHub metadata: {e}")
        return CollectorResult(name=NAME, status=CollectorStatus.ERROR, detail=str(e))

    logger.info(f"Fetched GitHub metadata for {ref.full_name}")
    return CollectorResult(name=NAME, status=CollectorStatus.OK, data=data, detail=detail)
