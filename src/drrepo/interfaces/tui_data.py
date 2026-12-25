"""Pure view logic for the terminal UI (`interfaces/tui.py`): frames, themes, commands.

Nothing here imports Textual, so every animation frame, colour ramp and command
parse is a plain function with a plain test. Report text is untrusted: whatever
these helpers return from a report has passed through `untrusted.one_line`, and
the app renders it as `rich.text.Text`, never as markup.
"""

from __future__ import annotations

import shlex
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from drrepo.config import SUPPORTED_PROVIDERS, Config
from drrepo.interfaces.keys import ALL_TARGETS, KEY_TARGETS, expand_targets, mask, variables
from drrepo.interfaces.ui_data import matches
from drrepo.models import RepoRef
from drrepo.paths import FOLDERS
from drrepo.report.synthesis import count_suffix, grade
from drrepo.untrusted import one_line

# ------------------------------------------------------------------ logo ---

TAGLINE = "agentic health check for GitHub repositories"
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def typewriter(text: str, frame: int, chars_per_frame: int = 2) -> str:
    """The first characters of `text`, more each frame, with a block cursor while typing."""
    shown = min(len(text), max(0, frame) * chars_per_frame)
    return text[:shown] + ("█" if shown < len(text) else "")


# ------------------------------------------------------------- spinner ---

SPARK = "▁▂▃▄▅▆▇█"


def spinner(tick: int) -> str:
    return SPINNER[tick % len(SPINNER)]


# ------------------------------------------------------------- numbers ---


def ease_out(frame: int, frames: int) -> float:
    """0 to 1 along a cubic ease-out: fast at first, settling at the end."""
    if frames <= 0 or frame >= frames:
        return 1.0
    t = max(0.0, frame / frames)
    return 1 - (1 - t) ** 3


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
    ramp: tuple[str, ...]  # eight steps, dark to bright: the pixel art's colours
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
            ramp=(
                "#020a04",
                "#05200c",
                "#0a3c16",
                "#106624",
                "#1a9a34",
                "#3cd650",
                "#a4ffa8",
                "#e8ffe8",
            ),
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
            ramp=(
                "#1e1206",
                "#4a2c08",
                "#86520c",
                "#c48412",
                "#f0b424",
                "#ffe066",
                "#fff6c4",
                "#ffffff",
            ),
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
            ramp=(
                "#1a0516",
                "#3d0a33",
                "#701560",
                "#b0228f",
                "#f53cd1",
                "#ff86e6",
                "#ffd2f6",
                "#ffffff",
            ),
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
            ramp=(
                "#0c1430",
                "#162c5c",
                "#1f4f94",
                "#2f7fcc",
                "#58b4ec",
                "#9bdcff",
                "#d8f4ff",
                "#ffffff",
            ),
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
            ramp=(
                "#081830",
                "#0e2e5a",
                "#14508c",
                "#1c76bc",
                "#36a2e0",
                "#78ccf4",
                "#c4ecff",
                "#ffffff",
            ),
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


