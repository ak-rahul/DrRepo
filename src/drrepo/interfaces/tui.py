"""`drrepo` with no arguments: the terminal UI.

A prompt at the bottom takes a repository URL (an audit) or a slash command
(`/quick`, `/diff`, `/history`, `/export`, `/theme`, `/help`). Runs go through
the same `AnalysisService` as the CLI and Streamlit, on a background thread that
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
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast

from rich.color import Color as RichColor
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.color import Color
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.geometry import Region
from textual.reactive import reactive
from textual.strip import Strip
from textual.suggester import Suggester
from textual.theme import Theme
from textual.widget import Widget
from textual.widgets import ContentSwitcher, DataTable, Footer, Input, OptionList, RichLog, Static
from textual.widgets.option_list import Option

from drrepo.config import Config
from drrepo.interfaces import tui_data as td
from drrepo.interfaces import tui_fx as fx
from drrepo.interfaces import tui_px as px
from drrepo.log import logger
from drrepo.untrusted import one_line
from drrepo.version import __version__

if TYPE_CHECKING:
    from drrepo.report.store import ReportStore
    from drrepo.service import AnalysisService

ServiceFactory = Callable[[Config], "AnalysisService"]
StoreFactory = Callable[[Config], "ReportStore"]
REPORTS_DIR = Path("reports")
SESSION_REPORTS = 8  # reports kept in memory to reopen without a read
CLEANUP_SECONDS = 20.0  # how long quitting mid-run waits for the run to clean up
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


class RunCancelled(BaseException):
    """Raised from the progress callback to stop a run at its next step.

    A BaseException, so the pipeline's degrade-don't-crash `except Exception`
    handlers let it through and `Workflow.run`'s `finally` still removes the clone.
    """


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
        message = self.message
        if self.animated:
            shown = message[: max(0, self.frame - self._typed_from) * 3]
            message = shown + ("▌" if len(shown) < len(message) else "")
        canvas.write(x, 0, td.clip(message, width - x), p["foreground"])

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
    ]

    def action_filter(self, severity: str) -> None:
        app = _drrepo(self)
        app.fill_issues(severity or None)

    def action_open_link(self) -> None:
        app = _drrepo(self)
        app.open_issue_link()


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
    ) -> None:
        super().__init__()
        self.config = config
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
                placeholder="Paste a GitHub URL or owner/repo, or type / for commands",
                id="prompt",
                suggester=PromptSuggester(lambda: self.recent),
            )
        yield Footer()

    def on_mount(self) -> None:
        self.theme_changed_signal.subscribe(self, self._on_theme_changed)
        self.query_one("#recent", OptionList).border_title = "recent reports"
        self.query_one(
            "#issues", IssueTable
        ).border_title = "issues  (0-4 filter, o open, e export)"
        self.query_one("#detail", Static).border_title = "detail"
        self._topbar()
        self.query_one("#prompt", Input).focus()
        if self._unknown_theme:
            self.toast(f"Unknown theme {self._unknown_theme}; using {self.theme}.", "warning")
        self._background(self._load_recent, self._show_recent, quiet=True)
        # After the start screen settles (or at the first keystroke, below).
        self.set_timer(2.2, self._warm)

    def _tips(self) -> Text:
        text = Text(justify="center")
        for key, what in (
            ("owner/repo", "audit"),
            ("/quick", "no LLM"),
            ("/diff", "compare commits"),
            ("/help", "all commands"),
            ("ctrl+t", "theme"),
        ):
            text.append(f" {key} ", "bold reverse")
            text.append(f" {what}   ")
        return text

    def _topbar(self) -> None:
        p = self.palette
        text = Text()
        text.append(" ✚ DrRepo ", f"bold {p['background']} on {p['primary']}")
        text.append(f" {__version__}  ", p["foreground-muted"])
        if self.config.validate_for_llm():
            text.append("no LLM key: deterministic only", p["warning"])
        else:
            text.append(
                one_line(f"{self.config.model_provider} · {self.config.model_for()}", 80),
                p["foreground"],
            )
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
            self.fill_issues(None)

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
    ) -> threading.Thread:
        """Run `work` on a daemon thread, then `done` on the UI thread."""

        def target() -> None:
            try:
                result = work()
            except BaseException as e:
                if not quiet:
                    self._post(self._failed, _describe(e))
                return
            self._post(done, result)

        thread = threading.Thread(target=target, daemon=True, name="drrepo-tui")
        thread.start()
        return thread

    def _progress(self, message: str) -> None:
        if self._cancel.is_set():
            raise RunCancelled
        self._post(self._on_progress, one_line(message, 200))

    # --------------------------------------------------------- commands ---

    @on(Input.Submitted, "#prompt")
    def _submitted(self, event: Input.Submitted) -> None:
        event.input.value = ""
        self.run_command(event.value)

    def run_command(self, value: str) -> None:
        command = td.parse_command(value)
        name, args = command.name, command.args
        if name == "noop":
            return
        if name == "error":
            self.toast(command.error, "error")
        elif name in ("audit", "quick", "diff"):
            self._start_run(command)
        elif name == "history":
            repo = args["repo"]
            self._background(lambda: self._runs(repo), lambda runs: self._show_history(repo, runs))
        elif name == "reports":
            self.action_home()
            self.query_one("#recent", OptionList).focus()
        elif name == "export":
            self._export(args["formats"])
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
        repo = args["repo"]
        self.running, self.run_failed, self.run_steps = True, False, 0
        self._run_started = time.monotonic()
        self._cancel.clear()
        title = {"audit": "Auditing", "quick": "Quick audit of", "diff": "Comparing"}[command.name]
        self.query_one("#run-title", Static).update(Text(f"{title} {repo}"))
        self.query_one("#heartbeat", Heartbeat).flat = False
        self.query_one("#run-log", RichLog).clear()
        self.query_one("#run-status", RunStatus).message = "Starting"
        self._show("run")
        self._topbar()

        def work() -> Any:
            service = self.service()
            if command.name == "diff":
                return service.compare(repo, args["base"], args["head"], progress=self._progress)
            return service.analyze(
                repo,
                progress=self._progress,
                ref=args.get("ref"),
                llm=command.name == "audit",
                deep=False if args.get("shallow") else None,
            )

        def done(result: dict[str, Any]) -> None:
            self._finish_run()
            if command.name == "diff":
                self._show_diff(result)
            else:
                self.open_report(result)
                self._background(self._load_recent, self._show_recent, quiet=True)

        self._run_thread = self._background(work, done)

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
        self.fill_issues(None)
        self._show("report")
        total = report.get("timings", {}).get("total_seconds")
        head = td.headline(report)
        done = f"{head.name}: {head.score:.1f} (grade {head.grade})"
        self.toast(done + (f" in {total:.0f}s" if isinstance(total, int | float) else ""))

    def fill_issues(self, severity: str | None) -> None:
        if self.report is None:
            return
        p = self.palette
        table = self.query_one("#issues", IssueTable)
        table.clear(columns=True)
        table.add_columns(Text("sev"), Text("category"), Text("issue"), Text("where"))
        self._issue_rows = td.issue_rows(self.report, severity)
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
        table.border_title = f"issues: {shown}  (0-4 filter, o open, e export)"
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
        detail.update(text, layout=False)

    def open_issue_link(self) -> None:
        from drrepo.interfaces.ui_data import issue_links

        issue = self._current_issue()
        links = issue_links(issue, self.report) if issue else []
        if not links:
            self.toast("This issue has no link.", "warning")
            return
        self.open_url(links[0][1])

    def _show_text(self, title: str, lines: list[Text]) -> None:
        log = self.query_one("#text", RichLog)
        log.clear()
        log.border_title = title
        for line in lines:
            log.write(line)
        self._show("text")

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
            name = one_line(entry.get("repository") or "", 80)
            if not name or name in names:
                continue
            names.append(name)
            score = entry.get("overall_score")
            prompt = Text(f"{name:<40}")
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

            return save_report(report, REPORTS_DIR, formats)

        self._background(work, lambda paths: self.toast("Wrote " + ", ".join(map(str, paths))))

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
            line = Text(f"  {spec.usage:<40}", p["foreground"])
            line.append(spec.help, p["foreground-muted"])
            lines.append(line)
        lines += [Text(""), Text("Keys", f"bold {p['primary']}")]
        for key, what in (
            ("tab", "move between the prompt and the issue table"),
            ("0-4", "issue table: all, critical, high, medium, low"),
            ("o / e", "issue table: open on GitHub / export HTML"),
            ("esc", "cancel a run (at its next step), or back to the prompt"),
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
        if self.running:
            self._cancel.set()
            self.query_one("#run-status", RunStatus).message = "Cancelling at the next step"
            return
        self.query_one("#prompt", Input).focus()

    async def action_quit(self) -> None:
        if self.running and not self._quit_armed:
            self._quit_armed = True
            self.toast("A run is in progress. Press ctrl+q again to quit.", "warning")
            return
        self._cancel.set()
        self.exit()


def run(config: Config, theme: str | None = None) -> int:
    app = DrRepoApp(config, theme=theme)
    app.run()
    if app.running and not app.wait_for_run(0):
        print("Stopping the run and removing its clone...", file=sys.stderr)
        if not app.wait_for_run(CLEANUP_SECONDS):
            print(
                "The run did not stop in time; its clone may be left in the temp folder.",
                file=sys.stderr,
            )
    return 0
