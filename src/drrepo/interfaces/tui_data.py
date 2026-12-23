"""Pure view logic for the terminal UI (`interfaces/tui.py`): frames, themes, commands.

Nothing here imports Textual, so every animation frame, colour ramp and command
parse is a plain function with a plain test. Report text is untrusted: whatever
these helpers return from a report has passed through `untrusted.one_line`, and
the app renders it as `rich.text.Text`, never as markup.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from typing import Any

from drrepo.models import RepoRef
from drrepo.report.synthesis import count_suffix, grade
from drrepo.untrusted import one_line

# ------------------------------------------------------------------ logo ---

LOGO = (
    "██████╗ ██████╗ ██████╗ ███████╗██████╗  ██████╗ ",
    "██╔══██╗██╔══██╗██╔══██╗██╔════╝██╔══██╗██╔═══██╗",
    "██║  ██║██████╔╝██████╔╝█████╗  ██████╔╝██║   ██║",
    "██║  ██║██╔══██╗██╔══██╗██╔══╝  ██╔═══╝ ██║   ██║",
    "██████╔╝██║  ██║██║  ██║███████╗██║     ╚██████╔╝",
    "╚═════╝ ╚═╝  ╚═╝╚═╝  ╚═╝╚══════╝╚═╝      ╚═════╝ ",
)
TAGLINE = "agentic health check for GitHub repositories"
NOISE = "░▒▓"
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _threshold(row: int, col: int) -> float:
    """A fixed pseudo-random number in [0, 1) per cell: the moment it appears."""
    h = (row * 73856093) ^ (col * 19349663)
    h = (h ^ (h >> 13)) * 0x5BD1E995 & 0xFFFFFFFF
    return ((h ^ (h >> 15)) & 0xFFFF) / 0x10000


def dissolve(lines: tuple[str, ...], progress: float, frame: int = 0) -> list[str]:
    """`lines` revealed pixel by pixel: at `progress` 0 nothing shows, at 1 all of it.

    A cell about to appear flickers as noise (`░▒▓`) first, like a CRT warming up.
    """
    out = []
    for r, line in enumerate(lines):
        cells = []
        for c, ch in enumerate(line):
            t = _threshold(r, c)
            if ch == " " or t < progress:
                cells.append(ch)
            elif t < progress + 0.18:
                cells.append(NOISE[(r + c + frame) % len(NOISE)])
            else:
                cells.append(" ")
        out.append("".join(cells))
    return out


def typewriter(text: str, frame: int, chars_per_frame: int = 2) -> str:
    """The first characters of `text`, more each frame, with a block cursor while typing."""
    shown = min(len(text), max(0, frame) * chars_per_frame)
    return text[:shown] + ("█" if shown < len(text) else "")


# ------------------------------------------------------------ heartbeat ---

SPARK = "▁▂▃▄▅▆▇█"
# One beat, as a fraction of the trace's height: a P wave, the QRS spike, a T wave,
# then flat line.
BEAT = (
    0.06, 0.06, 0.14, 0.18, 0.12, 0.06, 0.02, 1.0, 0.0, 0.06, 0.1,
    0.2, 0.26, 0.2, 0.1, 0.06, 0.06, 0.06, 0.06, 0.06, 0.06, 0.06,
)  # fmt: skip


def heartbeat(width: int, tick: int, rows: int = 4, *, flat: bool = False) -> list[str]:
    """An EKG trace `width` cells wide and `rows` high, top row first, that scrolls
    left one cell per tick. Each column is filled up to its height in eighths of a
    cell (`▁` to `█`). `flat` draws a flat line, for a run that failed.
    """
    top = rows * 8
    heights = [
        2 if flat else max(1, round(BEAT[(i + tick) % len(BEAT)] * top)) for i in range(width)
    ]
    lines = []
    for r in range(rows - 1, -1, -1):
        cells = []
        for h in heights:
            level = max(0, min(8, h - r * 8))
            cells.append(" " if level == 0 else SPARK[level - 1])
        lines.append("".join(cells))
    return lines


def spinner(tick: int) -> str:
    return SPINNER[tick % len(SPINNER)]


# ------------------------------------------------------------- numbers ---

_GLYPHS = {
    "0": ("111", "101", "101", "101", "111"),
    "1": ("010", "110", "010", "010", "111"),
    "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"),
    "4": ("101", "101", "111", "001", "001"),
    "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"),
    "7": ("111", "001", "001", "001", "001"),
    "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"),
    "A": ("010", "101", "111", "101", "101"),
    "B": ("110", "101", "110", "101", "110"),
    "C": ("011", "100", "100", "100", "011"),
    "D": ("110", "101", "101", "101", "110"),
    "F": ("111", "100", "110", "100", "100"),
    " ": ("0", "0", "0", "0", "0"),
}


def pixel_text(text: str, pixel: str = "██") -> list[str]:
    """`text` in a 3x5 pixel font, five rows. Unknown characters are left out."""
    rows = ["", "", "", "", ""]
    glyphs = [_GLYPHS[ch] for ch in text.upper() if ch in _GLYPHS]
    blank = " " * len(pixel)
    for n, glyph in enumerate(glyphs):
        for r in range(5):
            rows[r] += ("" if n == 0 else blank) + "".join(
                pixel if bit == "1" else blank for bit in glyph[r]
            )
    return rows


def ease_out(frame: int, frames: int) -> float:
    """0 to 1 along a cubic ease-out: fast at first, settling at the end."""
    if frames <= 0 or frame >= frames:
        return 1.0
    t = max(0.0, frame / frames)
    return 1 - (1 - t) ** 3


EIGHTHS = " ▏▎▍▌▋▊▉"


def bar(score: float, width: int) -> tuple[str, str]:
    """A score as a bar `width` cells wide, to eighth-cell precision: (filled, empty)."""
    eighths = round(max(0.0, min(100.0, score)) / 100 * width * 8)
    full, rest = divmod(eighths, 8)
    filled = "█" * full + (EIGHTHS[rest] if rest else "")
    return filled, "░" * (width - len(filled))


def score_style(score: float | None) -> str:
    """The theme colour variable for a score: `success`, `warning` or `error`."""
    if score is None:
        return "foreground-muted"
    if score >= 80:
        return "success"
    if score >= 60:
        return "warning"
    return "error"


# -------------------------------------------------------------- themes ---


@dataclass(frozen=True)
class ThemeSpec:
    """One colour theme: Textual `Theme` arguments plus the logo's gradient stops."""

    name: str
    primary: str
    secondary: str
    accent: str
    background: str
    surface: str
    panel: str
    foreground: str
    success: str
    warning: str
    error: str
    gradient: tuple[str, ...]
    dark: bool = True