EXPORT_FORMATS = ("html", "md", "json", "sarif", "cdx", "summary")
COMMANDS = {
    "audit": CommandSpec("/audit <repo> [--ref R] [--shallow]", "full audit (LLM when configured)"),
    "quick": CommandSpec("/quick <repo> [--ref R]", "deterministic audit, no LLM calls"),
    "diff": CommandSpec(
        "/diff <repo> <base> [head]", "new, worse and fixed issues between commits"
    ),
    "compare": CommandSpec(
        "/compare <repo> <repo> [--fresh]",
        "two repositories side by side (their latest reports, or new audits)",
    ),
    "history": CommandSpec("/history <repo>", "recorded scores of a repository"),
    "reports": CommandSpec("/reports", "recent reports; pick one to reopen"),
    "find": CommandSpec(
        "/find [text]", "show issues matching text (title, file, rule); /find clears"
    ),
    "deps": CommandSpec("/deps [vulnerable]", "the open report's dependencies and licenses"),
    "trace": CommandSpec("/trace [category]", "every tool call the investigators made"),
    "details": CommandSpec("/details", "plan, LLM usage, models, scanner versions, collectors"),
    "suppress": CommandSpec(
        "/suppress <reason>", "mark the selected issue a false positive (90 days)"
    ),
    "export": CommandSpec(
        "/export [" + ",".join(EXPORT_FORMATS) + "]", "write the open report (default html)"
    ),
    "open": CommandSpec(
        "/open [" + "|".join(FOLDERS) + "]",
        "show the reports (default), data or log folder in the file manager",
    ),
    "keys": CommandSpec("/keys", "which API keys are set (masked) and the active provider"),
    "set-keys": CommandSpec(
        "/set-keys [" + "|".join(KEY_TARGETS) + "|all ...] [--session]",
        "paste keys at a hidden prompt, one after another (none named: pick from a list);"
        " saved to .env.local (--session: this session only)",
    ),
    "unset-keys": CommandSpec(
        "/unset-keys [" + "|".join(KEY_TARGETS) + "|all ...] [--session]",
        "remove keys from .env.local and the OS keyring (none named: pick from a list);"
        " --session: stop using them until you quit, files untouched",
    ),
    "provider": CommandSpec(
        "/provider <" + "|".join(SUPPORTED_PROVIDERS) + "> [model] [--session]",
        "switch the LLM provider (and model); saved to .env.local (--session: not saved)",
    ),
    "fallback": CommandSpec(
        "/fallback <" + "|".join(SUPPORTED_PROVIDERS) + "|off> [model] [--session]",
        "the provider used when the main one refuses or fails (--session: not saved)",
    ),
    "session": CommandSpec(
        "/session [reset]", "what this session changed without saving; reset undoes it"
    ),
    "theme": CommandSpec("/theme [name]", "switch colour theme (" + ", ".join(THEMES) + ")"),
    "help": CommandSpec("/help", "this list"),
    "clear": CommandSpec("/clear", "back to the start screen"),
    "quit": CommandSpec("/quit", "leave (ctrl+q)"),
}
# `/set-keys`, `/unset-keys`, `/provider`, `/fallback`: this session only, never written.
SESSION_FLAG = "--session"
ALIASES = {
    "q": "quit",
    "exit": "quit",
    "h": "help",
    "?": "help",
    "analyze": "audit",
    "key": "set-keys",
    "unkey": "unset-keys",
}


@dataclass(frozen=True)
class Command:
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    error: str = ""


def _repo(value: str) -> str:
    """A repository argument as its `full_name` (which `RepoRef.parse` reads back);
    raises ValueError like `RepoRef.parse`."""
    return RepoRef.parse(value).full_name


def split_words(text: str) -> list[str]:
    """Shell-style words with quotes for spaces, but a backslash is kept as typed:
    POSIX `shlex.split` would eat the ones in a Windows path (C:\\src\\repo)."""
    lexer = shlex.shlex(text, posix=True)
    lexer.whitespace_split = True
    lexer.escape = ""
    lexer.commenters = ""
    return list(lexer)


