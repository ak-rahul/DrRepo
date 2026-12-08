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
- `hidden_chars` counts the invisible characters `sanitize` would remove; the
  prompt-injection collector reports them.

Pure functions, no I/O.
"""

from __future__ import annotations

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
    "]"
)
_BIDI_RE = re.compile("[\u202a-\u202e\u2066-\u2069]")
_TAG_RE = re.compile("[\U000e0000-\U000e007f]")
_LABEL_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
_FENCE_RE = re.compile(r"<<<([A-Z][A-Z0-9_]{0,31})-([0-9a-f]{8})\n(.*?)\n\1-\2>>>", re.DOTALL)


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
    """`text`, sanitized, between `<<<LABEL-nonce` and `LABEL-nonce>>>` lines.

    The nonce is random per call, so text inside can't contain the closing marker.
    """
    if not _LABEL_RE.match(label):
        raise ValueError(f"fence label must be upper-case letters, digits or _: {label!r}")
    marker = f"{label}-{secrets.token_hex(4)}"
    return f"<<<{marker}\n{sanitize(text, max_chars)}\n{marker}>>>"


def unfence(text: str) -> str:
    """`text` with every `fence` wrapper removed (the content stays)."""
    return _FENCE_RE.sub(lambda m: m.group(3), text)


def hidden_chars(text: str) -> dict[str, int]:
    """Counts of invisible characters in `text`: bidi controls and Unicode tag characters."""
    return {"bidi": len(_BIDI_RE.findall(text)), "tag": len(_TAG_RE.findall(text))}