THEMES = {
    t.name: t
    for t in (
        ThemeSpec(
            name="phosphor",
            primary="#33ff66",
            secondary="#1fbf4f",
            accent="#b6ff3b",
            background="#030a05",
            surface="#07140a",
            panel="#0c2212",
            foreground="#b8ffc9",
            success="#33ff66",
            warning="#e8ff3b",
            error="#ff4d4d",
            gradient=("#0f6b2c", "#33ff66", "#b6ff3b"),
        ),
        ThemeSpec(
            name="amber",
            primary="#ffb000",
            secondary="#cc7a00",
            accent="#ffd166",
            background="#0d0700",
            surface="#160d02",
            panel="#241604",
            foreground="#ffd9a0",
            success="#9be564",
            warning="#ffb000",
            error="#ff5a36",
            gradient=("#7a3e00", "#ffb000", "#ffe9a8"),
        ),
        ThemeSpec(
            name="synthwave",
            primary="#ff2bd6",
            secondary="#00e5ff",
            accent="#ffe45e",
            background="#10001f",
            surface="#1a0533",
            panel="#2a0b4d",
            foreground="#f3d9ff",
            success="#00f5a0",
            warning="#ffe45e",
            error="#ff3864",
            gradient=("#00e5ff", "#ff2bd6", "#ffe45e"),
        ),
        ThemeSpec(
            name="ice",
            primary="#7fdbff",
            secondary="#3d9be9",
            accent="#c4f1ff",
            background="#040b14",
            surface="#08131f",
            panel="#0f2133",
            foreground="#dff6ff",
            success="#5ef1c2",
            warning="#ffd479",
            error="#ff6b81",
            gradient=("#1b4f8a", "#7fdbff", "#ffffff"),
        ),
        ThemeSpec(
            name="paper",
            primary="#1f5fbf",
            secondary="#6b4fbf",
            accent="#bf4f1f",
            background="#f6f3ea",
            surface="#ece7d8",
            panel="#e0d9c4",
            foreground="#2b2b2b",
            success="#2e7d32",
            warning="#a86b00",
            error="#c62828",
            gradient=("#1f5fbf", "#6b4fbf", "#bf4f1f"),
            dark=False,
        ),
    )
}
DEFAULT_THEME = "phosphor"


