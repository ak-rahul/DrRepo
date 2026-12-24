"""Handling text that came from the analyzed repository (or a third party about it).

Everything a repository contains is hostile input to DrRepo's prompts and
renderers: a README, a comment, a file name, a commit message, a package's
deprecation notice. This module is the one place that makes such text safe to
pass on:

- `sanitize` removes what a reader can't see but a model or terminal acts on:
  ANSI/OSC escape sequences, control characters, Unicode tag characters
  (invisible ASCII look-alikes used to smuggle instructions to a model),
  bidirectional overrides ("Trojan Source", CVE-2021-42574) and zero-width
  characters. It can also cap the length.
- `fence` wraps text in markers carrying a random nonce, so text inside a
  prompt can't close its own fence (a planted `README>>>` stays inside).
- `unfence` removes those markers again, for traces shown to people.

Pure functions, no I/O.
"""

from __future__ import annotations

import bisect
import re
import secrets

TRUNCATION_MARK = " \u2026 [truncated]"

# CSI (ESC [ ... final byte), OSC (ESC ] ... BEL or ESC \), and any other ESC + one char.
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b.?")
# C0 controls except tab and newline, DEL, and C1 controls.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# Invisible characters a model reads but a person doesn't see.
_HIDDEN_RE = re.compile(
    "["
    "\U000e0000-\U000e007f"  # Unicode tag characters
    "\u202a-\u202e"  # bidi embeddings and overrides
    "\u2066-\u2069"  # bidi isolates
    "\u200e\u200f\u061c"  # bidi marks
    "\u200b-\u200d\u2060\ufeff"  # zero-width space/joiners, word joiner, BOM
    "\u2061-\u2064"  # invisible math operators
    "\u2028\u2029"  # line and paragraph separators
    "\u00ad\u034f\u180e\u17b4\u17b5"  # soft hyphen, grapheme joiner, other invisibles
    "\u115f\u1160\u3164\uffa0"  # Hangul fillers, rendered blank
    "\ufe00-\ufe0f\U000e0100-\U000e01ef"  # variation selectors: can carry hidden bytes
    "\ufff9-\ufffb"  # interlinear annotation marks
    "]"
)
_LABEL_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,31}\Z")
# Opening and closing markers, matched separately: one regex with a lazy body
# and a back-reference rescans to the end of the text for every unclosed
# opening, which is quadratic in text the repository controls.
_FENCE_OPEN_RE = re.compile(r"<<<([A-Z][A-Z0-9_]{0,31}-[0-9a-f]{8})\n")
_FENCE_CLOSE_RE = re.compile(r"\n([A-Z][A-Z0-9_]{0,31}-[0-9a-f]{8})>>>")


def sanitize(text: object, max_chars: int | None = None) -> str:
    """`text` without escape sequences, control characters or invisible characters.

    Tabs and newlines stay; `\\r\\n` becomes `\\n`. With `max_chars`, longer text
    is cut and ends with `TRUNCATION_MARK`.
    """
    clean = str(text or "").replace("\r\n", "\n")
    clean = _ANSI_RE.sub("", clean)
    clean = _CONTROL_RE.sub("", clean)
    clean = _HIDDEN_RE.sub("", clean)
    if max_chars is not None and len(clean) > max_chars:
        clean = clean[: max(0, max_chars - len(TRUNCATION_MARK))].rstrip() + TRUNCATION_MARK
    return clean


def one_line(text: object, max_chars: int | None = None) -> str:
    """`sanitize`d text on a single line: for logs and terminal tables."""
    return " ".join(sanitize(text, max_chars).split())


def fence(label: str, text: object, max_chars: int | None = None) -> str:
    """`text`, sanitized and with secrets redacted, between `<<<LABEL-nonce` and
    `LABEL-nonce>>>` lines.

    The nonce is random per call, so text inside can't contain the closing marker.
    Every prompt input and tool result passes through here, so this is where a
    key found in the analyzed repository is kept from the LLM provider. Redaction
    runs after sanitizing (a zero-width character or escape inside a key would
    otherwise hide it from the patterns, then be removed) and before the cut (a
    key cut short no longer matches).
    """
    from drrepo.recon.secrets import redact_secrets  # here: keeps this module a leaf

    if not _LABEL_RE.match(label):
        raise ValueError(f"fence label must be upper-case letters, digits or _: {label!r}")
    marker = f"{label}-{secrets.token_hex(4)}"
    body = sanitize(redact_secrets(sanitize(text)), max_chars)
    return f"<<<{marker}\n{body}\n{marker}>>>"


def unfence(text: str) -> str:
    """`text` with every `fence` wrapper removed (the content stays).

    Each opening pairs with the first matching closing marker after it, and
    fences nested inside a removed one stay as they are. Linear in `text`.
    """
    closings: dict[str, list[int]] = {}
    for match in _FENCE_CLOSE_RE.finditer(text):
        closings.setdefault(match.group(1), []).append(match.start())
    if not closings:
        return text
    parts: list[str] = []
    pos = 0
    while opening := _FENCE_OPEN_RE.search(text, pos):
        marker = opening.group(1)
        starts = closings.get(marker, [])
        index = bisect.bisect_left(starts, opening.end())
        if index == len(starts):
            parts.append(text[pos : opening.end()])
            pos = opening.end()
            continue
        parts += (text[pos : opening.start()], text[opening.end() : starts[index]])
        pos = starts[index] + len(marker) + 4  # "\n" + marker + ">>>"
    parts.append(text[pos:])
    return "".join(parts)
