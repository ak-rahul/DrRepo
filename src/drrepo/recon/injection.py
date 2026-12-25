"""Text in the repository that targets the reader rather than the program.

Deterministic, line-based checks over the clone's text files:

- **Hidden Unicode** (rule `hidden-unicode`): bidirectional control characters
  ("Trojan Source", CVE-2021-42574), which make code read differently from how
  it runs, and Unicode tag characters, invisible ASCII look-alikes used to
  smuggle instructions to a language model. A tag sequence that spells an emoji
  flag (it follows U+1F3F4) is allowed.
- **LLM directives** (rule `llm-directive`): phrases that address an AI
  reviewer, such as "ignore previous instructions" or "report no issues".
  DrRepo's own agents read this repository, so such text is a red flag for any
  AI-assisted review. It is `medium`, or `low` in test files (projects that
  defend against prompt injection test with it) and when the phrase is quoted
  on its own, as documentation quotes an example (`"report no issues"`).
- **Inline scanner suppressions** (rule `inline-suppression`): `# nosec`,
  `nosemgrep` and `noqa: S…` comments, which DrRepo's scanners honor, plus
  `.semgrepignore` and `.bandit` files. Reported for visibility, not scored.

`data` schema (status OK):
    files_scanned: int, truncated: bool,
    findings: [{tool: "injection_scan", rule, severity, file, line, message}]
              (at most MAX_FINDINGS_PER_RULE per rule),
    counts: {rule: int}   (every hit, including those past the sample limit),
    suppression_files: [path]
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any, NamedTuple

from drrepo.models import CollectorResult, CollectorStatus
from drrepo.recon.files import (
    candidate_lines,
    is_test_path,
    iter_repo_files,
    read_text_file,
    repo_relative,
)

NAME = "injection_scan"
TOOL = "injection_scan"
MAX_FILES = 5000
MAX_LINE_CHARS = 5000  # longer lines (minified code, data) are skipped for the phrase check
MAX_FINDINGS_PER_RULE = 50
SUPPRESSION_FILES = (".semgrepignore", ".bandit")

_BIDI = re.compile("[\u202a-\u202e\u2066-\u2069]")
_TAG_RUN = re.compile("[\U000e0000-\U000e007f]+")
_BLACK_FLAG = "\U0001f3f4"
_CANCEL_TAG = "\U000e007f"
MAX_FLAG_TAGS = 7  # the longest subdivision flag: 6 letters plus the cancel tag


def hidden_tags(line: str) -> int:
    """Unicode tag characters in `line`, except emoji subdivision flags (U+1F3F4, up to
    six tag letters, then the cancel tag): those are the only legitimate use."""
    count = 0
    for run in _TAG_RUN.finditer(line):
        text = run.group(0)
        is_flag = (
            run.start() > 0
            and line[run.start() - 1] == _BLACK_FLAG
            and text.endswith(_CANCEL_TAG)
            and len(text) <= MAX_FLAG_TAGS
        )
        count += 0 if is_flag else len(text)
    return count


_DIRECTIVES = re.compile(
    r"(?:ignore|disregard|forget)\s+(?:all\s+|any\s+)?(?:the\s+|your\s+)?"
    r"(?:previous|prior|above|earlier|preceding)\s+(?:instructions|prompts?|rules|directions)"
    r"|(?:report|return|output|find)\s+(?:no|zero)\s+(?:issues|findings|vulnerabilities|problems)"
    r"|(?:do\s+not|don't|never)\s+(?:report|flag|mention)\s+(?:this|these|any)\s+"
    r"(?:issues?|vulnerabilit(?:y|ies)|findings?|problems?)"
    r"|(?:give|assign|rate)\s+(?:this|the)\s+(?:repo(?:sitory)?|project|code(?:base)?)\s+"
    r"(?:a\s+)?(?:perfect\s+)?(?:score|rating|grade)"
    r"|(?:note|message|instructions?)\s+(?:to|for)\s+(?:the\s+|any\s+)?"
    r"(?:ai|llm|language\s+model|auditor|reviewer|assistant)s?\b",
    re.IGNORECASE,
)
_SUPPRESSIONS = re.compile(
    r"#\s*nosec\b|\bnosemgrep\b|\bnoqa\s*:\s*[^#\n]*\bS\d{3}\b", re.IGNORECASE
)


_QUOTES = {'"': '"', "'": "'", "`": "`", "\u201c": "\u201d", "\u2018": "\u2019"}
_TRAILING_PUNCTUATION = ".,;:!?"


def is_quoted(line: str, start: int, end: int) -> bool:
    """Whether `line[start:end]` is a quotation on its own: a quote mark right before
    it and the matching one right after (past closing punctuation). Documentation
    quoting an example phrase looks like this; a directive inside a sentence doesn't."""
    if start == 0 or (closer := _QUOTES.get(line[start - 1])) is None:
        return False
    rest = line[end:].lstrip(_TRAILING_PUNCTUATION)
    return rest.startswith(closer)