def _rgb(color: str) -> tuple[int, int, int]:
    c = color.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def gradient(stops: tuple[str, ...], n: int) -> list[str]:
    """`n` colours evenly spaced along the hex colour `stops` (two or more)."""
    if n <= 0:
        return []
    if n == 1 or len(stops) == 1:
        return [stops[0]] * n
    rgb = [_rgb(s) for s in stops]
    out = []
    for i in range(n):
        x = i / (n - 1) * (len(rgb) - 1)
        k = min(int(x), len(rgb) - 2)
        f = x - k
        a, b = rgb[k], rgb[k + 1]
        out.append("#" + "".join(f"{round(a[j] + (b[j] - a[j]) * f):02x}" for j in range(3)))
    return out


def next_theme(current: str) -> str:
    names = list(THEMES)
    return names[(names.index(current) + 1) % len(names)] if current in THEMES else names[0]


# ------------------------------------------------------------ commands ---


@dataclass(frozen=True)
class CommandSpec:
    usage: str
    help: str


COMMANDS = {
    "audit": CommandSpec("/audit <repo> [--ref R] [--shallow]", "full audit (LLM when configured)"),
    "quick": CommandSpec("/quick <repo> [--ref R]", "deterministic audit, no LLM calls"),
    "diff": CommandSpec(
        "/diff <repo> <base> [head]", "new, worse and fixed issues between commits"
    ),
    "history": CommandSpec("/history <repo>", "recorded scores of a repository"),
    "reports": CommandSpec("/reports", "recent reports; pick one to reopen"),
    "export": CommandSpec(
        "/export [html,md,json,sarif,cdx]", "write the open report (default html)"
    ),
    "theme": CommandSpec("/theme [name]", "switch colour theme (" + ", ".join(THEMES) + ")"),
    "help": CommandSpec("/help", "this list"),
    "clear": CommandSpec("/clear", "back to the start screen"),
    "quit": CommandSpec("/quit", "leave (ctrl+q)"),
}
ALIASES = {"q": "quit", "exit": "quit", "h": "help", "?": "help", "analyze": "audit"}
EXPORT_FORMATS = ("html", "md", "json", "sarif", "cdx", "summary")


@dataclass(frozen=True)
class Command:
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    error: str = ""


def _repo(value: str) -> str:
    """A repository argument as `owner/name`; raises ValueError like `RepoRef.parse`."""
    return RepoRef.parse(value).full_name


