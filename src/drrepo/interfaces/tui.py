"""`drrepo` with no arguments: the terminal UI.

A prompt at the bottom takes a repository URL (an audit) or a slash command
(`/quick`, `/diff`, `/history`, `/export`, `/theme`, `/help`). Runs go through
the same `AnalysisService` as the CLI, on a background thread that
posts progress back to the UI. View logic lives in `tui_data.py` (pure, tested).

Animated widgets (`FxWidget`) draw from `render()` and repaint without a layout
pass; their frames come from pure functions in `tui_fx.py`. The service (about
3 s of imports) is built in the background after the start screen settles or at
the first keystroke, and the start screen reads the report store directly, so
neither waits for it.

Report text is untrusted: everything shown from a report is a `rich.text.Text`
built from `one_line`-sanitized strings, never a markup string, and every widget
that would parse markup (`DataTable` cells, `OptionList`, `notify`) gets `Text`
or `markup=False`.
"""

from __future__ import annotations

import asyncio
import dataclasses
import math
import sys
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast

from rich import box
from rich.color import Color as RichColor
from rich.segment import Segment
from rich.style import Style
from rich.table import Table
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.color import Color
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.geometry import Region
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.suggester import Suggester
from textual.theme import Theme
from textual.widget import Widget
from textual.widgets import (
    ContentSwitcher,
    DataTable,
    Footer,
    Input,
    OptionList,
    RichLog,
    SelectionList,
    Static,
)
from textual.widgets.option_list import Option
from textual.widgets.selection_list import Selection

from drrepo import paths
from drrepo.config import Config, local_env_file, user_env_file
from drrepo.errors import ConfigurationError, RunCancelled
from drrepo.interfaces import keys
from drrepo.interfaces import tui_data as td
from drrepo.interfaces import tui_fx as fx
from drrepo.interfaces import tui_px as px
from drrepo.interfaces import ui_data as ui
from drrepo.log import logger, register_secrets
from drrepo.report.synthesis import llm_notice
from drrepo.untrusted import one_line, sanitize
from drrepo.usage import token_meter
from drrepo.version import __version__

if TYPE_CHECKING:
    from rich.console import RenderableType

    from drrepo.report.store import ReportStore
    from drrepo.service import AnalysisService

ServiceFactory = Callable[[Config], "AnalysisService"]
StoreFactory = Callable[[Config], "ReportStore"]
SESSION_REPORTS = 8  # reports kept in memory to reopen without a read
CLEANUP_SECONDS = 20.0  # how long quitting mid-run waits for the run to clean up
SUPPRESS_DAYS = 90  # how long a suppression added from the issue table lasts
MAX_TABLE_ROWS = 400  # rows a text view lists before it says how many it left out
PROMPT_PLACEHOLDER = "Paste a GitHub URL or owner/repo, or type / for commands"
# The start screen's tips: (key, what it does).
TIPS = (
    ("owner/repo", "audit"),
    ("/quick", "no LLM"),
    ("/diff", "compare commits"),
    ("/compare", "two repos"),
    ("/help", "all commands"),
)
_PALETTE_KEYS = (
    "primary",
    "secondary",
    "accent",
    "background",
    "surface",
    "panel",
    "foreground",
    "foreground-muted",
    "success",
    "warning",
    "error",
)


def _default_service(config: Config) -> AnalysisService:
    from drrepo.service import AnalysisService

    return AnalysisService(config)


def _default_store(config: Config) -> ReportStore:
    from drrepo.report.store import open_store

    return open_store(config)


def _describe(error: BaseException) -> str:
    from drrepo.errors import CloneFailedError, ConfigurationError
    from drrepo.report.suppressions import SuppressionError

    if isinstance(error, RunCancelled):
        return "Cancelled."
    if isinstance(error, CloneFailedError | ConfigurationError | SuppressionError | ValueError):
        return one_line(str(error), 400)
    logger.error("Terminal UI job failed", exc_info=error)
    return one_line(f"{type(error).__name__}: {error}", 400)


def json_args(value: Any) -> str:
    """A tool call's arguments as compact `key=value` text (sanitized by the caller)."""
    if not isinstance(value, dict):
        return str(value or "")
    return " ".join(f"{k}={v}" for k, v in value.items())


def cell(value: Any, width: int = 300) -> Text:
    """One table cell from a report value: sanitized, never parsed as markup."""
    if isinstance(value, Text):
        return value
    if value is None:
        return Text("—")
    if isinstance(value, float):
        return Text(f"{value:.1f}")
    return Text(one_line(str(value), width))


# --------------------------------------------------------------- widgets ---


def _drrepo(widget: Widget) -> DrRepoApp:
    return cast("DrRepoApp", widget.app)


_STYLES: dict[tuple[Any, Style], Style] = {}


def _style(key: Any, base: Style) -> Style:
    """A canvas run's style over the widget's own. `key` is a (top, bottom)
    pixel pair for a half-block cell, a style string, a `Style`, or "" for
    none. Cached: a frame has a few hundred distinct keys at most."""
    style = _STYLES.get((key, base))
    if style is None:
        if len(_STYLES) > 16384:
            _STYLES.clear()
        if isinstance(key, tuple):
            top, bottom = key
            own = Style(
                color=RichColor.from_rgb(*px.rgb(top)), bgcolor=RichColor.from_rgb(*px.rgb(bottom))
            )
        elif isinstance(key, Style):
            own = key
        else:
            own = Style.parse(key) if key else Style()
        style = base + own
        _STYLES[(key, base)] = style
    return style


def _strip(row: list[fx.Cell], width: int, base: Style, seen: dict[Any, Style]) -> Strip:
    """One canvas row as a strip: neighbouring cells with one key (int pairs
    and strings compare fast) merge into one segment. `seen` caches styles for
    this base, so a frame hashes the base once per key, not once per run."""
    segments = []
    for chunk, key in fx.runs(row):
        style = seen.get(key)
        if style is None:
            style = seen[key] = _style(key, base)
        segments.append(Segment(chunk, style))
    return Strip(segments, width)


def _strips(canvas: fx.Canvas, base: Style) -> list[Strip]:
    """A canvas as one strip per row."""
    seen: dict[Any, Style] = {}
    return [_strip(row, canvas.width, base, seen) for row in canvas.cells]


def _changed(old: list[fx.Cell], new: list[fx.Cell]) -> tuple[int, int]:
    """The first and last column where two rows of one width differ."""
    first = next(x for x, (a, b) in enumerate(zip(old, new, strict=True)) if a != b)
    last = len(new) - 1
    while old[last] == new[last]:
        last -= 1
    return first, last


def _blit(canvas: fx.Canvas, frame: px.Frame, x: int = 0, y: int = 0) -> None:
    """Draw a pixel frame into a canvas at cell (x, y), two pixels per cell."""
    left = max(0, -x)
    for row, cells in enumerate(frame.cells()):
        if 0 <= y + row < canvas.height:
            line = canvas.cells[y + row]
            fit = cells[left : max(left, canvas.width - x)]
            line[x + left : x + left + len(fit)] = [("▀", pair) for pair in fit]


class FxWidget(Widget):
    """A widget drawn frame by frame: `draw()` paints a canvas, which becomes
    the strips Textual's line API asks for (no `Text` built cell by cell).

    It ticks only while it is on screen and `animating()`. A tick repaints only
    the cells that changed since the last frame (`_advance`), without a layout
    pass (`Static.update` lays the screen out again on every call): terminals
    choke on full-screen truecolor frames, so bytes written are the budget, not
    Python time. Frames follow the clock, so a slow terminal drops frames
    instead of playing in slow motion. With `TEXTUAL_ANIMATIONS=none` it draws
    its final frame and never ticks.
    """

    FPS: ClassVar[float] = 20
    frame = 0
    _lines: list[Strip] | None = None
    _rows: list[list[fx.Cell]] | None = None
    _last_tick: float | None = None
    _owed = 0.0  # frames the clock says are due, not yet drawn
    _painted = -1  # the frame // stride last painted

    def draw(self) -> fx.Canvas:
        return fx.Canvas(self.size.width, self.size.height)

    def _fits(self) -> bool:
        rows = self._rows
        return (
            self._lines is not None
            and rows is not None
            and len(rows) == self.size.height
            and (not rows or len(rows[0]) == self.size.width)
        )

    def lines(self) -> list[Strip]:
        """This frame's rows, drawn once per frame however often they are asked for."""
        if self._lines is None or not self._fits():
            canvas = self.draw()
            self._rows, self._lines = canvas.cells, _strips(canvas, self.rich_style)
        return self._lines

    def render_line(self, y: int) -> Strip:
        lines = self.lines()
        return lines[y] if 0 <= y < len(lines) else Strip.blank(self.size.width, self.rich_style)

    def refresh(
        self, *regions: Region, repaint: bool = True, layout: bool = False, recompose: bool = False
    ) -> Self:
        self._lines = None
        return super().refresh(*regions, repaint=repaint, layout=layout, recompose=recompose)

    def _advance(self) -> None:
        """Draw the current frame and repaint only the spans of rows that changed."""
        if not self._fits():
            self.refresh()
            return
        old_rows = cast("list[list[fx.Cell]]", self._rows)
        lines = list(cast("list[Strip]", self._lines))
        canvas = self.draw()
        base = self.rich_style
        seen: dict[Any, Style] = {}
        dirty: list[Region] = []
        for y, (old, new) in enumerate(zip(old_rows, canvas.cells, strict=True)):
            if old != new:
                first, last = _changed(old, new)
                lines[y] = _strip(new, canvas.width, base, seen)
                dirty.append(Region(first, y, last - first + 1, 1))
        self._rows, self._lines = canvas.cells, lines
        if dirty:
            super().refresh(*dirty)

    def plain(self) -> str:
        """The frame as plain text (for tests)."""
        return "\n".join(line.text for line in self.lines())

    def on_mount(self) -> None:
        self.frame = 0 if self.animated else self.still_frame()
        if self.animated:
            self.set_interval(1 / self.FPS, self._tick)

    @property
    def animated(self) -> bool:
        return self.app.animation_level != "none"

    @property
    def seconds(self) -> float:
        return self.frame / self.FPS

    def still_frame(self) -> int:
        """The frame drawn when animations are off: everything revealed, at rest."""
        return round(100 * self.FPS)

    def animating(self) -> bool:
        return True

    def stride(self) -> int:
        """Repaint every n-th tick: slow scenes need fewer frames than fast ones."""
        return 1

    def _tick(self) -> None:
        now = time.monotonic()
        since = 1 / self.FPS if self._last_tick is None else now - self._last_tick
        self._last_tick = now
        if not (self.animating() and self.is_on_screen):
            self._owed = 0.0
            return
        # Catch up with the clock, but never jump more than half a second.
        self._owed = min(self._owed + since * self.FPS, self.FPS / 2)
        if self._owed < 1:
            return
        steps = int(self._owed)
        self._owed -= steps
        self.frame += steps
        painted = self.frame // self.stride()
        if painted != self._painted:
            self._painted = painted
            self._advance()


