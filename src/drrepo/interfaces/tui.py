"""`drrepo` with no arguments: the terminal UI.

A prompt at the bottom takes a repository URL (an audit) or a slash command
(`/quick`, `/diff`, `/history`, `/export`, `/theme`, `/help`). Runs go through
the same `AnalysisService` as the CLI and Streamlit, on a background thread that
posts progress back to the UI. View logic lives in `tui_data.py` (pure, tested).

Report text is untrusted: everything shown from a report is a `rich.text.Text`
built from `one_line`-sanitized strings, never a markup string, and every widget
that would parse markup (`DataTable` cells, `OptionList`, `notify`) gets `Text`
or `markup=False`.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.color import Color
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.suggester import Suggester
from textual.theme import Theme
from textual.widget import Widget
from textual.widgets import ContentSwitcher, DataTable, Footer, Input, OptionList, RichLog, Static
from textual.widgets.option_list import Option

from drrepo.config import Config
from drrepo.interfaces import tui_data as td
from drrepo.log import logger
from drrepo.report.synthesis import grade
from drrepo.untrusted import one_line
from drrepo.version import __version__

if TYPE_CHECKING:
    from drrepo.service import AnalysisService

ServiceFactory = Callable[[Config], "AnalysisService"]
REPORTS_DIR = Path("reports")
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


class Logo(Static):
    """The DrRepo logo, dissolving in pixel by pixel, then a light sweep now and then."""

    REVEAL = 40

    def on_mount(self) -> None:
        self.frame = 0 if self.app.animation_level != "none" else self.REVEAL * 3
        self.set_interval(1 / 24, self._tick)
        self.update(self._frame())

    def _tick(self) -> None:
        if self.app.animation_level == "none" and self.frame > self.REVEAL * 2:
            return
        if self.is_on_screen:
            self.frame += 1
            self.update(self._frame())

    def _frame(self) -> Text:
        app = _drrepo(self)
        palette = app.palette
        progress = self.frame / self.REVEAL
        lines = td.dissolve(td.LOGO, progress * 1.2, self.frame)
        ramp = app.ramp(len(td.LOGO[0]))
        sweep = (self.frame - self.REVEAL) % 120 - 20 if progress >= 1 else -99
        text = Text(justify="center")
        for r, line in enumerate(lines):
            for c, ch in enumerate(line):
                if ch in td.NOISE:
                    style = palette["accent"]
                elif abs(c - 2 * r - sweep) < 2:
                    style = f"bold {palette['foreground']}"
                else:
                    style = ramp[c]
                text.append(ch, style)
            text.append("\n")
        text.append(
            "\n" + td.typewriter(td.TAGLINE, self.frame - self.REVEAL // 2),
            palette["foreground-muted"],
        )
        return text


class Heartbeat(Static):
    """An EKG trace that scrolls while a run is in progress; flat when it failed."""

    ROWS = 4

    def on_mount(self) -> None:
        self.tick = 0
        self.flat = False
        self.set_interval(1 / 16, self._tick)

    def _tick(self) -> None:
        if self.is_on_screen and not self.flat and self.app.animation_level != "none":
            self.tick += 1
        self.update(self._frame())

    def _frame(self) -> Text:
        app = _drrepo(self)
        palette = app.palette
        width = max(8, self.size.width or 60)
        rows = td.heartbeat(width, self.tick, self.ROWS, flat=self.flat)
        bright = palette["error"] if self.flat else palette["primary"]
        fade = td.gradient((palette["panel"], bright), width)
        dim = td.gradient((palette["background"], palette["secondary"]), width)
        tops = [next((r for r in range(self.ROWS) if rows[r][c] != " "), -1) for c in range(width)]
        text = Text()
        for r in range(self.ROWS):
            for c, ch in enumerate(rows[r]):
                text.append(ch, f"bold {fade[c]}" if tops[c] == r else dim[c])
            if r < self.ROWS - 1:
                text.append("\n")
        return text


class RunStatus(Static):
    """Spinner, the current step and the elapsed time."""

    def on_mount(self) -> None:
        self.tick = 0
        self.message = ""
        self.started = time.monotonic()
        self.done = False
        self.set_interval(1 / 12, self._tick)

    def start(self, message: str) -> None:
        self.started, self.message, self.done = time.monotonic(), message, False

    def _tick(self) -> None:
        if not self.done:
            self.tick += 1
        app = _drrepo(self)
        elapsed = time.monotonic() - self.started
        text = Text()
        text.append(" " if self.done else td.spinner(self.tick), f"bold {app.palette['accent']}")
        text.append(f" {self.message}  ")
        text.append(f"{elapsed:5.1f}s", app.palette["foreground-muted"])
        self.update(text)


class ScorePanel(Static):
    """Big pixel score and grade, issue counts and category bars, counting up on show."""

    FRAMES = 28

    def on_mount(self) -> None:
        self.report: dict[str, Any] | None = None
        self.frame = self.FRAMES
        self.set_interval(1 / 30, self._tick)

    def show(self, report: dict[str, Any]) -> None:
        self.report = report
        self.frame = 0 if self.app.animation_level != "none" else self.FRAMES
        self.update(self._frame())

    def _tick(self) -> None:
        if self.report is not None and self.frame < self.FRAMES:
            self.frame += 1
            self.update(self._frame())

    def redraw(self) -> None:
        if self.report is not None:
            self.update(self._frame())

    def _frame(self) -> Text:
        app = _drrepo(self)
        if self.report is None:
            return Text()
        p = app.palette
        head = td.headline(self.report)
        k = td.ease_out(self.frame, self.FRAMES)
        shown = head.score * k
        colour = p[td.score_style(shown)]
        text = Text()
        text.append(head.name + "\n", f"bold {p['foreground']}")
        if head.commit:
            text.append(f"commit {head.commit}\n", p["foreground-muted"])
        text.append("\n")
        digits = td.pixel_text(f"{round(shown)}")
        letter = td.pixel_text(grade(shown))
        for d, g in zip(digits, letter, strict=True):
            text.append(" " + d, f"bold {colour}")
            text.append("   " + g + "\n", f"bold {p['accent']}")
        text.append(f"\n {head.score:.1f}/100", f"bold {colour}")
        if head.trend:
            text.append(f"   {head.trend}", p["foreground-muted"])
        text.append("\n\n ")
        for sev in td.SEVERITIES:
            n = head.counts[sev]
            style = p[td.SEVERITY_STYLE[sev]] if n else p["foreground-muted"]
            text.append(f"{td.SEVERITY_MARK[sev]} {n} {sev}  ", style)
        text.append("\n\n")
        for row in td.category_rows(self.report):
            text.append(f" {row.label:<16}", p["foreground"])
            if row.score is None:
                text.append("not assessed\n", p["foreground-muted"])
                continue
            value = row.score * k
            filled, empty = td.bar(value, 18)
            text.append(filled, p[td.score_style(value)])
            text.append(empty, p["panel"])
            text.append(f" {value:5.1f}", f"bold {p[td.score_style(value)]}")
            if row.depth != "shallow":
                text.append(f" {row.depth}", p["accent"])
            text.append("\n")
        return text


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
    #logo { width: 100%; content-align: center middle; margin-top: 1; }
    #tips { width: 100%; text-align: center; color: $foreground-muted; margin: 1 0; }
    #recent { width: 64; max-height: 9; margin: 0 0 0 0; border: round $panel; background: $surface; }
    #recent:focus { border: round $primary; }
    #home-inner { width: 100%; height: auto; align: center top; }
    #run { padding: 1 2; }
    #run-title { text-style: bold; color: $primary; margin-bottom: 1; }
    #heartbeat { height: 4; margin-bottom: 1; }
    #run-status { height: 1; margin-bottom: 1; }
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
        theme: str | None = None,
    ) -> None:
        super().__init__()
        self.config = config
        self._service_factory = service_factory or _default_service
        self._service: AnalysisService | None = None
        self._service_lock = threading.Lock()
        self._palette: dict[str, str] | None = None
        self._cancel = threading.Event()
        self.running = False
        self._quit_armed = False
        self.report: dict[str, Any] | None = None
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
                yield Logo(id="logo")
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
            yield Static("❯", id="caret")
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
        self.query_one("#topbar", Static).update(text)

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
        spec = td.THEMES.get(self.theme)
        stops = spec.gradient if spec else (self.palette["secondary"], self.palette["primary"])
        return td.gradient(stops, n)

    def _on_theme_changed(self, _theme: Theme) -> None:
        self._palette = None
        self._topbar()
        self.query_one("#score", ScorePanel).redraw()
        if self.report is not None:
            self.fill_issues(None)

    # ---------------------------------------------------------- threads ---

    def service(self) -> AnalysisService:
        with self._service_lock:
            if self._service is None:
                self._service = self._service_factory(self.config)
            return self._service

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
    ) -> None:
        """Run `work` on a daemon thread (quitting never waits for it), then `done`."""

        def target() -> None:
            try:
                result = work()
            except BaseException as e:
                if not quiet:
                    self._post(self._failed, _describe(e))
                return
            self._post(done, result)

        threading.Thread(target=target, daemon=True, name="drrepo-tui").start()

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
        self.running = True
        self._cancel.clear()
        title = {"audit": "Auditing", "quick": "Quick audit of", "diff": "Comparing"}[command.name]
        self.query_one("#run-title", Static).update(Text(f"{title} {repo}"))
        heartbeat = self.query_one("#heartbeat", Heartbeat)
        heartbeat.flat = False
        log = self.query_one("#run-log", RichLog)
        log.clear()
        self.query_one("#run-status", RunStatus).start("Starting")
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
                if repo not in self.recent:
                    self.recent.insert(0, repo)
                self._background(self._load_recent, self._show_recent, quiet=True)

        self._background(work, done)

    def _finish_run(self) -> None:
        self.running = False
        status = self.query_one("#run-status", RunStatus)
        status.done = True
        self._topbar()

    def _on_progress(self, message: str) -> None:
        status = self.query_one("#run-status", RunStatus)
        if status.message and status.message != "Starting":
            line = Text()
            line.append(" ✓ ", f"bold {self.palette['success']}")
            line.append(status.message)
            self.query_one("#run-log", RichLog).write(line)
        status.message = message

    def _failed(self, message: str) -> None:
        if self.running:
            self._finish_run()
            self.query_one("#heartbeat", Heartbeat).flat = True
            status = self.query_one("#run-status", RunStatus)
            status.message = message
        self.toast(message, "error")

    def toast(self, message: str, severity: str = "information") -> None:
        self.notify(message, severity=severity, markup=False)  # type: ignore[arg-type]

    # ---------------------------------------------------------- views ---

    def _show(self, view: str) -> None:
        self.query_one("#body", ContentSwitcher).current = view

    def open_report(self, report: dict[str, Any]) -> None:
        self.report = report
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
        detail = self.query_one("#detail", Static)
        issues = (self.report or {}).get("issues") or []
        if index is None or index >= len(issues):
            detail.update(Text("No issues at this filter.", self.palette["foreground-muted"]))
            return
        issue = issues[index]
        p = self.palette
        text = Text()
        text.append(one_line(issue.get("title", ""), 200) + "\n", f"bold {p['foreground']}")
        for heading, value in td.issue_detail(issue):
            text.append(f"{heading:<9}", f"bold {p['primary']}")
            text.append(value + "\n")
        detail.update(text)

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

        runs: list[dict[str, Any]] = self.service().store.runs(RepoRef.parse(repo).html_url)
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
        listed: list[dict[str, Any]] = self.service().list_reports()
        return listed

    def _show_recent(self, entries: list[dict[str, Any]]) -> None:
        options = self.query_one("#recent", OptionList)
        options.clear_options()
        names = []
        for entry in entries[:8]:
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

        def work() -> dict[str, Any] | None:
            return self.service().latest_report(name)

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
            self.query_one("#run-status", RunStatus).message = "Cancelling (at the next step)"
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
    DrRepoApp(config, theme=theme).run()
    return 0
