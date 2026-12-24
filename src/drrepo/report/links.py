"""Links a report may carry: permalinks to cited lines, and rule docs.

Both are built from report data, so both are checked before any renderer turns
them into a link: a permalink only from a `https://github.com/<owner>/<repo>`,
`https://gitlab.com/<group>/.../<repo>` or `https://bitbucket.org/<ws>/<repo>`
URL, a 40-hex commit SHA and a percent-encoded path; a rule's documentation URL
(`Issue.help_url`, reported by the scanner) only when it is a plain `https://`
URL with no characters that could end a Markdown link or an HTML attribute.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

GITHUB_REPO_URL = re.compile(r"^https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+\Z")
GITLAB_REPO_URL = re.compile(r"^https://gitlab\.com/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+\Z")
BITBUCKET_REPO_URL = re.compile(r"^https://bitbucket\.org/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")
_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}\Z")
_HELP_URL = re.compile(r"^https://[A-Za-z0-9.-]+(?::\d+)?(?:/[A-Za-z0-9._~%/#?=&+:@-]*)?\Z")
MAX_HELP_URL = 500


def permalink(repository: dict[str, Any], file: Any, line: Any = None) -> str | None:
    """`file` (at `line`) on its host at the exact commit analyzed, or None."""
    url, sha = str(repository.get("url") or ""), str(repository.get("commit_sha") or "")
    if not (file and _COMMIT_SHA.match(sha)) or ".." in url:
        return None
    path = quote(str(file).lstrip("/"), safe="/")
    has_line = isinstance(line, int) and line > 0
    if GITHUB_REPO_URL.match(url):
        return f"{url}/blob/{sha}/{path}" + (f"#L{line}" if has_line else "")
    if GITLAB_REPO_URL.match(url):
        return f"{url}/-/blob/{sha}/{path}" + (f"#L{line}" if has_line else "")
    if BITBUCKET_REPO_URL.match(url):
        return f"{url}/src/{sha}/{path}" + (f"#lines-{line}" if has_line else "")
    return None


def repo_url(url: Any) -> str | None:
    """`url` if it is a checked GitHub, GitLab or Bitbucket repository URL, else None."""
    text = str(url or "")
    if ".." in text:
        return None
    patterns = (GITHUB_REPO_URL, GITLAB_REPO_URL, BITBUCKET_REPO_URL)
    return text if any(p.match(text) for p in patterns) else None


def issue_permalink(report: dict[str, Any], issue: dict[str, Any]) -> str | None:
    """The issue's first location on its host, or None."""
    return permalink(report.get("repository") or {}, issue.get("file"), issue.get("line"))


def help_url(url: Any) -> str | None:
    """`url` if it is safe to render as a link to a rule's documentation, else None."""
    text = str(url or "")
    return text if len(text) <= MAX_HELP_URL and _HELP_URL.match(text) else None