class Splash(FxWidget):
    """The start screen, drawn in pixels (`tui_px.splash`): a CRT powering on,
    a blade of light leaving the logo behind it in sparks, a white hero frame,
    a beating heart with a floor shockwave, a glint across the letters,
    sparkles, fireflies and a dithered reflection. The tagline types in below."""

    FPS = 24

    def stride(self) -> int:
        # Once settled only fireflies, a heartbeat and a glint move: 12 fps is plenty.
        return 2 if self.seconds > px.SPLASH_IDLE + 0.5 else 1

    def draw(self) -> fx.Canvas:
        app = _drrepo(self)
        width, height = self.size.width, self.size.height
        canvas = fx.Canvas(width, height)
        if width < 8 or height < 3:
            return canvas
        frame = px.Frame(width, (height - 1) * 2, app.look().bg, light=app.look().light)
        px.splash(frame, self.seconds, app.look())
        _blit(canvas, frame)
        typed = td.typewriter(td.TAGLINE, self.frame - round(1.0 * self.FPS), 2)
        canvas.write(
            (width - len(td.TAGLINE)) // 2, height - 1, typed, app.palette["foreground-muted"]
        )
        return canvas


class Heartbeat(FxWidget):
    """The run monitor: a lit pixel heart beating in time with an EKG sweep drawn
    in braille over a faint grid, and a readout. `flat` (the run failed) greys
    the heart and flattens the trace."""

    FPS = 24
    SPEED, PERIOD = 3, 64  # sub-columns a frame, sub-columns a beat: about 68 BPM
    HEART_W, READOUT_W = 17, 18
    flat: reactive[bool] = reactive(False)

    def draw(self) -> fx.Canvas:
        app = _drrepo(self)
        p = app.palette
        width, height = self.size.width, self.size.height
        canvas = fx.Canvas(width, height)
        if width < 12 or height < 2:
            return canvas
        trace_x = self.HEART_W + 2
        readout = width >= trace_x + 24 + self.READOUT_W
        trace_w = max(4, width - trace_x - (self.READOUT_W + 1 if readout else 0))
        s = fx.sweep(
            trace_w, height, self.frame, speed=self.SPEED, period=self.PERIOD, flat=self.flat
        )
        beat = not self.flat and fx.is_beat(s.phase)

        heart = px.Frame(self.HEART_W, height * 2, app.look().bg, light=app.look().light)
        # The heart's beat lands on the trace's spike (phase 0.23 of a sweep beat).
        cycles = self.frame * self.SPEED / self.PERIOD - 0.23
        px.heartbeat(heart, 0, 0, height * 2 - 1, cycles * px.BEAT, alive=not self.flat)
        _blit(canvas, heart)

        fade = app.blend(("error", "panel") if self.flat else ("primary", "secondary", "panel"), 8)
        head = f"bold {p['foreground']}"
        for y, row in enumerate(s.rows):
            for c, ch in enumerate(row):
                if ch != " ":
                    style = head if c == s.head else fade[min(7, int(s.ages[c] * 8))]
                    canvas.put(trace_x + c, y, ch, style)
                elif c % 6 == 0 and y % 2:
                    canvas.put(trace_x + c, y, "·", p["panel"])

        if readout:
            x = trace_x + trace_w + 2
            beat_no = self.frame * self.SPEED // self.PERIOD
            bpm = round(60 * self.FPS * self.SPEED / self.PERIOD) + beat_no * 7 % 5 - 2
            if self.flat:
                canvas.write(x, 0, "♥ --- BPM", f"bold {p['foreground-muted']}")
                blink = (self.frame // 6) % 2 == 0
                canvas.write(x, 1, "FLATLINE", f"bold {p['error']}" if blink else p["panel"])
            else:
                canvas.write(x, 0, f"♥ {bpm} BPM", f"bold {p['error'] if beat else p['primary']}")
                canvas.write(x, 1, "sinus rhythm", p["foreground-muted"])
            canvas.write(x, 3, f"elapsed {app.run_elapsed():6.1f}s", p["foreground"])
            canvas.write(x, 4, f"steps   {app.run_steps:>6}", p["foreground"])
        return canvas


class RunStatus(FxWidget):
    """The current step, typed out behind a spinner, over a beam of light that
    grows with every step (never claiming to be done before the run is), its
    white-hot head shedding sparks."""

    FPS = 24
    message: reactive[str] = reactive("")
    # The live token meter (`usage.token_meter`), right-aligned on the first row.
    meter: reactive[str] = reactive("")
    _typed_from = 0
    _ended_at = 0

    def watch_message(self) -> None:
        self._typed_from = self.frame

    def draw(self) -> fx.Canvas:
        app = _drrepo(self)
        p = app.palette
        width, height = self.size.width, self.size.height
        canvas = fx.Canvas(width, height)
        if width < 4:
            return canvas
        if app.running:
            icon, icon_style = td.spinner(self.frame), f"bold {p['accent']}"
            self._ended_at = self.frame
        elif app.run_failed:
            icon, icon_style = "✗", f"bold {p['error']}"
        else:
            icon, icon_style = "✓", f"bold {p['success']}"
        x = canvas.write(0, 0, icon + " ", icon_style)
        meter = self.meter if len(self.meter) + 12 < width - x else ""
        message = self.message
        if self.animated:
            shown = message[: max(0, self.frame - self._typed_from) * 3]
            message = shown + ("▌" if len(shown) < len(message) else "")
        room = width - x - (len(meter) + 2 if meter else 0)
        canvas.write(x, 0, td.clip(message, room), p["foreground"])
        if meter:
            canvas.write(width - len(meter), 0, meter, p["foreground-muted"])

        if height > 1:
            state = "running" if app.running else "failed" if app.run_failed else "done"
            since = self.seconds if state == "running" else (self.frame - self._ended_at) / self.FPS
            frame = px.Frame(width, (height - 1) * 2, app.look().bg, light=app.look().light)
            px.beam(frame, since, fx.progress(app.run_steps), state, app.look())
            _blit(canvas, frame, 0, 1)
        return canvas


class Caret(FxWidget):
    """The prompt's caret: a slow glow while idle, a spinner while a run goes."""

    FPS = 10

    def draw(self) -> fx.Canvas:
        app = _drrepo(self)
        canvas = fx.Canvas(self.size.width, self.size.height)
        y = self.size.height // 2
        if app.running:
            canvas.write(0, y, td.spinner(self.frame), f"bold {app.palette['accent']}")
        else:
            glow = app.blend(("secondary", "primary", "foreground"), 9)
            canvas.write(0, y, "❯", f"bold {glow[round(4 + 4 * math.sin(self.frame / 3))]}")
        return canvas


class ScorePanel(FxWidget):
    """The score as lit pixel digits counting up, the grade stamped in with a
    flare and sparks, then confetti for a healthy repository (80+), a glint for
    a stable one, fire burning down to smoke for a critical one (under 60)
    (`tui_px.score_art`). Below: the condition, issue counts and lit bars."""

    FPS = 24
    ART_ROWS = 12
    report: dict[str, Any] | None = None

    def show(self, report: dict[str, Any]) -> None:
        self.report = report
        self.frame = 0 if self.animated else self.still_frame()
        self.refresh()

    def redraw(self) -> None:
        self.refresh()

    def animating(self) -> bool:
        if self.report is None:
            return False
        return not px.score_still(self.seconds, td.headline(self.report).score)

    def draw(self) -> fx.Canvas:
        app = _drrepo(self)
        p = app.palette
        width, height = self.size.width, self.size.height
        canvas = fx.Canvas(width, height)
        if self.report is None or width < 24:
            return canvas
        t = self.seconds
        head = td.headline(self.report)
        k = td.ease_out(round(t * 100), round(px.COUNT * 100))
        shown = head.score * k
        settled = t >= px.COUNT
        colour = p[td.score_style(shown)]

        canvas.write(1, 0, td.clip(head.name, width - 2), f"bold {p['foreground']}")
        if head.commit:
            canvas.write(1, 1, f"commit {head.commit}", p["foreground-muted"])
        look = app.look(on="surface")
        art = px.Frame(width, self.ART_ROWS * 2, look.bg, light=look.light)
        shake = px.score_art(art, t, head.score, head.grade, look)
        _blit(canvas, art, 0, 2)
        y = 2 + self.ART_ROWS

        x = canvas.write(2 + shake, y, f"{shown:5.1f}/100", f"bold {colour}")
        if head.trend and settled:
            canvas.write(x + 3, y, head.trend, p["foreground-muted"])
        y += 1
        if settled:
            state, mark, tone = (
                ("HEALTHY", "✚", "success")
                if head.score >= 80
                else ("STABLE", "◆", "warning")
                if head.score >= 60
                else ("CRITICAL", "▲", "error")
            )
            alarm = head.score < 60 and t < px.COUNT + px.SLAM + px.MOOD and int(t * 6) % 2 == 0
            style = f"bold reverse {p[tone]}" if alarm or t < px.COUNT + 0.1 else f"bold {p[tone]}"
            canvas.write(2, y, f" {mark} {state} ", style)
        y += 2

        x = 2
        for sev in td.SEVERITIES:
            n = round(head.counts[sev] * k)
            style = p[td.SEVERITY_STYLE[sev]] if n else p["foreground-muted"]
            x = canvas.write(x, y, f"{td.SEVERITY_MARK[sev]} {n} {sev}", style) + 2
        y += 2

        bar_w = max(6, width - 38)
        for row in td.category_rows(self.report):
            if y >= height:
                break
            x = canvas.write(1, y, f"{td.clip(row.label, 15):<16}", p["foreground"])
            if row.score is None:
                canvas.write(x, y, "not assessed", p["foreground-muted"])
                y += 1
                continue
            value = row.score * k
            ramp = [px.int_hex(c) for c in px.score_palette(value)]
            cells = value / 100 * bar_w
            glint = (t * 30) % (bar_w + 30) - 10 if t < px.COUNT + 1.5 else -99
            for c in range(bar_w):
                if c < int(cells) or (c < cells and cells - c >= 0.5):
                    top, bottom = (
                        (ramp[-1], ramp[-2]) if abs(c - glint) < 1.5 else (ramp[5], ramp[3])
                    )
                else:
                    top, bottom = p["panel"], p["surface"]
                canvas.put(x + c, y, "▀", f"{top} on {bottom}")
            x = canvas.write(x + bar_w, y, f" {value:5.1f}", f"bold {p[td.score_style(value)]}")
            if row.depth != "shallow":
                canvas.write(x + 1, y, row.depth, p["accent"])
            y += 1
        return canvas


class IssueTable(DataTable[Text]):
    """The open report's issues; keys filter by severity and open links."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("0", "filter('')", "All", show=False),
        Binding("1", "filter('critical')", "Critical", show=False),
        Binding("2", "filter('high')", "High", show=False),
        Binding("3", "filter('medium')", "Medium", show=False),
        Binding("4", "filter('low')", "Low", show=False),
        Binding("o", "open_link", "Open on GitHub"),
        Binding("e", "app.export_html", "Export HTML"),
        Binding("f", "prompt('/find ')", "Find"),
        Binding("s", "prompt('/suppress ')", "Suppress"),
    ]

    def action_filter(self, severity: str) -> None:
        app = _drrepo(self)
        app.severity = severity or None
        app.fill_issues()

    def action_prompt(self, text: str) -> None:
        _drrepo(self).prefill(text)

    def action_open_link(self) -> None:
        app = _drrepo(self)
        app.open_issue_link()


class KeyPicker(ModalScreen[list[str] | None]):
    """`/set-keys` or `/unset-keys` with no key named: pick keys from a list.
    Space toggles one, `a` toggles all, enter goes on with the picked ones, esc
    cancels. Dismisses with the picked targets (in list order), or None."""

    DEFAULT_CSS = """
    KeyPicker { align: center middle; background: $background 60%; }
    KeyPicker > Vertical {
        width: 76; height: auto; padding: 1 2; border: round $primary; background: $surface;
    }
    KeyPicker #picker-title { text-style: bold; color: $primary; margin-bottom: 1; }
    KeyPicker SelectionList { height: auto; max-height: 9; border: none; background: $surface; }
    KeyPicker #picker-help { color: $foreground-muted; margin-top: 1; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "done", "go on", priority=True),
        Binding("a", "toggle_all", "all"),
        Binding("escape", "cancel", "cancel"),
    ]

    def __init__(self, title: str, rows: list[td.KeyRow]) -> None:
        super().__init__()
        self._title = title
        self._rows = rows

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(Text(self._title), id="picker-title")
            yield SelectionList[str](
                *(
                    Selection(
                        Text(one_line(f"{r.target:<11} {r.variable:<22} {r.shown}", 70)),
                        r.target,
                    )
                    for r in self._rows
                ),
                id="picker",
            )
            yield Static(
                Text("space picks a key · a picks all · enter goes on · esc cancels"),
                id="picker-help",
            )

    def on_mount(self) -> None:
        self.query_one("#picker", SelectionList).focus()

    def action_done(self) -> None:
        picked = set(self.query_one("#picker", SelectionList).selected)
        if not picked:
            self.notify("Pick at least one key (space), or esc to cancel.", severity="warning")
            return
        self.dismiss([r.target for r in self._rows if r.target in picked])

    def action_toggle_all(self) -> None:
        picker = self.query_one("#picker", SelectionList)
        if len(picker.selected) == len(self._rows):
            picker.deselect_all()
        else:
            picker.select_all()

    def action_cancel(self) -> None:
        self.dismiss(None)