def parse_command(text: str) -> Command:
    """The prompt's text as a command. Bare text is a repository to audit.

    Never raises: a malformed command comes back with `error` set.
    """
    text = text.strip()
    if not text:
        return Command("noop")
    if not text.startswith("/"):
        try:
            # The whole text first: a pasted local path may hold spaces.
            try:
                return Command("audit", {"repo": _repo(text.strip("\"'"))})
            except ValueError:
                return Command("audit", {"repo": _repo(text.split()[0])})
        except ValueError:
            return Command(
                "error",
                error="Not a repository: paste a GitHub, GitLab or Bitbucket URL, "
                "a local git folder, or type /help.",
            )
    try:
        words = split_words(text[1:])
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
                if rest[i] == "--ref":
                    if i + 1 == len(rest):
                        return Command("error", error=f"--ref needs a value. Usage: {usage}")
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
        if name == "compare":
            fresh = "--fresh" in rest
            repos = [r for r in rest if r != "--fresh"]
            if len(repos) != 2 or any(r.startswith("-") for r in repos):
                return Command("error", error=f"Usage: {usage}")
            return Command(name, {"a": _repo(repos[0]), "b": _repo(repos[1]), "fresh": fresh})
        if name == "find":
            return Command(name, {"query": " ".join(rest)})
        if name == "deps":
            if rest not in ([], ["vulnerable"], ["--vulnerable"]):
                return Command("error", error=f"Usage: {usage}")
            return Command(name, {"vulnerable": bool(rest)})
        if name == "trace":
            if len(rest) > 1:
                return Command("error", error=f"Usage: {usage}")
            category = rest[0].lower().replace("-", "_") if rest else None
            return Command(name, {"category": category})
        if name == "suppress":
            reason = " ".join(rest).strip()
            if not reason:
                return Command("error", error=f"Say why it doesn't apply. Usage: {usage}")
            return Command(name, {"reason": reason})
        if name == "export":
            formats = tuple(f.lower() for f in ",".join(rest).split(",") if f) or ("html",)
            unknown = [f for f in formats if f not in EXPORT_FORMATS]
            if unknown:
                return Command(
                    "error",
                    error=f"Unknown format {', '.join(unknown)}; choose from {', '.join(EXPORT_FORMATS)}",
                )
            return Command(name, {"formats": formats})
        if name == "open":
            if len(rest) > 1 or (rest and rest[0].lower() not in FOLDERS):
                return Command("error", error=f"Usage: {usage}")
            return Command(name, {"folder": rest[0].lower() if rest else "reports"})
        if name in ("set-keys", "unset-keys", "provider", "fallback"):
            session = SESSION_FLAG in rest
            rest = [part for part in rest if part != SESSION_FLAG]
            if any(part.startswith("-") for part in rest):
                return Command("error", error=f"Usage: {usage}")
            if name in ("set-keys", "unset-keys"):
                try:  # no key named: the terminal UI shows a list to pick from
                    targets = tuple(expand_targets(rest)) if rest else ()
                except ValueError as e:
                    return Command("error", error=f"{str(e).capitalize()}. Usage: {usage}")
                return Command(name, {"targets": targets, "session": session})
            choices = (*SUPPORTED_PROVIDERS, "off") if name == "fallback" else SUPPORTED_PROVIDERS
            if len(rest) not in (1, 2) or rest[0].lower() not in choices:
                return Command("error", error=f"Usage: {usage}")
            provider = rest[0].lower()
            if provider == "off" and len(rest) == 2:
                return Command("error", error=f"Usage: {usage}")
            return Command(
                name,
                {
                    "provider": "" if provider == "off" else provider,
                    "model": rest[1] if len(rest) == 2 else "",
                    "session": session,
                },
            )
        if name == "session":
            if rest not in ([], ["reset"]):
                return Command("error", error=f"Usage: {usage}")
            return Command(name, {"reset": rest == ["reset"]})
        if name == "theme":
            theme = rest[0].lower() if rest else None
            if theme is not None and theme not in THEMES:
                return Command(
                    "error", error=f"Unknown theme {rest[0]}; choose from {', '.join(THEMES)}"
                )
            return Command(name, {"theme": theme})
    except ValueError as e:
        return Command("error", error=str(e))
    if rest:
        return Command("error", error=f"Usage: {usage}")
    return Command(name)


@dataclass(frozen=True)
class KeyRow:
    target: str
    variable: str
    shown: str  # masked key or "not set"
    role: str  # "provider", "fallback", "GitHub API" or ""


def key_rows(config: Config, session: Iterable[str] = ()) -> list[KeyRow]:
    """The `/keys` view: each key masked, and what it's used for in this config.
    Keys in `session` (targets) were given for this session only, and say so."""
    session = set(session)
    rows = []
    for target, field_name in KEY_TARGETS.items():
        value = getattr(config, field_name)
        if target == "github":
            role = "GitHub API"
        elif target == config.model_provider:
            role = "provider"
        elif target == config.fallback_provider:
            role = "fallback"
        else:
            role = ""
        shown = mask(value) if value else "not set"
        if target in session:
            shown += " (this session)"
        rows.append(KeyRow(target, "/".join(variables(target)), shown, role))
    return rows