def parse_command(text: str) -> Command:
    """The prompt's text as a command. Bare text is a repository to audit.

    Never raises: a malformed command comes back with `error` set.
    """
    text = text.strip()
    if not text:
        return Command("noop")
    if not text.startswith("/"):
        try:
            return Command("audit", {"repo": _repo(text.split()[0])})
        except ValueError:
            return Command("error", error="Not a GitHub repository. Paste a URL, or type /help.")
    try:
        words = shlex.split(text[1:])
    except ValueError as e:
        return Command("error", error=f"Could not read that command: {e}")
    if not words:
        return Command("help")
    name = ALIASES.get(words[0].lower(), words[0].lower())
    rest = words[1:]
    if name not in COMMANDS:
        return Command("error", error=f"Unknown command /{words[0]}. Type /help.")
    usage = COMMANDS[name].usage
    try:
        if name in ("audit", "quick"):
            args: dict[str, Any] = {"ref": None, "shallow": False}
            positional = []
            i = 0
            while i < len(rest):
                if rest[i] == "--ref" and i + 1 < len(rest):
                    args["ref"] = rest[i + 1]
                    i += 2
                    continue
                if rest[i] == "--shallow" and name == "audit":
                    args["shallow"] = True
                elif rest[i].startswith("-"):
                    return Command("error", error=f"Unknown option {rest[i]}. Usage: {usage}")
                else:
                    positional.append(rest[i])
                i += 1
            if len(positional) != 1:
                return Command("error", error=f"Usage: {usage}")
            return Command(name, {**args, "repo": _repo(positional[0])})
        if name == "diff":
            if len(rest) not in (2, 3):
                return Command("error", error=f"Usage: {usage}")
            return Command(
                name,
                {
                    "repo": _repo(rest[0]),
                    "base": rest[1],
                    "head": rest[2] if len(rest) == 3 else None,
                },
            )
        if name == "history":
            if len(rest) != 1:
                return Command("error", error=f"Usage: {usage}")
            return Command(name, {"repo": _repo(rest[0])})
        if name == "export":
            formats = tuple(f for f in ",".join(rest).split(",") if f) or ("html",)
            unknown = [f for f in formats if f not in EXPORT_FORMATS]
            if unknown:
                return Command(
                    "error",
                    error=f"Unknown format {', '.join(unknown)}; choose from {', '.join(EXPORT_FORMATS)}",
                )
            return Command(name, {"formats": formats})
        if name == "theme":
            if rest and rest[0] not in THEMES:
                return Command(
                    "error", error=f"Unknown theme {rest[0]}; choose from {', '.join(THEMES)}"
                )
            return Command(name, {"theme": rest[0] if rest else None})
    except ValueError as e:
        return Command("error", error=str(e))
    if rest:
        return Command("error", error=f"Usage: {usage}")
    return Command(name)


def suggest(text: str, recent: list[str]) -> str | None:
    """Tab completion for the prompt: a command name, or a recent repository after it."""
    if not text.startswith("/"):
        return next((r for r in recent if r.lower().startswith(text.lower()) and r != text), None)
    head, sep, tail = text[1:].partition(" ")
    if not sep:
        names = [*COMMANDS, *[a for a in ALIASES if len(a) > 2]]
        match = next((n for n in names if n.startswith(head.lower()) and n != head), None)
        return f"/{match} " if match else None
    if head in ("audit", "quick", "diff", "history") and " " not in tail:
        match = next((r for r in recent if r.lower().startswith(tail.lower()) and r != tail), None)
        return f"/{head} {match}" if match else None
    if head == "theme" and " " not in tail:
        match = next((n for n in THEMES if n.startswith(tail) and n != tail), None)
        return f"/theme {match}" if match else None
    return None


# --------------------------------------------------------------- report ---

SEVERITIES = ("critical", "high", "medium", "low")
SEVERITY_STYLE = {"critical": "error", "high": "error", "medium": "warning", "low": "secondary"}
SEVERITY_MARK = {"critical": "◆◆", "high": "◆", "medium": "▲", "low": "·"}


def label(name: str) -> str:
    return name.replace("_", " ").title()


def location(issue: dict[str, Any]) -> str:
    if not issue.get("file"):
        return ""
    where = one_line(issue["file"], 120)
    return f"{where}:{issue['line']}" if isinstance(issue.get("line"), int) else where


@dataclass(frozen=True)
class Headline:
    name: str
    url: str
    commit: str
    score: float
    grade: str
    counts: dict[str, int]
    trend: str


