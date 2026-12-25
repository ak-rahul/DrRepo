"""High-precision secret scanner for committed credentials.

Findings never include the secret itself, only its type and location. Secrets
under test/fixture/example paths are still reported, at LOW severity: test
suites routinely commit throwaway keys (e.g. `tests/certs/server.key`).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

from drrepo.recon.files import candidate_lines, iter_repo_files, read_text_file, repo_relative

# (name, regex, entropy threshold). Provider-specific prefixes are precise
# enough on their own; the generic assignment rule needs an entropy floor on
# the captured *value* to stay quiet on placeholders like "your_api_key_here".
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str], float]] = [
    ("AWS Access Key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), 3.0),
    ("GitHub Token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), 3.0),
    ("GitHub Fine-Grained Token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{50,}\b"), 3.0),
    ("Slack Token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), 3.0),
    ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), 3.0),
    ("GitLab Token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"), 3.0),
    ("Stripe Live Key", re.compile(r"\b[sr]k_live_[0-9A-Za-z]{24,}\b"), 3.0),
    ("npm Token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), 3.0),
    ("PyPI Token", re.compile(r"\bpypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{50,}"), 3.0),
    ("Hugging Face Token", re.compile(r"\bhf_[A-Za-z]{34}\b"), 3.0),
    # Before the OpenAI rule, whose `sk-` prefix would also match them.
    ("OpenRouter API Key", re.compile(r"\bsk-or-v1-[0-9a-f]{64}\b"), 3.0),
    ("Anthropic API Key", re.compile(r"\bsk-ant-(?:api|admin)\d{2}-[A-Za-z0-9_-]{80,}"), 3.5),
    ("OpenAI API Key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}\b"), 3.5),
    ("Groq API Key", re.compile(r"\bgsk_[A-Za-z0-9]{40,}\b"), 3.5),
    (
        "Private Key Block",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY(?: BLOCK)?-----"),
        0.0,
    ),
    (
        "Generic Secret Assignment",
        re.compile(
            r"\b(?:api[_-]?key|secret[_-]?key|client[_-]?secret|access[_-]?token|auth[_-]?token|password|passwd)\b"
            r"\s*[:=]\s*['\"]([A-Za-z0-9_\-+/=]{16,})['\"]",
            re.IGNORECASE,
        ),
        3.5,
    ),
]
# Literals each provider pattern requires: a pattern runs on a file only if one
# occurs in it (a substring test is far cheaper than a regex that starts with \b).
_LITERALS: dict[str, tuple[str, ...]] = {
    "AWS Access Key": ("AKIA", "ASIA"),
    "GitHub Token": ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"),
    "GitHub Fine-Grained Token": ("github_pat_",),
    "Slack Token": ("xox",),
    "Google API Key": ("AIza",),
    "GitLab Token": ("glpat-",),
    "Stripe Live Key": ("k_live_",),
    "npm Token": ("npm_",),
    "PyPI Token": ("pypi-AgEIcHlwaS5vcmc",),
    "Hugging Face Token": ("hf_",),
    "OpenRouter API Key": ("sk-or-v1-",),
    "Anthropic API Key": ("sk-ant-",),
    "OpenAI API Key": ("sk-",),
    "Groq API Key": ("gsk_",),
    "Private Key Block": ("-----BEGIN ",),
}
# The case-insensitive generic rule has no literal; a lookahead on the letters
# its keywords start with makes the regex skip most positions instead.
_GENERIC = "Generic Secret Assignment"
_PREFILTERS: dict[str, re.Pattern[str]] = {
    name: re.compile(f"(?=[apcs])(?:{pattern.pattern})", re.IGNORECASE)
    if name == _GENERIC
    else pattern
    for name, pattern, _ in _SECRET_PATTERNS
}


def _candidate_lines(text: str) -> list[int]:
    """Lines of `text` that any secret pattern matches (see files.candidate_lines)."""
    lines: set[int] = set()
    for name, prefilter in _PREFILTERS.items():
        literals = _LITERALS.get(name)
        if literals is None or any(literal in text for literal in literals):
            lines.update(candidate_lines(prefilter, text))
    return sorted(lines)


_PLACEHOLDER_RE = re.compile(r"(?i)(your|example|sample|dummy|changeme|placeholder|xxxx|test|fake)")
_SKIP_SUFFIXES = {".lock", ".min.js", ".map", ".svg", ".snap"}


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    length = len(s)
    return -sum((n / length) * math.log2(n / length) for n in Counter(s).values())


_FIXTURE_DIRS = {
    "test",
    "tests",
    "testing",
    "testdata",
    "fixtures",
    "__fixtures__",
    "examples",
    "example",
    "samples",
    "mocks",
}


def is_fixture_path(rel_path: str) -> bool:
    """True if a repo-relative path is inside a test/fixture/example directory."""
    return any(part.lower() in _FIXTURE_DIRS for part in rel_path.split("/")[:-1])


_PEM_LABEL = r"(?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?"
# Between the pieces of a key: line breaks (real, or escaped in a string literal),
# indentation, and the quotes, `+` and commas of a key split across literals.
_PEM_GAP = r"""(?:\s|\\[rn]|["'+,])+"""
# What a key's body is made of: base64 runs, a padded tail, a PGP checksum, and
# the RFC 1421 / armor header lines of an encrypted or PGP key. Each piece must
# end at a gap or the footer, so code after a header literal is never taken.
_PEM_PIECE = (
    r"(?:(?:Proc-Type|DEK-Info|Version|Comment|Hash):[^\n\\\"']*"
    r"|[A-Za-z0-9+/]{16,}={0,2}|[A-Za-z0-9+/]{1,15}={1,2}|=[A-Za-z0-9+/]{4}"
    # A short last line: before the footer, or where the text was cut.
    rf"|[A-Za-z0-9+/]{{1,15}}(?=(?:{_PEM_GAP})?-----END |\Z))"
    r"""(?=\s|\\[rn]|["'+,]|-----END |\Z)"""
)
# A private key: its header, the body pieces that follow it, and its footer when
# present. Source that only names the header (a PEM parser) loses just the
# header, never the code after it.
_PRIVATE_KEY_BLOCK = re.compile(
    rf"-----BEGIN {_PEM_LABEL}-----"
    rf"(?:{_PEM_GAP}{_PEM_PIECE})*"
    rf"(?:(?:{_PEM_GAP})?-----END {_PEM_LABEL}-----)?"
)
_KEY_MARK = "[REDACTED Private Key Block]"
# One full line of a key's body: 64 base64 characters (PEM) or 70 (OpenSSH).
_BODY_RUN = re.compile(
    r"(?<![A-Za-z0-9+/=])(?:[A-Za-z0-9+/]{70}|[A-Za-z0-9+/]{64})(?![A-Za-z0-9+/])"
)
_BODY_PREFILTER = re.compile(r"[A-Za-z0-9+/]{64}")
# A key's body line holds nothing after its run but a line break, quotes or the
# `+`/`,` of a split literal, and before it only indentation, a line-number gutter
# (`  12| `), a search hit's `path:12:` or an assignment. An SRI hash
# (integrity="sha384-...") or a value inside markup is none of those.
_BODY_AFTER = re.compile(r"""(?:\s|\\[rn]|["'+,;)])*""")
_BODY_BEFORE_END = ("|", ":", "=", "(", "[")
# Neutral: a headerless run may be any base64 (a blob, a test vector), so the
# marker doesn't tell a reader (or an agent) that a private key was found.
_BODY_MARK = "[REDACTED Base64 Block]"


def _redact_key_block(match: re.Match[str]) -> str:
    # The line breaks stay, so line numbers after the key still match the file.
    return _KEY_MARK + "\n" * match.group(0).count("\n")


def _is_body_run(token: str) -> bool:
    # Mixed case and digits: a key's base64, not a hex digest or a word run.
    return (
        any(c.isupper() for c in token)
        and any(c.islower() for c in token)
        and any(c.isdigit() for c in token)
    )


def _is_body_line(line: str, run: re.Match[str]) -> bool:
    """Whether `run` is shaped like a key body line within `line` (`_BODY_AFTER`)."""
    if not _BODY_AFTER.fullmatch(line, run.end()):
        return False
    before = line[: run.start()].rstrip(" \t\"'+,")
    return before.endswith(_BODY_BEFORE_END) if before else True


def _redact_headerless_body(text: str) -> str:
    """Body lines of a key whose header isn't in `text` (a line range or search
    hit from inside it): two or more adjacent lines that each hold one full-width
    base64 run, and little else (`_is_body_line`), lose that run. One such line
    alone is left (a hash, a token)."""
    if not _BODY_PREFILTER.search(text):
        return text
    lines = text.split("\n")
    hits = []
    for line in lines:
        found = [m for m in _BODY_RUN.finditer(line) if _is_body_run(m.group(0))]
        hits.append(found[-1] if found and _is_body_line(line, found[-1]) else None)
    for index, hit in enumerate(hits):
        neighbours = (
            hits[index - 1] if index else None,
            hits[index + 1] if index + 1 < len(hits) else None,
        )
        if hit is not None and any(n is not None for n in neighbours):
            line = lines[index]
            lines[index] = line[: hit.start()] + _BODY_MARK + line[hit.end() :]
    return "\n".join(lines)


def redact_secrets(text: str) -> str:
    """`text` with every value the secret scanner would report replaced by
    `[REDACTED <rule>]`, and every private key block removed.

    Applied to everything sent to an LLM (`untrusted.fence`), so a key found in
    the analyzed repository never reaches the provider, an agent's quoted
    evidence, or the investigation trace in the report.
    """
    if not text:
        return text
    if "-----BEGIN " in text:
        text = _PRIVATE_KEY_BLOCK.sub(_redact_key_block, text)
    text = _redact_headerless_body(text)
    for name, _pattern, min_entropy in _SECRET_PATTERNS:
        if name == "Private Key Block":
            continue
        literals = _LITERALS.get(name)
        if literals is not None and not any(literal in text for literal in literals):
            continue

        def replace(match: re.Match[str], name: str = name, floor: float = min_entropy) -> str:
            group = match.lastindex or 0
            value = match.group(group)
            if _PLACEHOLDER_RE.search(value) or _shannon_entropy(value) < floor:
                return match.group(0)
            start, end = match.span(group)
            whole = match.group(0)
            offset = match.start()
            return f"{whole[: start - offset]}[REDACTED {name}]{whole[end - offset :]}"

        text = _PREFILTERS[name].sub(replace, text)
    return text


def match_secret(line: str) -> str | None:
    """The secret rule `line` matches, or None. Placeholders and low-entropy values never match."""
    if len(line) > 2000:  # minified bundles; not worth the regex cost
        return None
    for name, pattern, min_entropy in _SECRET_PATTERNS:
        # Every match, not just the first: a placeholder earlier on the line
        # must not hide a real key after it.
        for match in pattern.finditer(line):
            value = match.group(match.lastindex or 0)
            if _PLACEHOLDER_RE.search(value) or _shannon_entropy(value) < min_entropy:
                continue
            return name
    return None


def secret_severity(rule: str, rel_path: str) -> str:
    """CRITICAL for a provider key, HIGH for a generic assignment, LOW under test/fixture paths."""
    if is_fixture_path(rel_path):
        return "LOW"
    return "CRITICAL" if rule != "Generic Secret Assignment" else "HIGH"


def is_scannable(rel_path: str) -> bool:
    return not any(rel_path.endswith(s) for s in _SKIP_SUFFIXES)


def scan_secrets(root: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for path in iter_repo_files(root):
        rel = repo_relative(path, root)
        if not is_scannable(rel):
            continue
        text = read_text_file(path)
        if text is None:
            continue
        indexes = _candidate_lines(text)
        lines = text.splitlines() if indexes else []
        for index in indexes:
            if index >= len(lines):
                continue
            line_no, line = index + 1, lines[index]
            name = match_secret(line)
            if name is None:
                continue  # one finding per line at most
            fixture = is_fixture_path(rel)
            findings.append(
                {
                    "tool": "secret_scan",
                    "rule": name,
                    "message": (
                        f"Possible {name} in a test/fixture path; confirm it is a dummy credential"
                        if fixture
                        else f"Possible {name} committed to source"
                    ),
                    # Test suites routinely commit throwaway keys and certs (e.g.
                    # tests/certs/server.key); still reported, but not as critical.
                    "severity": secret_severity(name, rel),
                    "file": rel,
                    "line": line_no,
                }
            )
    return findings
