"""Suggested fixes: a unified diff proposed for the most severe findings.

Opt-in (ENABLE_SUGGESTED_FIXES or `drrepo audit --fixes`), after the report's
findings are final and while the clone still exists. One structured-output call,
no tools, sees the top findings that cite a file and line, each with the code
around it, and may answer a patch per finding. Code then checks each patch:

- it must be a unified diff of the cited file and nothing else;
- every removed and context line must occur in that file exactly as written
  (so a patch can't describe code that isn't there, and a secret the model never
  saw, because `fence` redacted it, can't come back through a `-` line);
- it is capped in size, and stripped of invisible characters.

A patch that fails a check is dropped. Accepted patches go to the report as
`suggested_fixes`: suggestions to review, never applied. Scores don't change.
The instructions live in `agents/instructions/fixer.md`; usage is recorded
under the `fixes` budget line.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from drrepo.agents import prompts
from drrepo.agents.critic import DISPUTED_MARK, snippet
from drrepo.agents.grounding import UNVERIFIED_MARK
from drrepo.agents.llm import LLMRuntime, log_llm_failure
from drrepo.agents.tools import PathEscapesSandboxError, resolve_safe_path
from drrepo.models import Issue, Severity
from drrepo.recon.files import read_text_file
from drrepo.untrusted import fence, sanitize

FIXABLE = (Severity.CRITICAL, Severity.HIGH, Severity.MEDIUM)
MAX_PATCH_LINES = 80
MAX_PATCH_CHARS = 6000
MAX_EXPLANATION_CHARS = 400
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")


# Public names on purpose: Groq rejects tool names starting with "_" (see planner.py).
class FixSuggestionOutput(BaseModel):
    finding: int = Field(description="The finding's number, as given")
    explanation: str = Field(description="One or two sentences: what the change does and why")
    patch: str = Field(description="A unified diff of the cited file only")


class FixSuggestionsOutput(BaseModel):
    fixes: list[FixSuggestionOutput]


@dataclass
class FixResult:
    fixes: list[dict[str, Any]] = field(default_factory=list)
    asked: int = 0
    rejected: int = 0
    error: str | None = None

    def note(self) -> str | None:
        if self.error:
            return f"Suggested fixes unavailable ({self.error})."
        if not self.asked:
            return None
        text = f"Suggested fixes: {len(self.fixes)} of {self.asked} finding(s)"
        if self.rejected:
            text += f"; {self.rejected} proposed patch(es) failed the checks and were dropped"
        return text + "."


def candidates(issues: list[Issue], limit: int) -> list[Issue]:
    """The most severe findings (in report order) that cite a file and a line,
    excluding disputed and unverified agent findings."""
    chosen: list[Issue] = []
    for issue in issues:
        if len(chosen) >= limit:
            break
        if (
            issue.severity in FIXABLE
            and issue.file
            and issue.line
            and not issue.title.startswith((DISPUTED_MARK, UNVERIFIED_MARK))
        ):
            chosen.append(issue)
    return chosen


def _strip_prefix(path: str) -> str:
    path = path.strip().split("\t")[0]
    return path[2:] if path.startswith(("a/", "b/")) else path


def _second_file(body: list[str]) -> bool:
    """Whether `body` starts another file: a ---/+++ pair followed by a hunk."""
    return any(
        a.startswith("--- ") and b.startswith("+++ ") and _HUNK_RE.match(c)
        for a, b, c in zip(body, body[1:], body[2:], strict=False)
    )


def check_patch(patch: str, file: str, file_lines: list[str]) -> str | None:
    """The patch, cleaned, if it passes every check, else None."""
    text = sanitize(patch.replace("\r\n", "\n")).strip("\n")
    if not text or len(text) > MAX_PATCH_CHARS:
        return None
    lines = text.split("\n")
    if len(lines) > MAX_PATCH_LINES:
        return None
    if text.startswith("```"):  # a model that wrapped the diff in a fence
        lines = [line for line in lines if not line.startswith("```")]
    # The header is the ---/+++ pair just before the first hunk. Found by position,
    # not by prefix: a removed line `-- comment` (SQL, Lua, Haskell) reads `--- comment`.
    first_hunk = next((i for i, line in enumerate(lines) if _HUNK_RE.match(line)), None)
    if first_hunk is None or first_hunk < 2:
        return None
    start = first_hunk - 2
    old, new = lines[start], lines[start + 1]
    if not old.startswith("--- ") or not new.startswith("+++ "):
        return None
    wanted = file.lstrip("/")
    if _strip_prefix(old[4:]) != wanted or _strip_prefix(new[4:]) != wanted:
        return None
    body = lines[first_hunk:]
    if _second_file(body):
        return None
    present = {line.rstrip() for line in file_lines}
    changed = False
    for line in body:
        if _HUNK_RE.match(line):
            continue
        if line.startswith(("-", " ")):
            if line[1:].rstrip() not in present:
                return None
            changed = changed or line.startswith("-")
        elif line.startswith("+"):
            changed = True
        elif line == "\\ No newline at end of file" or not line:
            continue
        else:
            return None
    return "\n".join(lines[start:]) if changed else None


def build_input(chosen: list[Issue], clone_root: str) -> str:
    blocks = []
    for number, issue in enumerate(chosen, start=1):
        claim = fence("CLAIM", f"{issue.title}\n{issue.description}\n{issue.recommendation}")
        blocks.append(
            f"Finding {number} [{issue.severity.value}]\n"
            f"Claim:\n{claim}\n"
            f"File: {sanitize(issue.file)}  Line: {issue.line}\n"
            f"Code:\n{fence('CODE', snippet(clone_root, issue))}"
        )
    return "\n\n".join(blocks)


def _file_lines(clone_root: str, file: str) -> list[str]:
    try:
        path = resolve_safe_path(Path(clone_root), file)
    except PathEscapesSandboxError:
        return []
    return (read_text_file(path) or "").splitlines()


def suggest(llm: LLMRuntime, issues: list[Issue], clone_root: str, limit: int) -> FixResult:
    """Patches for up to `limit` of `issues`, each checked against the clone. Never raises."""
    chosen = candidates(issues, limit)
    if not chosen or not llm.available:
        return FixResult()
    result = FixResult(asked=len(chosen))
    try:
        output = llm.structured(
            FixSuggestionsOutput,
            prompts.section("fixer", "System"),
            build_input(chosen, clone_root),
        )
    except Exception as e:
        log_llm_failure("Suggested fixes call failed", e)
        result.error = type(e).__name__
        return result
    seen: set[int] = set()
    for answer in output.fixes:
        if not 1 <= answer.finding <= len(chosen) or answer.finding in seen:
            continue
        seen.add(answer.finding)
        issue = chosen[answer.finding - 1]
        file = issue.file or ""  # candidates() chose only issues that cite one
        patch = check_patch(answer.patch, file, _file_lines(clone_root, file))
        if patch is None:
            result.rejected += 1
            continue
        result.fixes.append(
            {
                "title": issue.title,
                "severity": issue.severity.value,
                "category": issue.category.value,
                "source": issue.source,
                "rule_id": issue.rule_id,
                "file": issue.file,
                "line": issue.line,
                "explanation": sanitize(answer.explanation, MAX_EXPLANATION_CHARS),
                "patch": patch,
            }
        )
    return result