def headline(report: dict[str, Any]) -> Headline:
    repo = report.get("repository") or {}
    score = float(report.get("overall_score") or 0)
    history = report.get("score_history") or {}
    delta = history.get("overall_score_delta")
    trend = (
        f"{delta:+.1f} since {one_line(str(history.get('previous_timestamp', ''))[:10])}"
        if isinstance(delta, int | float)
        else ""
    )
    counts = report.get("issue_counts") or {}
    return Headline(
        name=one_line(repo.get("full_name") or repo.get("name") or "unknown", 80),
        url=one_line(repo.get("url") or "", 200),
        commit=one_line(str(repo.get("commit_sha") or "")[:12]),
        score=score,
        grade=grade(score),
        counts={s: int(counts.get(s, 0) or 0) for s in SEVERITIES},
        trend=trend,
    )


@dataclass(frozen=True)
class CategoryRow:
    name: str
    label: str
    score: float | None
    depth: str
    summary: str
    notes: tuple[str, ...]


def category_rows(report: dict[str, Any]) -> list[CategoryRow]:
    rows = []
    for name, cs in (report.get("category_scores") or {}).items():
        assessed = cs.get("assessed", True)
        rows.append(
            CategoryRow(
                name=name,
                label=label(name),
                score=float(cs.get("score") or 0) if assessed else None,
                depth=str(cs.get("investigation_depth") or "shallow"),
                summary=one_line(cs.get("summary") or "", 400),
                notes=tuple(one_line(n, 200) for n in cs.get("notes") or []),
            )
        )
    return rows


@dataclass(frozen=True)
class IssueRow:
    index: int
    severity: str
    category: str
    title: str
    where: str


def issue_rows(report: dict[str, Any], severity: str | None = None) -> list[IssueRow]:
    """The report's issues, worst first as the report orders them; `severity` filters."""
    rows = []
    for i, issue in enumerate(report.get("issues") or []):
        sev = str(issue.get("severity", "low"))
        if severity and sev != severity:
            continue
        rows.append(
            IssueRow(
                index=i,
                severity=sev if sev in SEVERITIES else "low",
                category=label(str(issue.get("category", ""))),
                title=one_line(issue.get("title", ""), 160) + count_suffix(issue, mark="x"),
                where=location(issue),
            )
        )
    return rows


def clip(text: str, width: int) -> str:
    """`text` cut to `width` characters, with an ellipsis when cut."""
    return text if len(text) <= width else text[: max(0, width - 1)] + "…"


def issue_detail(issue: dict[str, Any]) -> list[tuple[str, str]]:
    """(heading, sanitized text) pairs describing one issue, empty fields left out."""
    rule = "/".join(one_line(issue.get(k) or "", 80) for k in ("source", "rule_id") if issue.get(k))
    others = [
        location(loc)
        for loc in (issue.get("locations") or [])[1:6]
        if isinstance(loc, dict) and loc.get("file")
    ]
    pairs = [
        ("Where", location(issue)),
        ("Rule", rule),
        ("What", one_line(issue.get("description") or "", 800)),
        ("Fix", one_line(issue.get("recommendation") or "", 800)),
        ("Evidence", one_line(issue.get("evidence") or "", 400)),
        ("Also at", ", ".join(others)),
    ]
    return [(k, v) for k, v in pairs if v]


def history_rows(
    runs: list[dict[str, Any]], limit: int = 12
) -> list[tuple[str, str, float | None]]:
    """(when, commit, overall) per recorded run, newest last."""
    rows = []
    for run in runs[-limit:]:
        overall = run.get("overall_score")
        rows.append(
            (
                one_line(str(run.get("timestamp", ""))[:16].replace("T", " ")),
                one_line(str(run.get("commit_sha") or "")[:12]),
                float(overall) if isinstance(overall, int | float) else None,
            )
        )
    return rows


def sparkline(values: list[float | None]) -> str:
    """Scores 0-100 as one row of block heights; a missing value is a space."""
    return "".join(
        " " if v is None else SPARK[min(7, int(max(0.0, min(100.0, v)) / 100 * 7.999))]
        for v in values
    )
