"""Deterministic grounding check for issues reported by an investigator agent.

The shared investigation rules ask agents to report only what they saw with a
tool. This module enforces that mechanically, after the agent finishes and
before its issues are merged into the report:

- A cited file that doesn't exist in the clone, or a line past the end of the
  file, means the claim is fabricated: the issue is **dropped**.
- A real file the agent never opened, searched, or saw a scanner report on, an
  `evidence` excerpt that isn't in the file, or an issue that cites no file at
  all can't be verified: the issue is **kept, capped at low severity**, and
  marked unverified, so a reviewer can still see it.
- A high or critical finding without a quoted `evidence` excerpt is **capped at
  medium** and marked unverified: a severe claim needs the code that shows it.
- Everything else passes unchanged.

"Examined" is deliberately narrow, because the trace is what a prompt-injected
agent would game: a listing or a `find_files` result shows names, not contents,
and running a scanner over a directory examines only the files it reported on.

No LLM is involved, so the check is cheap and reproducible.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field
from pathlib import Path

from drrepo.agents.tools import PathEscapesSandboxError, resolve_safe_path
from drrepo.models import Issue, Severity, ToolCallTrace
from drrepo.recon.files import read_text_file
from drrepo.recon.secrets import redact_secrets
from drrepo.untrusted import sanitize, unfence

UNVERIFIED_MARK = "[unverified]"
EVIDENCE_WINDOW_LINES = 15  # an excerpt may sit this many lines either side of the cited line
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass
class GroundingResult:
    kept: list[Issue] = field(default_factory=list)
    downgraded: list[tuple[Issue, str]] = field(default_factory=list)
    dropped: list[tuple[Issue, str]] = field(default_factory=list)

    def note(self) -> str | None:
        """One human-readable line for the category's notes, or None if nothing changed."""
        if not self.downgraded and not self.dropped:
            return None
        parts = []
        if self.dropped:
            parts.append(
                f"dropped {len(self.dropped)} agent finding(s) citing missing files or lines"
            )
        if self.downgraded:
            parts.append(f"lowered the severity of {len(self.downgraded)} unverified finding(s)")
        return "Grounding check: " + "; ".join(parts) + "."


def _normalize_path(path: str) -> str:
    """Repo-relative POSIX form; the repository root is "" (so "." and "./" match it)."""
    rel = path.strip().replace("\\", "/").removeprefix("./").strip("/")
    return "" if rel == "." else rel


@dataclass
class Examined:
    """What the agent actually looked at, from its own tool trace."""

    files: set[str] = field(default_factory=set)  # read, searched, or reported on by a tool


# Tools whose output lists names only: a path in it was seen, not examined.
_NAMES_ONLY = frozenset({"list_directory", "find_files"})
# Tools whose `path` argument is examined when it names a file.
_PATH_TOOLS = frozenset({"read_file", "run_scanner_on_path", "get_file_git_history", "outline"})
# A result line that cites a location: `path:line:` or `path:start-end:` (search hits,
# scanner findings, symbol lookups).
_LOCATED_LINE = re.compile(r"^([^\s:][^:]*):\d+(?:-\d+)?:")


def examined_paths(trace: list[ToolCallTrace], clone_root: str | None = None) -> Examined:
    """Repository-relative files the agent examined.

    Counted: the `path` argument of read_file, outline, get_file_git_history and
    run_scanner_on_path when it names a file (not a directory: a scan of `.` shows
    only the files it reports), plus the path of every `path:line:` result line
    (search_code hits, scanner findings, symbol lookups).
    Not counted: list_directory and find_files, which show names, not contents.
    """
    root = Path(clone_root) if clone_root else None
    seen = Examined()
    for step in trace:
        if step.tool in _NAMES_ONLY:
            continue
        path_arg = step.tool_input.get("path")
        if step.tool in _PATH_TOOLS and isinstance(path_arg, str):
            rel = _normalize_path(sanitize(path_arg))
            if rel and (root is None or (root / rel).is_file()):
                seen.files.add(rel)
        for line in unfence(step.observation).splitlines():
            match = _LOCATED_LINE.match(sanitize(line).strip())
            if match and not match.group(1).startswith(("ERROR", "...")):
                seen.files.add(_normalize_path(match.group(1)))
    return seen


def _evidence_present(text: str, evidence: str, line: int | None) -> bool:
    needle = _WHITESPACE_RE.sub(" ", evidence).strip()
    if not needle:
        return True
    lines = text.splitlines()
    if line is not None and 1 <= line <= len(lines):
        start = max(0, line - 1 - EVIDENCE_WINDOW_LINES)
        lines = lines[start : line + EVIDENCE_WINDOW_LINES]
    return needle in _WHITESPACE_RE.sub(" ", "\n".join(lines))


def _downgrade(issue: Issue, reason: str, cap: Severity = Severity.LOW) -> Issue:
    """`issue` at no more than `cap` severity, marked unverified, with the reason."""
    return dataclasses.replace(
        issue,
        severity=cap if issue.severity.rank < cap.rank else issue.severity,
        title=issue.title
        if issue.title.startswith(UNVERIFIED_MARK)
        else f"{UNVERIFIED_MARK} {issue.title}",
        description=f"{issue.description}\n\n(Grounding check: {reason}.)",
    )


def ground_issues(
    issues: list[Issue],
    *,
    clone_root: str,
    trace: list[ToolCallTrace],
    evidence: dict[int, str] | None = None,
) -> GroundingResult:
    """Verify agent `issues` against the clone and the agent's own tool trace.

    `evidence` maps an issue's index to the code excerpt the agent quoted for it.
    """
    root = Path(clone_root)
    seen = examined_paths(trace, clone_root)
    result = GroundingResult()
    for index, issue in enumerate(issues):
        if not issue.file:
            downgraded = _downgrade(issue, "the finding cites no file")
            result.downgraded.append((downgraded, "no file cited"))
            result.kept.append(downgraded)
            continue

        rel = _normalize_path(issue.file)
        try:
            target = resolve_safe_path(root, rel)
        except PathEscapesSandboxError:
            result.dropped.append((issue, f"path {issue.file!r} is outside the repository"))
            continue
        if not target.is_file():
            result.dropped.append((issue, f"cited file {rel!r} does not exist"))
            continue
        text = read_text_file(target) or ""
        line_count = len(text.splitlines())
        if issue.line is not None and not 1 <= issue.line <= max(line_count, 1):
            result.dropped.append(
                (issue, f"line {issue.line} is outside {rel} ({line_count} lines)")
            )
            continue

        quoted = (evidence or {}).get(index)
        cap = Severity.LOW
        # The agent saw the file through `fence`, with secrets redacted, so it may
        # quote the redacted form.
        if (
            quoted
            and not _evidence_present(text, quoted, issue.line)
            and not _evidence_present(redact_secrets(text), quoted, issue.line)
        ):
            reason = f"the quoted evidence was not found in {rel}"
        elif rel not in seen.files:
            reason = f"the investigator never opened or searched {rel}"
        elif not quoted and issue.severity.rank <= Severity.HIGH.rank:
            reason = f"a {issue.severity.value} finding quoted no code from {rel}"
            cap = Severity.MEDIUM
        else:
            result.kept.append(issue)
            continue
        downgraded = _downgrade(issue, reason, cap)
        result.downgraded.append((downgraded, reason))
        result.kept.append(downgraded)
    return result