def session_lines(changes: dict[str, str]) -> list[str]:
    """The `/session` view: each setting this session changed without saving it,
    as `NAME=value` (keys arrive masked). Empty when nothing was."""
    return [f"{name}={value or '(none)'}" for name, value in sorted(changes.items())]


def suggest(text: str, recent: list[str]) -> str | None:
    """Tab completion for the prompt: a command name, or a recent repository after it."""
    if not text.startswith("/"):
        return next((r for r in recent if r.lower().startswith(text.lower()) and r != text), None)
    head, sep, tail = text[1:].partition(" ")
    if not sep:
        names = [*COMMANDS, *[a for a in ALIASES if len(a) > 2]]
        match = next((n for n in names if n.startswith(head.lower()) and n != head), None)
        return f"/{match} " if match else None
    if head == "compare" and tail.count(" ") == 1:  # the second repository
        first, _, second = tail.partition(" ")
        match = next(
            (r for r in recent if r.lower().startswith(second.lower()) and r != second), None
        )
        return f"/compare {first} {match}" if match else None
    if head in ("audit", "quick", "diff", "history", "compare") and " " not in tail:
        match = next((r for r in recent if r.lower().startswith(tail.lower()) and r != tail), None)
        return f"/{head} {match}" if match else None
    if ALIASES.get(head, head) in ("set-keys", "unset-keys"):
        done, _, last = tail.rpartition(" ")
        if last.startswith("-"):
            return None
        match = next(
            (
                n
                for n in (*KEY_TARGETS, ALL_TARGETS)
                if n.startswith(last.lower()) and n != last and n not in done.lower().split()
            ),
            None,
        )
        return f"/{head} {done + ' ' if done else ''}{match}" if match else None
    if head in ("provider", "fallback") and " " not in tail:
        options: Iterable[str] = {
            "provider": SUPPORTED_PROVIDERS,
            "fallback": (*SUPPORTED_PROVIDERS, "off"),
        }[head]
        match = next((n for n in options if n.startswith(tail.lower()) and n != tail), None)
        return f"/{head} {match}" if match else None
    if head == "open" and " " not in tail:
        match = next((n for n in FOLDERS if n.startswith(tail.lower()) and n != tail), None)
        return f"/open {match}" if match else None
    if head == "theme" and " " not in tail:
        match = next((n for n in THEMES if n.startswith(tail) and n != tail), None)
        return f"/theme {match}" if match else None
    return None


# --------------------------------------------------------------- report ---

SEVERITIES = ("critical", "high", "medium", "low")
SEVERITY_STYLE = {"critical": "error", "high": "error", "medium": "warning", "low": "secondary"}
SEVERITY_MARK = {"critical": "◆◆", "high": "◆", "medium": "▲", "low": "·"}


def label(name: str) -> str:
    return one_line(name, 60).replace("_", " ").title()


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
                depth=one_line(cs.get("investigation_depth") or "shallow", 20),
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


def issue_rows(
    report: dict[str, Any], severity: str | None = None, query: str = ""
) -> list[IssueRow]:
    """The report's issues, worst first as the report orders them; `severity` and
    `query` (text in the title, file, category, source or rule) filter them."""
    rows = []
    for i, issue in enumerate(report.get("issues") or []):
        sev = str(issue.get("severity", "low"))
        if (severity and sev != severity) or not matches(issue, query):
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
    rest = [
        loc
        for loc in (issue.get("locations") or [])[1:]
        if isinstance(loc, dict) and loc.get("file")
    ]
    others = [location(loc) for loc in rest[:5]]
    if len(rest) > 5:
        others.append(f"and {len(rest) - 5} more")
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