class PromptSuggester(Suggester):
    def __init__(self, recent: Callable[[], list[str]]) -> None:
        super().__init__(use_cache=False, case_sensitive=True)
        self._recent = recent

    async def get_suggestion(self, value: str) -> str | None:
        return td.suggest(value, self._recent())


# ------------------------------------------------------------------- app ---


class DrRepoApp(App[None]):
    TITLE = "DrRepo"
    CSS = """
    Screen { background: $background; layout: vertical; }
    #topbar { height: 1; padding: 0 1; background: $panel; color: $foreground; }
    #body { height: 1fr; }
    #home { align: center middle; }
    #splash { width: 100%; height: 15; margin-top: 1; }
    #tips { width: 100%; text-align: center; color: $foreground-muted; margin: 1 0; }
    #recent { width: 64; max-height: 9; margin: 0 0 0 0; border: round $panel; background: $surface; }
    #recent:focus { border: round $primary; }
    #home-inner { width: 100%; height: auto; align: center top; }
    #run { padding: 1 2; }
    #run-title { text-style: bold; color: $primary; margin-bottom: 1; }
    #heartbeat { height: 7; margin-bottom: 1; }
    #run-status { height: 3; margin-bottom: 1; }
    #run-log { border: round $panel; background: $surface; height: 1fr; }
    #report { layout: horizontal; }
    #score { width: 58; height: 100%; padding: 1 1; border: round $panel; background: $surface; }
    #right { width: 1fr; }
    #issues { height: 2fr; border: round $panel; background: $surface; }
    #issues:focus { border: round $primary; }
    #detail { height: 1fr; border: round $panel; background: $surface; padding: 0 1; }
    #text { border: round $panel; background: $surface; padding: 0 1; }
    #recent, #issues, #detail, #text, #run-log {
        border-title-color: $secondary;
        border-title-style: bold;
    }
    #prompt-row { height: 3; padding: 0 1; }
    #caret { width: 2; height: 3; content-align: left middle; color: $primary; text-style: bold; }
    #prompt { width: 1fr; border: round $panel; background: $surface; }
    #prompt:focus { border: round $primary; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("escape", "escape", "Cancel / prompt"),
        Binding("ctrl+t", "cycle_theme", "Theme"),
        Binding("f1", "help", "Help"),
        Binding("ctrl+l", "home", "Home"),
    ]

    def __init__(
        self,
        config: Config,
        *,
        service_factory: ServiceFactory | None = None,
        store_factory: StoreFactory | None = None,
        theme: str | None = None,
        env_file: str = ".env",
        sources: dict[str, str] | None = None,
    ) -> None:
        super().__init__()
        self.config = config
        # Keys and provider changes go to the .env.local beside it ("" = nowhere).
        self.env_file = env_file
        # Which layer set each setting at start (`Config.from_env_with_sources`): a
        # real environment variable wins over a value saved to .env.local.
        self._sources = dict(sources or {})
        # The configuration as saved, without this session's --session changes,
        # and those changes (variable -> value, keys masked) for /session.
        self._saved_config = config
        self._session_changes: dict[str, str] = {}
        self._pending_key: str | None = None  # /set-keys: the next submission is that key
        self._key_queue: list[str] = []  # /set-keys with several: the ones after it
        self._key_total = 1  # how many that /set-keys asked for
        self._pending_session = False  # ... and is for this session only
        self._service_factory = service_factory or _default_service
        self._store_factory = store_factory or _default_store
        self._service: AnalysisService | None = None
        self._store: ReportStore | None = None
        self._service_lock = threading.Lock()
        self._store_lock = threading.Lock()
        self._warming = False
        self._palette: dict[str, str] | None = None
        self._colours: dict[tuple[Any, ...], list[str]] = {}
        self._look: px.Look | None = None
        self._cancel = threading.Event()
        self.running = False
        self.run_failed = False
        self.run_steps = 0
        self._run_started = self._run_ended = 0.0
        self._quit_armed = False
        self._run_thread: threading.Thread | None = None
        self.report: dict[str, Any] | None = None
        # Reports opened in this session, newest first: reopened without a read.
        self._session: dict[str, dict[str, Any]] = {}
        self.recent: list[str] = []
        self._issue_rows: list[td.IssueRow] = []
        self.severity: str | None = None  # the issue table's filters
        self.query_text = ""
        for spec in td.THEMES.values():
            self.register_theme(
                Theme(
                    name=spec.name,
                    primary=spec.primary,
                    secondary=spec.secondary,
                    accent=spec.accent,
                    background=spec.background,
                    surface=spec.surface,
                    panel=spec.panel,
                    foreground=spec.foreground,
                    success=spec.success,
                    warning=spec.warning,
                    error=spec.error,
                    dark=spec.dark,
                )
            )
        wanted = theme or config.tui_theme or td.DEFAULT_THEME
        self._unknown_theme = wanted if wanted not in self.available_themes else ""
        self.theme = wanted if not self._unknown_theme else td.DEFAULT_THEME

    # ---------------------------------------------------------- layout ---

    def compose(self) -> ComposeResult:
        yield Static(id="topbar")
        with ContentSwitcher(initial="home", id="body"):
            with VerticalScroll(id="home"):
                yield Splash(id="splash")
                yield Static(self._tips(), id="tips")
                with Horizontal(id="home-inner"):
                    yield OptionList(id="recent", markup=False)
            with Vertical(id="run"):
                yield Static(id="run-title")
                yield Heartbeat(id="heartbeat")
                yield RunStatus(id="run-status")
                yield RichLog(id="run-log", wrap=True, markup=False)
            with Horizontal(id="report"):
                yield ScorePanel(id="score")
                with Vertical(id="right"):
                    yield IssueTable(id="issues", cursor_type="row", zebra_stripes=True)
                    yield Static(id="detail")
            yield RichLog(id="text", wrap=True, markup=False)
        with Horizontal(id="prompt-row"):
            yield Caret(id="caret")
            yield Input(
                placeholder=PROMPT_PLACEHOLDER,
                id="prompt",
                suggester=PromptSuggester(lambda: self.recent),
            )
        yield Footer()

    def on_mount(self) -> None:
        self.theme_changed_signal.subscribe(self, self._on_theme_changed)
        self.query_one("#recent", OptionList).border_title = "recent reports"
        self.query_one("#issues", IssueTable).border_title = "issues"
        self.query_one("#detail", Static).border_title = "detail"
        self._topbar()
        self.query_one("#prompt", Input).focus()
        if self._unknown_theme:
            self.toast(f"Unknown theme {self._unknown_theme}; using {self.theme}.", "warning")
        self._background(self._load_recent, self._show_recent, quiet=True)
        # After the start screen settles (or at the first keystroke, below).
        self.set_timer(2.2, self._warm)

    def _tips(self) -> Text:
        # One row of at most 108 cells, so it stays one centred line in a 120-column
        # terminal (the footer already shows ctrl+t for the theme). No trailing gap:
        # it would pull the row off centre.
        text = Text(justify="center")
        for i, (key, what) in enumerate(TIPS):
            text.append("   " if i else "")
            text.append(f" {key} ", "bold reverse")
            text.append(f" {what}")
        return text

    def _topbar(self) -> None:
        p = self.palette
        text = Text()
        text.append(" ✚ DrRepo ", f"bold {p['background']} on {p['primary']}")
        text.append(f" {__version__}  ", p["foreground-muted"])
        if missing := self.config.validate_for_llm():
            text.append(f"{missing[0]} not set: deterministic only", p["warning"])
        else:
            text.append(
                one_line(f"{self.config.model_provider} · {self.config.model_for()}", 80),
                p["foreground"],
            )
        if self._session_changes:
            text.append("  (session)", p["warning"])
        text.append(f"   theme {self.theme}", p["foreground-muted"])
        if self.running:
            text.append("   ● running", f"bold {p['accent']}")
        self.query_one("#topbar", Static).update(text, layout=False)

    # ---------------------------------------------------------- colours ---

    @property
    def palette(self) -> dict[str, str]:
        """The theme's colours as plain `#rrggbb` (alpha blended over the background)."""
        if self._palette is None:
            variables = self.get_css_variables()
            background = Color.parse(variables.get("background", "#000000"))
            palette = {}
            for key in _PALETTE_KEYS:
                try:
                    colour = Color.parse(variables.get(key, "#808080"))
                except Exception:
                    colour = Color.parse("#808080")
                palette[key] = (background + colour).hex6 if colour.a < 1 else colour.hex6
            self._palette = palette
        return self._palette

    def ramp(self, n: int) -> list[str]:
        """`n` colours along the theme's gradient (cached: widgets ask every frame)."""
        key = ("ramp", n)
        if key not in self._colours:
            spec = td.THEMES.get(self.theme)
            p = self.palette
            stops = spec.gradient if spec else (p["secondary"], p["primary"])
            self._colours[key] = td.gradient(stops, n)
        return self._colours[key]

    def blend(self, keys: tuple[str, ...], n: int) -> list[str]:
        """`n` colours from one palette colour to the next through `keys` (cached)."""
        key = ("blend", keys, n)
        if key not in self._colours:
            self._colours[key] = td.gradient(tuple(self.palette[k] for k in keys), n)
        return self._colours[key]

    def look(self, on: str = "background") -> px.Look:
        """The theme as the pixel scenes need it: the colour they are drawn on
        (`background`, or `surface` inside a panel), the ramp, how much light."""
        if self._look is None:
            spec = td.THEMES.get(self.theme)
            ramp = px.hexes(*spec.ramp) if spec else px.STONE
            dark = spec.dark if spec else True
            bg = int(self.palette["background"].lstrip("#"), 16)
            self._look = px.Look(bg=bg, ramp=ramp, light=1.0 if dark else 0.35)
        if on == "background":
            return self._look
        return dataclasses.replace(self._look, bg=int(self.palette[on].lstrip("#"), 16))

    def _on_theme_changed(self, _theme: Theme) -> None:
        self._palette = None
        self._look = None
        self._colours.clear()
        self._topbar()
        for widget in self.query(FxWidget):
            widget.refresh()
        if self.report is not None:
            self.fill_issues()

    # ---------------------------------------------------------- threads ---

    def service(self) -> AnalysisService:
        with self._service_lock:
            if self._service is None:
                self._service = self._service_factory(self.config)
            return self._service

    def store(self) -> ReportStore:
        """The report store, for reading: cheap, unlike the service."""
        with self._store_lock:
            if self._store is None:
                self._store = self._store_factory(self.config)
            return self._store

    def _warm(self) -> None:
        """Build the service in the background before the first audit needs it."""
        if self._service is None and not self._warming:
            self._warming = True
            self._background(self.service, lambda _service: None, quiet=True)

    @on(Input.Changed, "#prompt")
    def _typing(self, _event: Input.Changed) -> None:
        self._warm()

    def run_elapsed(self) -> float:
        end = time.monotonic() if self.running else self._run_ended
        return max(0.0, end - self._run_started)

    def _post(self, callback: Callable[..., Any], *args: Any) -> None:
        """Run `callback` on the UI thread and wait for it. Never raises into the
        worker: a closed app is ignored, a failing callback is logged."""
        if not self.is_running:
            return
        try:
            self.call_from_thread(callback, *args)
        except (Exception, asyncio.CancelledError):
            if self.is_running:
                logger.exception("Terminal UI update failed")

    def _background(
        self,
        work: Callable[[], Any],
        done: Callable[[Any], None],
        *,
        quiet: bool = False,
        run: bool = False,
    ) -> threading.Thread:
        """Run `work` on a daemon thread, then `done` on the UI thread. A failure
        fails the run when `run` is set; otherwise it is only reported (a failed
        `/history` during an audit must not flatline the audit)."""

        def target() -> None:
            try:
                result = work()
            except BaseException as e:
                if not quiet:
                    self._post(self._failed if run else self._error, _describe(e))
                return
            self._post(done, result)

        thread = threading.Thread(target=target, daemon=True, name="drrepo-tui")
        thread.start()
        return thread

    def _progress(self, message: str) -> None:
        if self._cancel.is_set():
            raise RunCancelled
        self._post(self._on_progress, one_line(message, 200))

    def _tokens(self, used: int, limit: int) -> None:
        """Budget listener (a run thread): the live token meter."""
        meter = token_meter(used, limit, self.config.llm_cost_per_million_tokens)
        self._post(self._set_meter, meter)

    def _set_meter(self, meter: str) -> None:
        self.query_one("#run-status", RunStatus).meter = meter

    # --------------------------------------------------------- commands ---

    @on(Input.Submitted, "#prompt")
    def _submitted(self, event: Input.Submitted) -> None:
        event.input.value = ""
        if self._pending_key is not None:
            self._save_key(event.value)  # never parsed as a command, never echoed
            return
        self.run_command(event.value)

    def run_command(self, value: str) -> None:
        command = td.parse_command(value)
        name, args = command.name, command.args
        if name == "noop":
            return
        if name == "error":
            self.toast(command.error, "error")
        elif name in ("audit", "quick", "diff", "compare"):
            self._start_run(command)
        elif name == "find":
            self._find(args["query"])
        elif name == "deps":
            self._show_deps(vulnerable=args["vulnerable"])
        elif name == "trace":
            self._show_trace(args["category"])
        elif name == "details":
            self._show_details()
        elif name == "suppress":
            self._suppress(args["reason"])
        elif name == "history":
            repo = args["repo"]
            self._background(lambda: self._runs(repo), lambda runs: self._show_history(repo, runs))
        elif name == "reports":
            self.action_home()
            self.query_one("#recent", OptionList).focus()
        elif name == "export":
            self._export(args["formats"])
        elif name == "open":
            self._open_folder(args["folder"])
        elif name == "keys":
            self._show_keys()
        elif name in ("set-keys", "unset-keys"):
            self._keys_command(name, list(args["targets"]), session=args["session"])
        elif name == "provider":
            self._set_provider(args["provider"], args["model"], session=args["session"])
        elif name == "fallback":
            self._set_fallback(args["provider"], args["model"], session=args["session"])
        elif name == "session":
            self._reset_session() if args["reset"] else self._show_session()
        elif name == "theme":
            self.theme = args["theme"] or td.next_theme(self.theme)
        elif name == "help":
            self.action_help()
        elif name == "clear":
            self.action_home()
        elif name == "quit":
            self.exit()

    def _start_run(self, command: td.Command) -> None:
        if self.running:
            self.toast("A run is in progress. Press esc to cancel it first.", "warning")
            return
        args = command.args
        repo = args["repo"] if "repo" in args else f"{args['a']} and {args['b']}"
        self.running, self.run_failed, self.run_steps = True, False, 0
        self._run_started = time.monotonic()
        self._cancel.clear()
        title = {
            "audit": "Auditing",
            "quick": "Quick audit of",
            "diff": "Comparing",
            "compare": "Comparing",
        }[command.name]
        self.query_one("#run-title", Static).update(Text(f"{title} {repo}"))
        self.query_one("#heartbeat", Heartbeat).flat = False
        self.query_one("#run-log", RichLog).clear()
        status = self.query_one("#run-status", RunStatus)
        status.message, status.meter = "Starting", ""
        self._show("run")
        self._topbar()

        def work() -> Any:
            if command.name == "compare":
                return self._compare_reports(args["a"], args["b"], fresh=args["fresh"])
            service = self.service()
            if command.name == "diff":
                return service.compare(
                    repo,
                    args["base"],
                    args["head"],
                    progress=self._progress,
                    cancel=self._cancel,
                )
            return service.analyze(
                repo,
                progress=self._progress,
                on_tokens=self._tokens,
                cancel=self._cancel,
                ref=args.get("ref"),
                llm=command.name == "audit",
                deep=False if args.get("shallow") else None,
            )

        def done(result: dict[str, Any]) -> None:
            self._finish_run()
            if command.name == "diff":
                self._show_diff(result)
            elif command.name == "compare":
                self._show_compare(result["a"], result["b"])
            else:
                self.open_report(result)
                if notice := llm_notice(result):  # a fresh run: say why it went deterministic
                    text, warning = notice
                    self.toast(one_line(text, 300), "warning" if warning else "information")
                self._background(self._load_recent, self._show_recent, quiet=True)

        self._run_thread = self._background(work, done, run=True)

    def wait_for_run(self, timeout: float) -> bool:
        """After quitting mid-run: give the cancelled run `timeout` seconds to stop
        at its next step, so the pipeline's cleanup still deletes the clone.
        True if it stopped."""
        thread = self._run_thread
        if thread is None or not thread.is_alive():
            return True
        self._cancel.set()
        thread.join(timeout)
        return not thread.is_alive()

    def _finish_run(self) -> None:
        self.running = False
        self._run_ended = time.monotonic()
        self.query_one("#run-status", RunStatus).refresh()
        self._topbar()

    def _on_progress(self, message: str) -> None:
        status = self.query_one("#run-status", RunStatus)
        if status.message and status.message != "Starting":
            line = Text()
            line.append(" ✓ ", f"bold {self.palette['success']}")
            line.append(f"{self.run_elapsed():6.1f}s  ", self.palette["foreground-muted"])
            line.append(status.message)
            self.query_one("#run-log", RichLog).write(line)
        self.run_steps += 1
        status.message = message

    def _error(self, message: str) -> None:
        self.toast(message, "error")

    def _failed(self, message: str) -> None:
        if self.running:
            self.run_failed = True
            self._finish_run()
            self.query_one("#heartbeat", Heartbeat).flat = True
            self.query_one("#run-status", RunStatus).message = message
        self.toast(message, "error")

    def toast(self, message: str, severity: str = "information") -> None:
        self.notify(message, severity=severity, markup=False)  # type: ignore[arg-type]

    # ---------------------------------------------------------- views ---

    def _show(self, view: str) -> None:
        self.query_one("#body", ContentSwitcher).current = view

    def open_report(self, report: dict[str, Any]) -> None:
        self.report = report
        name = td.headline(report).name
        self._session.pop(name, None)
        # Newest first, and only as many as the recent list shows: reports are big.
        self._session = dict(list({name: report, **self._session}.items())[:SESSION_REPORTS])
        self.recent = [name, *(r for r in self.recent if r != name)]
        self.query_one("#score", ScorePanel).show(report)
        self.severity, self.query_text = None, ""
        self.fill_issues()
        self._show("report")
        total = report.get("timings", {}).get("total_seconds")
        head = td.headline(report)
        done = f"{head.name}: {head.score:.1f} (grade {head.grade})"
        self.toast(done + (f" in {total:.0f}s" if isinstance(total, int | float) else ""))

    def fill_issues(self) -> None:
        """The issue table at the current severity filter and `/find` text."""
        if self.report is None:
            return
        severity = self.severity
        p = self.palette
        table = self.query_one("#issues", IssueTable)
        table.clear(columns=True)
        table.add_columns(Text("sev"), Text("category"), Text("issue"), Text("where"))
        self._issue_rows = td.issue_rows(self.report, severity, self.query_text)
        for row in self._issue_rows:
            style = p[td.SEVERITY_STYLE[row.severity]]
            table.add_row(
                Text(f"{td.SEVERITY_MARK[row.severity]} {row.severity}", f"bold {style}"),
                Text(row.category, p["foreground-muted"]),
                Text(td.clip(row.title, 90)),
                Text(td.clip(row.where, 50), p["secondary"]),
                key=str(row.index),
            )
        shown = f"{len(self._issue_rows)} {severity or 'total'}"
        if self.query_text:
            shown += f' matching "{one_line(self.query_text, 40)}"'
        table.border_title = Text(
            f"issues: {shown}  (0-4 filter, f find, s suppress, o open, e export)"
        )
        self._show_detail(self._issue_rows[0].index if self._issue_rows else None)

    @on(DataTable.RowHighlighted, "#issues")
    def _row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.row_key.value is not None:
            self._show_detail(int(event.row_key.value))

    def _current_issue(self) -> dict[str, Any] | None:
        table = self.query_one("#issues", IssueTable)
        if self.report is None or not self._issue_rows or table.row_count == 0:
            return None
        row = self._issue_rows[min(table.cursor_row, len(self._issue_rows) - 1)]
        issues: list[dict[str, Any]] = self.report.get("issues") or []
        return issues[row.index] if row.index < len(issues) else None

    def _show_detail(self, index: int | None) -> None:
        found = self.query("#detail")
        if not found:  # a highlight event delivered while the app closes
            return
        detail = found.first(Static)
        issues = (self.report or {}).get("issues") or []
        if index is None or index >= len(issues):
            detail.update(
                Text("No issues at this filter.", self.palette["foreground-muted"]), layout=False
            )
            return
        issue = issues[index]
        p = self.palette
        text = Text()
        text.append(one_line(issue.get("title", ""), 200) + "\n", f"bold {p['foreground']}")
        for heading, value in td.issue_detail(issue):
            text.append(f"{heading:<9}", f"bold {p['primary']}")
            text.append(value + "\n")
        steps = ui.evidence_steps(issue, self.report or {})
        if steps:  # what the agent read before it reported this
            text.append("Read     ", f"bold {p['primary']}")
            text.append(
                "; ".join(
                    one_line(f"{s.get('tool', '')} {json_args(s.get('tool_input'))}", 90)
                    for s in steps[:4]
                )
                + (f"; and {len(steps) - 4} more" if len(steps) > 4 else "")
                + "\n"
            )
        detail.update(text, layout=False)

    def open_issue_link(self) -> None:
        issue = self._current_issue()
        links = ui.issue_links(issue, self.report) if issue else []
        if not links:
            self.toast("This issue has no link.", "warning")
            return
        self.open_url(links[0][1])

    def _show_text(self, title: str, lines: Sequence[RenderableType]) -> None:
        log = self.query_one("#text", RichLog)
        log.clear()
        # Text, not str: a str title is parsed as markup, and titles carry report text.
        log.border_title = Text(one_line(title, 100))
        self._show("text")  # shown first: a log that was never on screen renders 78 wide
        for line in lines:
            log.write(line, expand=isinstance(line, Table))  # tables use the full width

    def _show_diff(self, diff: dict[str, Any]) -> None:
        p = self.palette
        repo = one_line((diff.get("repository") or {}).get("full_name") or "", 80)
        base, head = diff.get("base") or {}, diff.get("head") or {}
        lines = [
            Text(
                f"{repo}  {one_line(str(base.get('commit_sha') or '?')[:12])} -> "
                f"{one_line(str(head.get('commit_sha') or '?')[:12])}",
                f"bold {p['foreground']}",
            ),
            Text(f"overall {base.get('overall_score')} -> {head.get('overall_score')}"),
            Text(""),
        ]
        for name, c in (diff.get("category_deltas") or {}).items():
            if c.get("delta"):
                delta = float(c["delta"])
                lines.append(
                    Text(
                        f"  {td.label(name):<18}{c.get('base')} -> {c.get('head')} ({delta:+.1f})",
                        p["success"] if delta > 0 else p["error"],
                    )
                )
        for heading, issues, style in (
            ("new", diff.get("new_issues") or [], "error"),
            ("worse", [w.get("issue", {}) for w in diff.get("worsened_issues") or []], "warning"),
            ("fixed", diff.get("fixed_issues") or [], "success"),
        ):
            lines.append(Text(f"\n{heading}: {len(issues)}", f"bold {p[style]}"))
            for issue in issues[:40]:
                where = td.location(issue)
                lines.append(
                    Text(
                        f"  [{one_line(issue.get('severity', ''), 10)}] "
                        f"{one_line(issue.get('title', ''), 160)}"
                        + (f"  ({where})" if where else "")
                    )
                )
        self._show_text("diff", lines)

    # ------------------------------------------------------ report views ---

    def prefill(self, text: str) -> None:
        """Put `text` in the prompt and focus it, ready for the rest of a command."""
        prompt = self.query_one("#prompt", Input)
        prompt.value = text
        prompt.cursor_position = len(text)
        prompt.focus()

    def _open(self) -> dict[str, Any] | None:
        """The open report, or None after telling the user to open one."""
        if self.report is None:
            self.toast(
                "Open a report first: audit a repository, or pick one from /reports.", "warning"
            )
        return self.report

    def _table(self, columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> Table:
        """A plain table for a text view; every cell goes through `cell`."""
        p = self.palette
        table = Table(
            box=box.SIMPLE_HEAD,
            header_style=f"bold {p['primary']}",
            border_style=p["panel"],
            pad_edge=False,
        )
        for column in columns:
            table.add_column(Text(column), overflow="fold")
        for row in rows[:MAX_TABLE_ROWS]:
            table.add_row(*(cell(value) for value in row))
        if len(rows) > MAX_TABLE_ROWS:
            table.caption = f"{len(rows) - MAX_TABLE_ROWS} more not shown"
        return table

    # ------------------------------------------------------------ keys ---

    def _local_env(self) -> Path | None:
        return local_env_file(self.env_file) if self.env_file else None

    def _show_keys(self) -> None:
        muted = self.palette["foreground-muted"]
        config = self.config
        active = f"{config.model_provider} · {config.model_for()}"
        if config.fallback_provider:
            active += f"   fallback {config.fallback_provider}"
        session_keys = [t for t in keys.KEY_TARGETS if keys.variable(t) in self._session_changes]
        lines: list[RenderableType] = [
            Text(one_line(f"provider: {active}", 120)),
            self._table(
                ("key", "variable", "value", "used as"),
                [
                    [r.target, r.variable, r.shown, r.role]
                    for r in td.key_rows(config, session_keys)
                ],
            ),
            Text("/set-keys <key ...|all> pastes keys at a hidden prompt", muted),
            Text("/unset-keys <key ...|all> removes keys", muted),
            Text("/provider <name> [model] switches the provider", muted),
            Text("/fallback <name|off> [model] sets the fallback provider", muted),
            Text("add --session to use a key or provider in this session only", muted),
        ]
        if self._session_changes:
            lines.append(Text("session-only changes: /session (reset with /session reset)", muted))
        if (local := self._local_env()) is not None:
            lines.append(Text(f"keys file: {local}", muted))
        self._show_text("API keys", lines)

    def _keys_command(self, name: str, targets: list[str], *, session: bool) -> None:
        """`/set-keys` and `/unset-keys`: on the named keys, or on the ones picked
        from a list when none is named."""
        act = self._ask_keys if name == "set-keys" else self._unset_keys
        if targets:
            act(targets, session=session)
            return
        verb = "set" if name == "set-keys" else "remove"
        where = " for this session only" if session else ""
        rows = td.key_rows(self.config)

        def picked(chosen: list[str] | None) -> None:
            if chosen:
                act(chosen, session=session)

        self.push_screen(KeyPicker(f"Pick the keys to {verb}{where}", rows), picked)

    def _ask_keys(self, targets: list[str], *, session: bool = False) -> None:
        """`/set-keys`: a hidden prompt for each of `targets` in turn."""
        if not session and self._local_env() is None:
            self.toast(
                "No env file to save keys to (started with --env-file ''): use --session.", "error"
            )
            return
        self._key_total = len(targets)
        self._key_queue = targets[1:]
        self._ask_key(targets[0], session=session)

    def _ask_key(self, target: str, *, session: bool = False) -> None:
        self._pending_key, self._pending_session = target, session
        prompt = self.query_one("#prompt", Input)
        prompt.value = ""
        prompt.password = True
        prompt.suggester = None  # nothing to complete, and nothing recent to show
        where = "for this session only" if session else "to save it"
        step = ""
        if (total := self._key_total) > 1:
            step = f"({total - len(self._key_queue)} of {total}, enter with nothing skips) "
        prompt.placeholder = (
            f"Paste {keys.variable(target)} (hidden) {where} {step}then enter. esc cancels."
        )
        prompt.focus()

    def _next_key(self, session: bool) -> None:
        """Ask for the next queued key, if any."""
        if self._key_queue:
            self._ask_key(self._key_queue.pop(0), session=session)
        else:
            self._key_total = 1

    def _unset_keys(self, targets: list[str], *, session: bool = False) -> None:
        """`/unset-keys`: stop using `targets`' keys now; unless `session`, also remove
        them from .env.local (and the OS keyring when USE_KEYRING is on)."""
        local = self._local_env()
        if not session and local is None:
            self.toast(
                "No env file to remove keys from (started with --env-file ''): use --session.",
                "error",
            )
            return
        changed: dict[str, Any] = {keys.KEY_TARGETS[t]: "" for t in targets}
        names = [keys.variable(t) for t in targets]
        saved = None
        if not session and local is not None:
            try:
                for target in targets:
                    keys.remove_key(local, target)
                    if self.config.use_keyring:
                        keys.remove_keyring(target)
            except (ConfigurationError, OSError) as e:
                self.toast(f"Keys not removed: {e}", "error")
                return
            except Exception as e:  # a keyring backend's own error
                self.toast(f"Keys not removed from the OS keyring ({type(e).__name__})", "error")
                return
            saved = dataclasses.replace(self._saved_config, **changed)
            user = user_env_file()
            others = [Path(self.env_file), local_env_file(user), user]
            for target in targets:
                for path, found in keys.still_set(
                    target, [p for p in others if p.absolute() != local.absolute()]
                ):
                    self.toast(
                        one_line(
                            f"{', '.join(found)} is still in {path}: it comes back at the next start",
                            160,
                        ),
                        "warning",
                    )
                if self._sources.get(keys.KEY_TARGETS[target]) == "environment":
                    self.toast(
                        f"{keys.variable(target)} is still an environment variable: it comes "
                        "back at the next start",
                        "warning",
                    )
        for name in names:
            if session:
                self._session_changes[name] = "removed"
            else:
                self._session_changes.pop(name, None)
        self._apply_config(dataclasses.replace(self.config, **changed), saved)
        where = " for this session" if session else ""
        self.toast(one_line(f"Removed {', '.join(names)}{where}", 160))
        self._show_keys()

    def _end_key_prompt(self) -> None:
        self._pending_key, self._pending_session = None, False
        prompt = self.query_one("#prompt", Input)
        prompt.value = ""
        prompt.password = False
        prompt.placeholder = PROMPT_PLACEHOLDER
        prompt.suggester = PromptSuggester(lambda: self.recent)

    def _apply_config(self, config: Config, saved: Config | None = None) -> None:
        """Use `config` from now on: the next run builds a new service with it (one in
        progress keeps its own). `saved` is the new saved configuration, when the
        change was saved too."""
        self.config = config
        register_secrets(config.secret_values())  # a key entered this session
        if saved is not None:
            self._saved_config = saved
        with self._service_lock:
            self._service = None
        self._topbar()
        if self.running:
            self.toast("The run in progress keeps its settings; this applies from the next run.")

    def _warn_if_shadowed(self, field_name: str, variable: str) -> None:
        """A saved value loses to a real environment variable at the next start."""
        if self._sources.get(field_name) == "environment":
            self.toast(
                f"Saved, but {variable} is also set in the environment, which wins when "
                "DrRepo next starts. This session uses the new value.",
                "warning",
            )

    def _save_key(self, raw: str) -> None:
        target, session, local = self._pending_key, self._pending_session, self._local_env()
        several = self._key_total > 1
        self._end_key_prompt()
        if target is None or (local is None and not session):
            return
        if several and not raw.strip():
            self.toast(f"{keys.variable(target)} skipped.")
        else:
            self._save_one_key(target, raw, session=session, local=local)
        self._next_key(session)

    def _save_one_key(self, target: str, raw: str, *, session: bool, local: Path | None) -> None:
        field_name, name = keys.KEY_TARGETS[target], keys.variable(target)
        try:
            key, warning = keys.validate_key(target, raw)
            changed: dict[str, Any] = {field_name: key}
            config = dataclasses.replace(self.config, **changed)
            if session:
                where = "this session only (not saved)"
            elif local is None:
                return
            elif config.use_keyring:
                keys.write_keyring(target, key)
                keys.remove_key(local, target)  # a copy in the file would win
                where = "the OS keyring"
            else:
                keys.write_key(local, target, key)
                where = local.name
        except (keys.InvalidKeyError, ConfigurationError, OSError) as e:
            self.toast(f"Key not saved: {e}", "error")
            return
        except Exception as e:  # a keyring backend's own error
            self.toast(f"Key not saved: the OS keyring refused it ({type(e).__name__})", "error")
            return
        if session:
            self._session_changes[name] = keys.mask(key)
            self._apply_config(config)
            self.toast(f"{name} for {where} ({keys.mask(key)}). Checking...")
        else:
            self._session_changes.pop(name, None)
            self._apply_config(config, dataclasses.replace(self._saved_config, **changed))
            self.toast(f"{name} saved to {where} ({keys.mask(key)}). Checking...")
            self._warn_if_shadowed(field_name, name)
        if warning:
            self.toast(warning.capitalize(), "warning")
        self._show_keys()

        def check() -> tuple[bool, str]:
            from drrepo.interfaces.health import check_key

            return check_key(config, target)

        def checked(result: tuple[bool, str]) -> None:
            usable, status = result
            self.toast(f"{target} key: {status}", "information" if usable else "error")

        self._background(check, checked)

    def _set_provider(self, provider: str, model: str, *, session: bool = False) -> None:
        """`/provider`: the LLM provider (and model) from the next run on; saved to
        .env.local unless `session`. `Config.with_provider` gives the new provider
        its own defaults (Groq's free-tier limits, say), as a restart would."""
        local = self._local_env()
        if not session and local is None:
            self.toast(
                "No env file to save settings to (started with --env-file ''): use --session.",
                "error",
            )
            return
        try:
            config = self.config.with_provider(provider, model)
            saved = None
            if not session and local is not None:
                saved = self._saved_config.with_provider(provider, model)
                if saved.model_provider != self._saved_config.model_provider:
                    # The per-role models name the old provider's: clear them on disk
                    # too, or the next start brings them back.
                    keys.clear_provider_models(local, Path(self.env_file), model_name=False)
                keys.set_value(local, "MODEL_PROVIDER", provider)
                keys.set_value(local, "MODEL_NAME", model)
        except (ConfigurationError, OSError) as e:
            self.toast(f"Provider not changed: {e}", "error")
            return
        changes = {"MODEL_PROVIDER": provider, "MODEL_NAME": model}
        for name, value in changes.items():
            if session:
                self._session_changes[name] = value
            else:
                self._session_changes.pop(name, None)
        self._apply_config(config, saved)
        suffix = " (this session only)" if session else ""
        self.toast(one_line(f"Provider: {provider} · {config.model_for()}{suffix}", 120))
        if not session:
            self._warn_if_shadowed("model_provider", "MODEL_PROVIDER")
        if config.validate_for_llm():
            self.toast(f"No {provider} key yet: type /set-keys {provider}", "warning")

    def _set_fallback(self, provider: str, model: str, *, session: bool = False) -> None:
        """`/fallback`: FALLBACK_PROVIDER ("" = off) and its model, like `/provider`."""
        local = self._local_env()
        if not session and local is None:
            self.toast(
                "No env file to save settings to (started with --env-file ''): use --session.",
                "error",
            )
            return
        try:
            config = self.config.with_fallback(provider, model)
            saved = None
            if not session and local is not None:
                saved = self._saved_config.with_fallback(provider, model)
                keys.set_value(local, "FALLBACK_PROVIDER", provider)
                keys.set_value(local, "FALLBACK_MODEL_NAME", config.fallback_model_name)
        except (ConfigurationError, OSError) as e:
            self.toast(f"Fallback not changed: {e}", "error")
            return
        changes = {"FALLBACK_PROVIDER": provider, "FALLBACK_MODEL_NAME": config.fallback_model_name}
        for name, value in changes.items():
            if session:
                self._session_changes[name] = value
            else:
                self._session_changes.pop(name, None)
        self._apply_config(config, saved)
        suffix = " (this session only)" if session else ""
        if not provider:
            self.toast(f"Fallback provider off{suffix}")
            return
        fallback = config.fallback_config()
        if fallback is None:
            # Same reasons fallback_config gives no fallback: no key, or the primary.
            missing = config.with_provider(provider, model).validate_for_llm()
            reason = (
                f"no {provider} key yet: type /set-keys {provider}"
                if missing
                else "it is the same provider and model as the main one"
            )
            self.toast(f"Fallback {provider} set{suffix}, but unused: {reason}", "warning")
            return
        self.toast(one_line(f"Fallback: {provider} · {fallback.model_for()}{suffix}", 120))
        if not session:
            self._warn_if_shadowed("fallback_provider", "FALLBACK_PROVIDER")

    def _show_session(self) -> None:
        muted = self.palette["foreground-muted"]
        lines = td.session_lines(self._session_changes)
        body: list[RenderableType] = [Text(line) for line in lines] or [
            Text("Nothing session-only: every setting is as saved.")
        ]
        body.append(Text("\n/session reset goes back to the saved settings", muted))
        self._show_text("session", body)

    def _reset_session(self) -> None:
        if not self._session_changes:
            self.toast("Nothing to reset: every setting is as saved.")
            return
        self._session_changes.clear()
        self._apply_config(self._saved_config)
        self.toast(
            one_line(
                f"Back to the saved settings: {self.config.model_provider} · "
                f"{self.config.model_for()}",
                120,
            )
        )

    def _heading(self, text: str) -> Text:
        return Text(f"\n{text}", f"bold {self.palette['secondary']}")

    def _find(self, query: str) -> None:
        if self._open() is None:
            return
        self.query_text = query.strip()
        self.fill_issues()
        self._show("report")
        if self._issue_rows:
            self.query_one("#issues", IssueTable).focus()
        else:
            self.toast(f'No issue matches "{one_line(query, 60)}".', "warning")

    def _show_deps(self, *, vulnerable: bool) -> None:
        report = self._open()
        if report is None:
            return
        p = self.palette
        dependencies = report.get("dependencies") or []
        runtime = sum(1 for d in dependencies if d.get("scope") == "runtime")
        flagged = sum(1 for d in dependencies if d.get("vulnerabilities"))
        lines: list[RenderableType] = [
            Text(
                f"{len(dependencies)} packages, {runtime} runtime, {flagged} with advisories",
                f"bold {p['foreground']}",
            )
        ]
        rows = ui.dependency_rows(report, vulnerable_only=vulnerable)
        if not rows:
            lines.append(
                Text(
                    "No package has a known advisory."
                    if vulnerable and dependencies
                    else "No exactly versioned dependencies in manifests or lockfiles.",
                    p["foreground-muted"],
                )
            )
        else:
            lines.append(
                self._table(
                    ("ecosystem", "package", "version", "scope", "license", "advisories", "ids"),
                    [
                        [
                            r["ecosystem"],
                            r["package"],
                            r["version"],
                            r["scope"],
                            r["license"],
                            Text(str(r["advisories"]), f"bold {p['error']}")
                            if r["advisories"]
                            else Text("0", p["foreground-muted"]),
                            r["advisory ids"],
                        ]
                        for r in rows
                    ],
                )
            )
        licenses = ui.license_counts(report)
        if licenses:
            lines.append(self._heading("Runtime licenses"))
            lines.append(self._table(("license", "packages"), list(licenses.items())))
        self._show_text(f"dependencies: {td.headline(report).name}", lines)

    def _show_trace(self, category: str | None) -> None:
        report = self._open()
        if report is None:
            return
        p = self.palette
        names = list(report.get("category_scores") or {})
        if category is not None and category not in names:
            self.toast(
                f"No category {one_line(category, 40)}; choose from {', '.join(names)}.", "error"
            )
            return
        rows = ui.trace_rows(report, category)
        if not rows:
            self._show_text(
                "investigation trace",
                [Text("No tool-calling investigation ran for this report.", p["foreground-muted"])],
            )
            return
        lines: list[RenderableType] = []
        for number, row in enumerate(rows[:MAX_TABLE_ROWS], 1):
            head = Text(f"{number:>3} ", p["foreground-muted"])
            head.append(td.label(row["category"]) + " · ", p["secondary"])
            head.append(one_line(row["tool"], 60), f"bold {p['foreground']}")
            head.append("  " + one_line(row["input"], 200), p["accent"])
            lines.append(head)
            lines.append(Text("    " + one_line(row["observation"], 400), p["foreground-muted"]))
        if len(rows) > MAX_TABLE_ROWS:
            lines.append(Text(f"{len(rows) - MAX_TABLE_ROWS} more not shown", p["warning"]))
        self._show_text(f"investigation trace: {td.headline(report).name}", lines)

    def _show_details(self) -> None:
        report = self._open()
        if report is None:
            return
        p = self.palette
        lines: list[RenderableType] = []
        if fixes := report.get("suggested_fixes"):
            lines.append(self._heading(f"Suggested fixes ({len(fixes)}): review before applying"))
            for fix in fixes:
                where = one_line(f"{fix.get('file')}:{fix.get('line')}", 120)
                lines.append(Text(f"\n{one_line(fix.get('title'), 120)}  {where}", "bold"))
                lines.append(Text(sanitize(fix.get("explanation", ""))))
                for row in sanitize(fix.get("patch", "")).splitlines():
                    style = (
                        p["success"]
                        if row.startswith("+")
                        else p["error"]
                        if row.startswith("-")
                        else p["foreground-muted"]
                    )
                    lines.append(Text(row, style))
        plan = report.get("investigation_plan") or {}
        if plan:
            lines.append(self._heading("Lead Investigator's plan"))
            lines.append(
                self._table(
                    ("category", "depth", "rationale"),
                    [
                        [td.label(n), (s or {}).get("depth"), (s or {}).get("rationale")]
                        for n, s in plan.items()
                    ],
                )
            )
        notice = llm_notice(report)
        if notice:
            lines.append(self._heading("LLM"))
            lines.append(Text(one_line(notice[0], 500), p["warning"] if notice[1] else ""))
        usage = report.get("llm_usage") or {}
        if usage:
            lines.append(self._heading("LLM usage"))
            lines.append(
                Text(
                    f"{usage.get('used_tokens', 0):,} of {usage.get('max_tokens', 0):,} tokens"
                    + (
                        f" (~${usage['estimated_cost_usd']:.4f})"
                        if isinstance(usage.get("estimated_cost_usd"), (int, float))
                        else ""
                    )
                )
            )
            rows = ui.usage_rows(report)
            if rows:
                lines.append(
                    self._table(
                        ("step", "tokens", "share"),
                        [[r["step"], f"{r['tokens']:,}", r["share"]] for r in rows],
                    )
                )
        tables = ui.provenance_rows(report)
        if tables["models"]:
            lines.append(self._heading("Models"))
            lines.append(
                self._table(
                    ("role", "provider", "model"), [list(r.values()) for r in tables["models"]]
                )
            )
        if tables["tools"]:
            lines.append(self._heading("Scanner versions"))
            lines.append(
                self._table(("tool", "version"), [list(r.values()) for r in tables["tools"]])
            )
        collectors = report.get("collector_status") or {}
        if collectors:
            lines.append(self._heading("Collectors"))
            lines.append(
                self._table(
                    ("collector", "status", "detail"),
                    [
                        [name, (s or {}).get("status"), (s or {}).get("detail") or ""]
                        for name, s in collectors.items()
                    ],
                )
            )
        suppressed = ui.suppressed_rows(report)
        if suppressed:
            lines.append(self._heading("Suppressed findings"))
            lines.append(
                self._table(
                    ("severity", "issue", "rule", "reason", "origin", "expires"),
                    [
                        [
                            r["severity"],
                            r["issue"],
                            r["rule"],
                            r["reason"],
                            r["origin"],
                            r["expires"],
                        ]
                        for r in suppressed
                    ],
                )
            )
        if not lines:
            lines.append(Text("This report carries no run details.", p["foreground-muted"]))
        self._show_text(f"details: {td.headline(report).name}", lines)

    def _suppress(self, reason: str) -> None:
        from drrepo.report.suppressions import REPOSITORY_FILE, append_suppression

        if self._open() is None:
            return
        issue = self._current_issue()
        if issue is None:
            self.toast("Select an issue in the table first.", "warning")
            return
        configured = bool(self.config.suppressions_file)
        path = Path(self.config.suppressions_file or REPOSITORY_FILE)
        expires = datetime.now(UTC).date() + timedelta(days=SUPPRESS_DAYS)

        def work() -> None:
            append_suppression(path, issue, reason=reason, expires=expires)

        def done(_result: None) -> None:
            note = (
                "It applies from the next audit."
                if configured
                else f"Set SUPPRESSIONS_FILE={path} to apply it to later audits."
            )
            self.toast(f"Suppressed until {expires} in {path}. {note}")

        self._background(work, done)

    def _latest(self, repo: str) -> dict[str, Any] | None:
        """This session's report of `repo`, else the store's latest."""
        from drrepo.models import RepoRef

        if repo in self._session:
            return self._session[repo]
        found: dict[str, Any] | None = self.store().latest_report(RepoRef.parse(repo).html_url)
        return found

    def _compare_reports(self, a: str, b: str, *, fresh: bool) -> dict[str, dict[str, Any]]:
        """Both repositories' reports: the latest ones unless `fresh`, else new audits."""
        reports = []
        for tag, repo in (("A", a), ("B", b)):
            report = None if fresh else self._latest(repo)
            if report is None:

                def tagged(message: str, tag: str = tag) -> None:
                    self._progress(f"[{tag}] {message}")

                report = self.service().analyze(repo, progress=tagged, cancel=self._cancel)
            else:
                self._progress(f"[{tag}] Reused the latest report of {repo}")
            reports.append(report)
        return {"a": reports[0], "b": reports[1]}

    def _show_compare(self, a: dict[str, Any], b: dict[str, Any]) -> None:
        p = self.palette
        name_a, name_b = ui.repo_names(a, b)

        def score(value: Any) -> Text:
            if not isinstance(value, int | float):
                return Text("—", p["foreground-muted"])
            return Text(f"{value:.1f}", p[td.score_style(float(value))])

        def change(value: Any) -> Text:
            if not isinstance(value, int | float) or value == 0:
                return Text("0.0" if value == 0 else "—", p["foreground-muted"])
            return Text(f"{value:+.1f}", p["success"] if value > 0 else p["error"])

        lines: list[RenderableType] = [
            self._table(
                ("category", name_a, name_b, "B − A"),
                [
                    [
                        r["category"],
                        score(r[name_a]),
                        score(r[name_b]),
                        change(r["difference (B − A)"]),
                    ]
                    for r in ui.repo_compare_rows(a, b)
                ],
            ),
            self._heading("Issues"),
            self._table(
                ("severity", name_a, name_b),
                [[r["severity"], r[name_a], r[name_b]] for r in ui.issue_count_rows(a, b)],
            ),
        ]
        overlap = ui.dependency_overlap(a, b)
        lines.append(self._heading("Shared dependencies"))
        lines.append(
            Text(
                f"{len(overlap['shared'])} shared, {overlap['only_a']} only in {one_line(name_a, 60)},"
                f" {overlap['only_b']} only in {one_line(name_b, 60)}",
                p["foreground-muted"],
            )
        )
        if overlap["shared"]:
            lines.append(
                self._table(
                    ("ecosystem", "package", name_a, name_b, "advisories"),
                    [list(r.values()) for r in overlap["shared"]],
                )
            )
        shared_rules = ui.rule_overlap(a, b)
        if shared_rules:
            lines.append(self._heading("Rules that fire in both"))
            lines.append(
                self._table(
                    ("rule", "severity", name_a, name_b),
                    [[r["rule"], r["severity"], r[name_a], r[name_b]] for r in shared_rules],
                )
            )
        self._show_text(f"compare: {name_a} vs {name_b}", lines)

    def _runs(self, repo: str) -> list[dict[str, Any]]:
        from drrepo.models import RepoRef

        runs: list[dict[str, Any]] = self.store().runs(RepoRef.parse(repo).html_url)
        return runs

    def _show_history(self, repo: str, runs: list[dict[str, Any]]) -> None:
        p = self.palette
        if not runs:
            self._show_text(f"history: {repo}", [Text(f"No recorded runs for {repo}.")])
            return
        rows = td.history_rows(runs)
        lines = [
            Text(td.sparkline([overall for _, _, overall in rows]), f"bold {p['primary']}"),
            Text(""),
        ]
        for when, commit, overall in rows:
            line = Text(f"  {when:<17} {commit:<13}")
            line.append(
                "  n/a" if overall is None else f"{overall:5.1f}",
                p[td.score_style(overall)],
            )
            lines.append(line)
        self._show_text(f"history: {repo}", lines)

    def _load_recent(self) -> list[dict[str, Any]]:
        listed: list[dict[str, Any]] = self.store().recent_reports(20)
        return listed

    def _show_recent(self, entries: list[dict[str, Any]]) -> None:
        options = self.query_one("#recent", OptionList)
        options.clear_options()
        session = [
            {"repository": name, "overall_score": report.get("overall_score")}
            for name, report in self._session.items()
        ]
        names: list[str] = []
        for entry in [*session, *entries]:
            if len(names) >= 8:
                break
            # The full name is the id (and what the suggester offers): `_reopen` parses
            # it back. Only the shown text is cut.
            name = str(entry.get("repository") or "").strip()
            if not name or name in names:
                continue
            names.append(name)
            score = entry.get("overall_score")
            prompt = Text(f"{one_line(name, 80):<40}")
            if isinstance(score, int | float):
                prompt.append(f"{score:5.1f}", self.palette[td.score_style(float(score))])
            options.add_option(Option(prompt, id=name))
        if not names:
            options.add_option(
                Option(Text("no reports yet: paste a repository below"), disabled=True)
            )
        self.recent = names + [r for r in self.recent if r not in names]

    @on(OptionList.OptionSelected, "#recent")
    def _reopen(self, event: OptionList.OptionSelected) -> None:
        name = event.option.id
        if not name:
            return
        if name in self._session:
            self.open_report(self._session[name])
            return

        def work() -> dict[str, Any] | None:
            from drrepo.models import RepoRef

            return self.store().latest_report(RepoRef.parse(name).html_url)

        def done(report: dict[str, Any] | None) -> None:
            if report is None:
                self.toast(f"No stored report for {name}; type it to audit it.", "warning")
            else:
                self.open_report(report)

        self._background(work, done)

    def _export(self, formats: tuple[str, ...]) -> None:
        report = self.report
        if report is None:
            self.toast("No report is open.", "warning")
            return

        def work() -> list[Path]:
            from drrepo.service import save_report

            return save_report(report, paths.reports_dir(self.config.data_dir), formats)

        self._background(work, lambda paths: self.toast("Wrote " + ", ".join(map(str, paths))))

    def _open_folder(self, name: str) -> None:
        path = paths.folder(name, self.config.data_dir)

        def done(opened: bool) -> None:
            if opened:
                self.toast(f"Opened {path.absolute()}")
            else:
                self.toast(
                    f"Could not start a file manager; the folder is {path.absolute()}", "warning"
                )

        self._background(lambda: paths.open_folder(path), done)

    # ---------------------------------------------------------- actions ---

    def action_export_html(self) -> None:
        self._export(("html",))

    def action_cycle_theme(self) -> None:
        self.theme = td.next_theme(self.theme)

    def action_home(self) -> None:
        self._show("home")
        self.query_one("#prompt", Input).focus()

    def action_help(self) -> None:
        p = self.palette
        lines = [Text("Commands", f"bold {p['primary']}")]
        for spec in td.COMMANDS.values():
            # A long usage keeps a gap before its help instead of running into it.
            line = Text(f"  {spec.usage:<40}  ", p["foreground"])
            line.append(spec.help, p["foreground-muted"])
            lines.append(line)
        lines += [Text(""), Text("Keys", f"bold {p['primary']}")]
        for key, what in (
            ("tab", "move between the prompt and the issue table"),
            ("0-4", "issue table: all, critical, high, medium, low"),
            ("o / e", "issue table: open on GitHub / export HTML"),
            ("f / s", "issue table: find text / suppress the selected issue"),
            ("esc", "close the keys panel, cancel a run, or back to the prompt"),
            ("ctrl+t", "next theme"),
            ("ctrl+l", "start screen"),
            ("ctrl+q", "quit"),
        ):
            line = Text(f"  {key:<10}", p["accent"])
            line.append(what)
            lines.append(line)
        lines += [
            Text(""),
            Text(
                "Every CLI command still works: drrepo audit <url>, drrepo eval, ...",
                p["foreground-muted"],
            ),
        ]
        self._show_text("help", lines)

    def action_escape(self) -> None:
        if self.screen.query("HelpPanel"):  # Textual's keys panel (ctrl+p, Keys) has no close key
            self.action_hide_help_panel()
            return
        if self._pending_key is not None:
            self._end_key_prompt()
            self._key_queue, self._key_total = [], 1
            self.toast("Key not saved.")
            return
        if self.running:
            self._cancel.set()
            self.query_one("#run-status", RunStatus).message = "Cancelling"
            return
        self.query_one("#prompt", Input).focus()

    async def action_quit(self) -> None:
        if self.running and not self._quit_armed:
            self._quit_armed = True
            self.toast("A run is in progress. Press ctrl+q again to quit.", "warning")
            return
        self._cancel.set()
        self.exit()


def run(
    config: Config,
    theme: str | None = None,
    env_file: str = ".env",
    sources: dict[str, str] | None = None,
) -> int:
    app = DrRepoApp(config, theme=theme, env_file=env_file, sources=sources)
    app.run()
    if app.running and not app.wait_for_run(0):
        print("Stopping the run and removing its clone...", file=sys.stderr)
        if not app.wait_for_run(CLEANUP_SECONDS):
            print(
                "The run did not stop in time; its clone may be left in the temp folder.",
                file=sys.stderr,
            )
    return 0