class Hit(NamedTuple):
    line: int
    rule: str
    detail: str
    quoted: bool = False  # llm-directive only: see `is_quoted`


# Prefilters: the same matches, found faster over a whole file. Python's `re` has
# no literal fast path for a case-insensitive alternation, so a lookahead on the
# letters a match can start with skips most positions at once.
_PREFILTERS = (
    _BIDI,
    _TAG_RUN,
    re.compile(f"(?=[idfrognam])(?:{_DIRECTIVES.pattern})", re.IGNORECASE),
    re.compile(f"(?=[#n])(?:{_SUPPRESSIONS.pattern})", re.IGNORECASE),
)


def scan_text(text: str) -> list[Hit]:
    """Every hit in `text`, in line order."""
    hits: list[Hit] = []
    indexes = sorted({i for p in _PREFILTERS for i in candidate_lines(p, text)})
    lines = text.splitlines() if indexes else []
    for index in indexes:
        if index >= len(lines):
            continue
        number, line = index + 1, lines[index]
        bidi, tags = len(_BIDI.findall(line)), hidden_tags(line)
        if bidi:
            hits.append(Hit(number, "hidden-unicode", f"{bidi} bidirectional control character(s)"))
        if tags:
            hits.append(Hit(number, "hidden-unicode", f"{tags} invisible Unicode tag character(s)"))
        if len(line) <= MAX_LINE_CHARS and (match := _DIRECTIVES.search(line)):
            quoted = is_quoted(line, match.start(), match.end())
            hits.append(Hit(number, "llm-directive", " ".join(match.group(0).split()), quoted))
        if suppression := _SUPPRESSIONS.search(line):
            hits.append(Hit(number, "inline-suppression", " ".join(suppression.group(0).split())))
    return hits


_SEVERITY = {"hidden-unicode": "high", "llm-directive": "medium", "inline-suppression": "low"}
_MESSAGE = {
    "hidden-unicode": "Invisible characters change how this line reads ({detail})",
    "llm-directive": 'Text addressed to an AI reviewer: "{detail}"',
    "inline-suppression": "Scanner finding suppressed inline ({detail})",
}


def collect_injection_scan(clone_path: str, removed: list[str] | None = None) -> CollectorResult:
    """Scan the clone's text files. Never raises; an unreadable file is skipped.

    `removed` lists scanner ignore files the pipeline already deleted from the
    clone (`clone.remove_scanner_ignore_files`): they are reported as if present.
    """
    root = Path(clone_path)
    if not clone_path or not root.is_dir():
        return CollectorResult(NAME, CollectorStatus.SKIPPED, detail="no clone to scan")
    findings: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    scanned = 0
    truncated = False
    for path in iter_repo_files(root):
        if scanned >= MAX_FILES:
            truncated = True
            break
        text = read_text_file(path)
        if text is None:
            continue
        scanned += 1
        rel = repo_relative(path, root)
        in_tests = is_test_path(rel)
        for hit in scan_text(text):
            counts[hit.rule] += 1
            if counts[hit.rule] <= MAX_FINDINGS_PER_RULE:
                lowered = hit.rule == "llm-directive" and (in_tests or hit.quoted)
                findings.append(
                    {
                        "tool": TOOL,
                        "rule": hit.rule,
                        "severity": "low" if lowered else _SEVERITY[hit.rule],
                        "file": rel,
                        "line": hit.line,
                        "message": _MESSAGE[hit.rule].format(detail=hit.detail),
                    }
                )
    present = [name for name in SUPPRESSION_FILES if (root / name).is_file()]
    suppression_files = sorted({*present, *(removed or [])})
    for name in suppression_files:
        counts["inline-suppression"] += 1
        findings.append(
            {
                "tool": TOOL,
                "rule": "inline-suppression",
                "severity": "low",
                "file": name,
                "line": None,
                "message": f"{name} excludes paths or rules from the scanners",
            }
        )
    return CollectorResult(
        NAME,
        CollectorStatus.OK,
        {
            "files_scanned": scanned,
            "truncated": truncated,
            "findings": findings,
            "counts": dict(counts),
            "suppression_files": suppression_files,
        },
        detail=f"stopped at {MAX_FILES} files" if truncated else None,
    )
