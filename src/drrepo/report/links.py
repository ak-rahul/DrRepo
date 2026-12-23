"""Links a report may carry: GitHub permalinks to cited lines, and rule docs.

Both are built from report data, so both are checked before any renderer turns
them into a link: a permalink only from a `https://github.com/<owner>/<repo>`
URL, a 40-hex commit SHA and a percent-encoded path; a rule's documentation URL
(`Issue.help_url`, reported by the scanner) only when it is a plain `https://`
URL with no characters that could end a Markdown link or an HTML attribute.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

GITHUB_REPO_URL = re.compile(r"^https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+\Z")
_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}\Z")
_HELP_URL = re.compile(r"^https://[A-Za-z0-9.-]+(?::\d+)?(?:/[A-Za-z0-9._~%/#?=&+:@-]*)?\Z")
MAX_HELP_URL = 500


def permalink(repository: dict[str, Any], file: Any, line: Any = None) -> str | None:
    """`file` (at `line`) on GitHub at the exact commit analyzed, or None."""
    url, sha = str(repository.get("url") or ""), str(repository.get("commit_sha") or "")
    if not (file and GITHUB_REPO_URL.match(url) and _COMMIT_SHA.match(sha)):
        return None
    anchor = f"#L{line}" if isinstance(line, int) and line > 0 else ""
    return f"{url}/blob/{sha}/{quote(str(file).lstrip('/'), safe='/')}{anchor}"


def issue_permalink(report: dict[str, Any], issue: dict[str, Any]) -> str | None:
    """The issue's first location on GitHub, or None."""
    return permalink(report.get("repository") or {}, issue.get("file"), issue.get("line"))


def help_url(url: Any) -> str | None:
    """`url` if it is safe to render as a link to a rule's documentation, else None."""
    text = str(url or "")
    return text if len(text) <= MAX_HELP_URL and _HELP_URL.match(text) else None
