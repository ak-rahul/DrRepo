"""The terminal UI, driven headless through Textual's pilot with a fake service."""

import asyncio
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from rich.text import Text
from textual.app import App
from textual.geometry import Region
from textual.widgets import Input, OptionList, RichLog, Static

from drrepo.config import Config
from drrepo.errors import CloneFailedError
from drrepo.interfaces import tui
from drrepo.interfaces.tui import DrRepoApp, IssueTable, RunCancelled

HOSTILE = "[bold red]boom[/] [link=https://evil.example]x[/link]"


def _report(name: str = "o/r") -> dict[str, Any]:
    return {
        "repository": {
            "full_name": name,
            "url": f"https://github.com/{name}",
            "commit_sha": "a" * 40,
        },
        "overall_score": 81.0,
        "issue_counts": {"critical": 0, "high": 1, "medium": 1, "low": 0},
        "category_scores": {
            "security": {"score": 70.0, "assessed": True, "investigation_depth": "lite"},
            "documentation": {"score": 92.0, "assessed": True},
        },
        "issues": [
            {
                "severity": "high",
                "category": "security",
                "title": HOSTILE,
                "file": "src/app.py",
                "line": 7,
                "source": "bandit",
                "rule_id": "B602",
                "recommendation": "Do not use shell=True.",
                "locations": [{"file": "src/app.py", "line": 7}],
            },
            {"severity": "medium", "category": "documentation", "title": "No changelog"},
        ],
        "timings": {"total_seconds": 3.0},
    }


class FakeStore:
    def __init__(self) -> None:
        self.asked: list[str] = []

    def runs(self, url: str) -> list[dict[str, Any]]:
        self.asked.append(url)
        return [{"timestamp": "2026-12-01T10:00:00", "commit_sha": "c" * 40, "overall_score": 64}]

    def recent_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        return [{"repository": "pallets/flask", "overall_score": 77.0}]

    def latest_report(self, url: str) -> dict[str, Any] | None:
        return _report("pallets/flask") if url == "https://github.com/pallets/flask" else None


class FakeService:
    def __init__(self, *, fail: BaseException | None = None, gate: threading.Event | None = None):
        self.fail = fail
        self.gate = gate
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.store = FakeStore()

    def analyze(self, repo: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("analyze", {"repo": repo, **kwargs}))
        progress = kwargs["progress"]
        progress("Cloning o/r")
        if self.gate is not None:
            # Held until the test opens the gate (a cancel raises from `progress`).
            # A cap of 2 s let a slow CI runner see the run finish before it looked;
            # this one only keeps a broken test from hanging the suite.
            deadline = time.monotonic() + 60
            while not self.gate.wait(0.01) and time.monotonic() < deadline:
                progress("still working")
        progress("Synthesizing report")
        if self.fail:
            raise self.fail
        return _report(repo)

    def compare(self, repo, base, head, **kwargs):
        self.calls.append(("compare", {"repo": repo, "base": base, "head": head}))
        return {
            "repository": {"full_name": repo},
            "base": {"commit_sha": "1" * 40, "overall_score": 60},
            "head": {"commit_sha": "2" * 40, "overall_score": 70},
            "category_deltas": {"security": {"base": 50, "head": 60, "delta": 10.0}},
            "new_issues": [{"severity": "high", "title": HOSTILE, "file": "x.py"}],
            "worsened_issues": [],
            "fixed_issues": [{"severity": "low", "title": "gone"}],
        }


def _app(service: FakeService, **kwargs: Any) -> DrRepoApp:
    return DrRepoApp(
        Config(),
        service_factory=lambda _config: service,  # type: ignore[arg-type,return-value]
        store_factory=lambda _config: service.store,  # type: ignore[arg-type,return-value]
        **kwargs,
    )


async def _until(pilot, condition, timeout: float = 20.0) -> None:
    # Generous: on a loaded machine a background thread (an export, a fake
    # run) can take seconds. A condition that holds returns at once.
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await pilot.pause(0.02)


async def _submit(pilot, app: DrRepoApp, text: str) -> None:
    prompt = app.query_one("#prompt", Input)
    prompt.focus()
    prompt.value = text
    await pilot.press("enter")
    # The handler clears the prompt, then runs the command in the same call:
    # once it is empty the command has run (a loaded machine delays the key).
    await _until(pilot, lambda: prompt.value != text or not text)
    await pilot.pause()


def _current(app: DrRepoApp) -> str | None:
    return app.query_one("#body").current  # type: ignore[attr-defined,no-any-return]


def _run(coro) -> None:
    asyncio.run(coro)


def test_start_screen_tips_fit_one_line_in_120_columns():
    app = _app(FakeService())
    tips = app._tips()
    assert len(tips.plain) <= 116  # 120 columns less the screen's padding
    assert tips.plain == tips.plain.rstrip()  # no trailing gap pulling it off centre


def test_start_screen_lists_recent_reports():
    async def scenario():
        app = _app(FakeService())
        async with app.run_test(size=(120, 40)) as pilot:
            recent = app.query_one("#recent", OptionList)
            await _until(pilot, lambda: recent.option_count == 1 and "pallets/flask" in app.recent)
            assert _current(app) == "home"
            assert app.focused is app.query_one("#prompt", Input)

    _run(scenario())


def test_audit_from_a_pasted_url_opens_the_report():
    async def scenario():
        service = FakeService()
        app = _app(service)
        async with app.run_test(size=(140, 45)) as pilot:
            await _submit(pilot, app, "https://github.com/o/r")
            await _until(pilot, lambda: app.report is not None and not app.running)
            assert _current(app) == "report"
            name, kwargs = service.calls[0]
            assert name == "analyze" and kwargs["repo"] == "o/r" and kwargs["llm"] is True
            table = app.query_one("#issues", IssueTable)
            assert table.row_count == 2
            title = table.get_row_at(0)[2]
            assert isinstance(title, Text) and title.plain.startswith(HOSTILE)  # not markup
            # Filtering by severity from the table.
            table.focus()
            await pilot.press("3")
            assert table.row_count == 1
            await pilot.press("0")
            assert table.row_count == 2
            assert "o/r" in app.recent

    _run(scenario())


def test_quick_and_shallow_flags_reach_the_service():
    async def scenario():
        service = FakeService()
        app = _app(service)
        async with app.run_test() as pilot:
            await _submit(pilot, app, "/quick o/r --ref v1")
            await _until(pilot, lambda: len(service.calls) == 1 and not app.running)
            await _submit(pilot, app, "/audit o/r --shallow")
            await _until(pilot, lambda: len(service.calls) == 2 and not app.running)
        quick, shallow = service.calls[0][1], service.calls[1][1]
        assert (quick["llm"], quick["ref"], quick["deep"]) == (False, "v1", None)
        assert (shallow["llm"], shallow["deep"]) == (True, False)

    _run(scenario())


def test_failed_run_flatlines_and_says_why():
    async def scenario():
        app = _app(FakeService(fail=CloneFailedError("o/r could not be analyzed: not found")))
        async with app.run_test() as pilot:
            await _submit(pilot, app, "o/r")
            await _until(pilot, lambda: not app.running and app.query_one("#heartbeat").flat)
            assert app.report is None
            assert "could not be analyzed" in app.query_one("#run-status").message

    _run(scenario())


def test_escape_cancels_a_run_at_its_next_step():
    async def scenario():
        gate = threading.Event()
        app = _app(FakeService(gate=gate))
        async with app.run_test() as pilot:
            await _submit(pilot, app, "o/r")
            await _until(pilot, lambda: app.running)
            await pilot.press("escape")
            await _until(pilot, lambda: not app.running)
            gate.set()
            assert app.report is None
            assert app.query_one("#run-status").message == "Cancelled."

    _run(scenario())


def test_escape_hides_the_keys_help_panel():
    async def scenario():
        app = _app(FakeService())
        async with app.run_test() as pilot:
            app.action_show_help_panel()
            await _until(pilot, lambda: bool(app.screen.query("HelpPanel")))
            await pilot.press("escape")
            await _until(pilot, lambda: not app.screen.query("HelpPanel"))

    _run(scenario())


def test_progress_raises_once_cancelled():
    app = _app(FakeService())
    app._cancel.set()
    with pytest.raises(RunCancelled):
        app._progress("anything")


def test_diff_history_help_render_as_plain_text():
    async def scenario():
        service = FakeService()
        app = _app(service)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, app, "/diff o/r v1 v2")
            await _until(pilot, lambda: _current(app) == "text" and not app.running)
            log = app.query_one("#text", RichLog)
            # RichLog renders a write once it knows its size: wait for the lines.
            await _until(pilot, lambda: any(HOSTILE in line.text for line in log.lines))
            await _submit(pilot, app, "/history o/r")
            await _until(pilot, lambda: service.store.asked == ["https://github.com/o/r"])
            await _until(pilot, lambda: log.border_title == "history: o/r")
            await _submit(pilot, app, "/help")
            assert log.border_title == "help"

    _run(scenario())


def test_reopen_a_recent_report():
    async def scenario():
        app = _app(FakeService())
        async with app.run_test(size=(120, 40)) as pilot:
            recent = app.query_one("#recent", OptionList)
            await _until(pilot, lambda: recent.option_count == 1)
            recent.focus()
            recent.highlighted = 0
            await _until(pilot, lambda: app.focused is recent)
            await pilot.press("enter")
            await _until(pilot, lambda: app.report is not None)
            assert app.report["repository"]["full_name"] == "pallets/flask"

    _run(scenario())


def test_a_long_recent_name_keeps_its_full_id():
    long = "/home/someone/projects/client-work/" + "a-fairly-long-repository-name" * 3

    async def scenario():
        service = FakeService()
        service.store.recent_reports = lambda limit=20: [{"repository": long}]  # type: ignore[method-assign]
        app = _app(service)
        async with app.run_test(size=(120, 40)) as pilot:
            recent = app.query_one("#recent", OptionList)
            await _until(pilot, lambda: recent.option_count == 1 and long in app.recent)
            assert recent.get_option_at_index(0).id == long

    _run(scenario())


def test_themes_switch_and_unknown_theme_falls_back():
    async def scenario():
        app = _app(FakeService(), theme="no-such-theme")
        async with app.run_test() as pilot:
            assert app.theme == "phosphor"
            await _submit(pilot, app, "/theme synthwave")
            assert app.theme == "synthwave"
            assert app.palette["primary"].lower() == "#ff2bd6"
            await pilot.press("ctrl+t")
            assert app.theme == "ice"

    _run(scenario())


def test_export_writes_the_open_report(tmp_path, monkeypatch):
    monkeypatch.setattr(tui.paths, "reports_dir", lambda data_dir="": tmp_path)

    async def scenario():
        app = _app(FakeService())
        async with app.run_test() as pilot:
            await _submit(pilot, app, "/export")  # nothing open yet: a warning, no file
            await _submit(pilot, app, "o/r")
            await _until(pilot, lambda: app.report is not None)
            await _submit(pilot, app, "/export html,md")
            await _until(pilot, lambda: len(list(tmp_path.iterdir())) == 2)

    _run(scenario())
    assert sorted(p.suffix for p in tmp_path.iterdir()) == [".html", ".md"]


def test_open_shows_a_drrepo_folder(tmp_path, monkeypatch):
    opened: list[Path] = []
    monkeypatch.setattr(tui.paths, "open_folder", lambda path: opened.append(path) or True)

    async def scenario():
        app = _app(FakeService())
        async with app.run_test() as pilot:
            await _submit(pilot, app, "/open")
            await _submit(pilot, app, "/open logs")
            await _until(pilot, lambda: len(opened) == 2)

    _run(scenario())
    assert opened == [tui.paths.reports_dir(), tui.paths.log_file().parent]


def test_quit_during_a_run_needs_a_second_press():
    async def scenario():
        gate = threading.Event()
        app = _app(FakeService(gate=gate))
        async with app.run_test() as pilot:
            await _submit(pilot, app, "o/r")
            await _until(pilot, lambda: app.running)
            await pilot.press("ctrl+q")
            assert app.is_running
            await pilot.press("ctrl+q")
            gate.set()

    _run(scenario())


def test_topbar_says_when_there_is_no_llm():
    async def scenario():
        app = _app(FakeService())
        async with app.run_test():
            text = str(app.query_one("#topbar", Static).render())
            assert "deterministic" in text
            assert "_API_KEY not set" in text  # names the missing key

    _run(scenario())


def test_start_screen_does_not_build_the_service_until_typing():
    built: list[Config] = []
    service = FakeService()

    def factory(config: Config) -> FakeService:
        built.append(config)
        return service

    async def scenario():
        app = DrRepoApp(
            Config(),
            service_factory=factory,  # type: ignore[arg-type]
            store_factory=lambda _config: service.store,  # type: ignore[arg-type,return-value]
        )
        async with app.run_test(size=(120, 40)) as pilot:
            recent = app.query_one("#recent", OptionList)
            await _until(pilot, lambda: recent.option_count == 1)
            assert built == []  # the recent list came from the store
            await pilot.press("o")  # the first keystroke warms the service
            await _until(pilot, lambda: len(built) == 1)

    _run(scenario())


def test_without_animations_every_widget_shows_its_final_frame():
    async def scenario():
        app = _app(FakeService())
        app.animation_level = "none"
        async with app.run_test(size=(140, 45)) as pilot:
            splash = app.query_one("#splash")
            assert "agentic health check" in splash.plain()  # typed in full
            await _submit(pilot, app, "o/r")
            await _until(pilot, lambda: app.report is not None)
            score = app.query_one("#score")
            frame = score.frame
            await pilot.pause(0.2)
            assert score.frame == frame  # not ticking
            assert "81.0/100" in score.plain() and "HEALTHY" in score.plain()

    _run(scenario())


def test_a_report_from_this_session_reopens_without_a_read():
    async def scenario():
        service = FakeService()
        app = _app(service)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, app, "o/r")
            await _until(pilot, lambda: app.report is not None)
            recent = app.query_one("#recent", OptionList)
            await _until(pilot, lambda: recent.option_count == 2)
            assert recent.get_option_at_index(0).id == "o/r"  # newest first
            app.report = None
            app.action_home()
            recent.focus()
            recent.highlighted = 0
            await _until(pilot, lambda: app.focused is recent)
            await pilot.press("enter")
            await _until(pilot, lambda: app.report is not None)
            assert app.report["repository"]["full_name"] == "o/r"

    _run(scenario())


def test_theme_change_drops_cached_colours():
    async def scenario():
        app = _app(FakeService())
        async with app.run_test() as pilot:
            before = app.blend(("background", "primary"), 4)
            await _submit(pilot, app, "/theme amber")
            assert app.blend(("background", "primary"), 4) != before
            assert app.blend(("background", "primary"), 4)[-1] == app.palette["primary"].lower()

    _run(scenario())


def test_quitting_mid_run_waits_for_the_run_to_clean_up():
    gate = threading.Event()
    app = _app(FakeService(gate=gate))

    async def scenario():
        async with app.run_test() as pilot:
            await _submit(pilot, app, "o/r")
            await _until(pilot, lambda: app.running)
            await pilot.press("ctrl+q")
            await pilot.press("ctrl+q")

    _run(scenario())
    # The run stops at its next progress step (the pipeline's `finally` then
    # removes the clone) instead of dying with the interpreter.
    assert app.wait_for_run(5)
    gate.set()


def test_session_keeps_only_the_newest_reports():
    from drrepo.interfaces.tui import SESSION_REPORTS

    async def scenario():
        app = _app(FakeService())
        async with app.run_test():
            for i in range(SESSION_REPORTS + 3):
                app.open_report(_report(f"o/r{i}"))
            assert len(app._session) == SESSION_REPORTS
            assert next(iter(app._session)) == f"o/r{SESSION_REPORTS + 2}"

    _run(scenario())


class _Ticker(tui.FxWidget):
    """Draws its frame number on row 1 and nothing else."""

    FPS = 10

    def draw(self):
        from drrepo.interfaces import tui_fx as fx

        canvas = fx.Canvas(self.size.width, self.size.height)
        canvas.write(3, 1, str(self.frame), "")
        return canvas


class _TickerApp(App[None]):
    def compose(self):
        yield _Ticker()


def test_changed_finds_the_first_and_last_differing_column():
    row = [(c, "") for c in "abcdef"]
    assert tui._changed(row, [(c, "") for c in "abXdeY"]) == (2, 5)
    assert tui._changed(row, [(c, "") for c in "Xbcdef"]) == (0, 0)


def test_a_tick_repaints_only_the_spans_that_changed(monkeypatch):
    from textual.widget import Widget

    async def scenario():
        app = _TickerApp()
        app.animation_level = "none"  # no timer: ticks are driven by hand
        async with app.run_test(size=(40, 6)) as pilot:
            ticker = app.query_one(_Ticker)
            await pilot.pause()
            ticker.frame = 5
            ticker.refresh()
            ticker.lines()
            painted = []
            real = Widget.refresh
            monkeypatch.setattr(
                Widget, "refresh", lambda self, *r, **k: painted.append(r) or real(self, *r, **k)
            )
            ticker.frame = 9
            ticker._advance()
            assert painted == [(Region(3, 1, 1, 1),)]  # "5" became "9": one cell
            assert "9" in ticker.plain()
            painted.clear()
            ticker._advance()  # nothing moved: nothing sent
            assert painted == []

    _run(scenario())


def test_frames_follow_the_clock_not_the_tick_count(monkeypatch):
    async def scenario():
        app = _TickerApp()
        app.animation_level = "none"
        async with app.run_test(size=(40, 6)) as pilot:
            ticker = app.query_one(_Ticker)
            await pilot.pause()
            now = [100.0]
            monkeypatch.setattr(tui.time, "monotonic", lambda: now[0])
            ticker.frame = 0
            ticker._tick()  # the first tick counts as one frame
            assert ticker.frame == 1
            now[0] += 0.35  # a slow terminal held the loop for three and a half frames
            ticker._tick()
            assert ticker.frame == 4  # the half frame is kept for the next tick
            now[0] += 60  # never more than half a second at once
            ticker._tick()
            assert ticker.frame == 4 + ticker.FPS // 2

    _run(scenario())


def _rich_report(name: str = "o/r") -> dict[str, Any]:
    """A report with everything the report views read, hostile text included."""
    report = _report(name)
    report["dependencies"] = [
        {
            "ecosystem": "PyPI",
            "name": HOSTILE,
            "version": "1.0",
            "scope": "runtime",
            "license": "MIT",
            "vulnerabilities": ["GHSA-1"],
        },
        {"ecosystem": "PyPI", "name": "jinja2", "version": "3.1", "scope": "dev"},
    ]
    report["category_scores"]["security"]["investigation_trace"] = [
        {"tool": "read_file", "tool_input": {"path": "src/app.py"}, "observation": HOSTILE}
    ]
    report["issues"].append(
        {
            "severity": "low",
            "category": "security",
            "title": "Token in a test fixture",
            "file": "src/app.py",
            "line": 2,
            "source": "investigator:security",
            "rule_id": "agent-finding",
        }
    )
    report["investigation_plan"] = {"security": {"depth": "lite", "rationale": HOSTILE}}
    report["llm_usage"] = {"used_tokens": 1200, "max_tokens": 50000, "by_label": {"plan": 1200}}
    report["collector_status"] = {"bandit": {"status": "ok", "detail": HOSTILE}}
    return report


def _text(app: DrRepoApp) -> str:
    return "\n".join(line.text for line in app.query_one("#text", RichLog).lines)


def test_report_views_show_hostile_text_as_plain_text():
    async def scenario():
        app = _app(FakeService())
        async with app.run_test(size=(160, 45)) as pilot:
            await _submit(pilot, app, "/deps")  # no report open: a warning, no crash
            assert _current(app) == "home"
            app.open_report(_rich_report())
            for command, expected in (
                ("/deps", "with advisories"),
                ("/deps vulnerable", "GHSA-1"),
                ("/trace security", "read_file"),
                ("/details", "Lead Investigator"),
            ):
                await _submit(pilot, app, command)
                await _until(pilot, lambda e=expected: e in _text(app) and "boom" in _text(app))
                assert "[bold" in _text(app)  # the markup shows as literal text
            await _submit(pilot, app, "/deps vulnerable")
            await _until(pilot, lambda: "GHSA-1" in _text(app))
            assert "jinja2" not in _text(app)  # only packages with advisories
            await _submit(pilot, app, "/trace nonsense")
            assert "nonsense" not in app.query_one("#text", RichLog).border_title

    _run(scenario())


def test_find_filters_the_issue_table_and_clears():
    async def scenario():
        app = _app(FakeService())
        async with app.run_test(size=(160, 45)) as pilot:
            app.open_report(_rich_report())
            table = app.query_one("#issues", IssueTable)
            assert table.row_count == 3
            await _submit(pilot, app, "/find changelog")
            await _until(pilot, lambda: table.row_count == 1)
            assert "changelog" in table.border_title
            await pilot.press("escape")
            await _submit(pilot, app, "/find")
            await _until(pilot, lambda: table.row_count == 3)
            table.focus()
            await pilot.press("f")
            assert app.query_one("#prompt", Input).value == "/find "

    _run(scenario())


def test_an_agent_findings_detail_lists_what_the_agent_read():
    async def scenario():
        app = _app(FakeService())
        async with app.run_test(size=(160, 45)) as pilot:
            app.open_report(_rich_report())
            await _submit(pilot, app, "/find fixture")

            def detail() -> str:
                return str(app.query_one("#detail", Static).render())

            await _until(pilot, lambda: "read_file path=src/app.py" in detail())
            assert "Read" in detail()

    _run(scenario())


def test_suppress_writes_the_selected_issue_to_the_suppressions_file(tmp_path):
    path = tmp_path / "suppressions.toml"

    async def scenario():
        service = FakeService()
        app = DrRepoApp(
            Config(suppressions_file=str(path)),
            service_factory=lambda _c: service,  # type: ignore[arg-type,return-value]
            store_factory=lambda _c: service.store,  # type: ignore[arg-type,return-value]
        )
        async with app.run_test(size=(160, 45)) as pilot:
            await _submit(pilot, app, "/suppress not ours")  # no report: a warning
            app.open_report(_rich_report())
            await _submit(pilot, app, "/suppress")  # a reason is required
            assert not path.exists()
            await _submit(pilot, app, "/suppress shell=True on a constant command")
            await _until(pilot, path.exists)

    _run(scenario())
    from drrepo.report.suppressions import load_file

    [entry] = load_file(path)
    assert entry.rule == "bandit/B602" and "constant command" in entry.reason
    assert entry.expires is not None


def test_compare_reuses_the_latest_reports_unless_fresh():
    async def scenario():
        service = FakeService()
        app = _app(service)
        async with app.run_test(size=(160, 45)) as pilot:
            app.open_report(_rich_report("o/r"))  # this session's report of o/r
            await _submit(pilot, app, "/compare o/r pallets/flask")
            await _until(pilot, lambda: _current(app) == "text" and not app.running)
            await _until(pilot, lambda: "Shared dependencies" in _text(app))
            assert service.calls == []  # both reused: the session's and the store's
            assert "pallets/flask" in app.query_one("#text", RichLog).border_title
            await _submit(pilot, app, "/compare o/r pallets/flask --fresh")
            await _until(pilot, lambda: len(service.calls) == 2 and not app.running)
            assert [c[1]["repo"] for c in service.calls] == ["o/r", "pallets/flask"]

    _run(scenario())


def test_a_failed_side_task_during_a_run_does_not_fail_the_run():
    gate = threading.Event()

    async def scenario():
        app = _app(FakeService(gate=gate))
        async with app.run_test() as pilot:
            await _submit(pilot, app, "o/r")
            await _until(pilot, lambda: app.running)

            def boom() -> None:
                raise OSError("disk gone")

            app._background(boom, lambda _r: None)
            await pilot.pause(0.2)
            assert app.running and not app.run_failed
            gate.set()
            await _until(pilot, lambda: app.report is not None)

    _run(scenario())


OPENROUTER_KEY = "sk-or-v1-" + "3f9a1c7e" * 8


def test_key_prompt_hides_the_key_saves_it_and_switches_provider(tmp_path, monkeypatch):
    checked = []

    def fake_check(config, target):
        checked.append((target, config.openrouter_api_key))
        return True, "up"

    monkeypatch.setattr("drrepo.interfaces.health.check_key", fake_check)
    env = tmp_path / ".env"

    async def scenario():
        service = FakeService()
        app = _app(service, env_file=str(env))
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, app, "/key openrouter")
            prompt = app.query_one("#prompt", Input)
            assert prompt.password and app._pending_key == "openrouter"
            await _submit(pilot, app, OPENROUTER_KEY)
            await _until(pilot, lambda: bool(checked))
            assert not prompt.password and prompt.placeholder == tui.PROMPT_PLACEHOLDER
            assert app.config.openrouter_api_key == OPENROUTER_KEY
            log = app.query_one("#text", RichLog)
            await _until(pilot, lambda: any("sk-o...1c7e" in line.text for line in log.lines))
            assert not any(OPENROUTER_KEY in line.text for line in log.lines)

            await _submit(pilot, app, "/provider openrouter anthropic/claude-sonnet-4.5")
            assert app.config.model_provider == "openrouter"
            assert app.config.model_for() == "anthropic/claude-sonnet-4.5"
            assert "openrouter" in str(app.query_one("#topbar", Static).render())

            await _submit(pilot, app, "/key groq")
            await pilot.press("escape")
            assert app._pending_key is None and not prompt.password

            await _submit(pilot, app, "/key groq")
            await _submit(pilot, app, "not a key with spaces")
            assert app.config.groq_api_key == ""

    _run(scenario())
    text = env.with_name(".env.local").read_text(encoding="utf-8")
    assert f"OPENROUTER_API_KEY='{OPENROUTER_KEY}'" in text
    assert "MODEL_PROVIDER='openrouter'" in text and "GROQ_API_KEY" not in text
    assert checked == [("openrouter", OPENROUTER_KEY)]


def test_set_keys_asks_for_several_in_turn_and_unset_keys_removes_them(tmp_path, monkeypatch):
    monkeypatch.setattr("drrepo.interfaces.health.check_key", lambda config, target: (True, "up"))
    env = tmp_path / ".env"
    local = env.with_name(".env.local")
    groq_key = "gsk_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7d"

    async def scenario():
        app = _app(FakeService(), env_file=str(env))
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, app, "/set-keys groq openai openrouter")
            prompt = app.query_one("#prompt", Input)
            assert app._pending_key == "groq" and "1 of 3" in prompt.placeholder
            await _submit(pilot, app, groq_key)
            assert app._pending_key == "openai" and "2 of 3" in prompt.placeholder
            await _submit(pilot, app, "")  # skipped
            assert app._pending_key == "openrouter" and prompt.password
            await _submit(pilot, app, OPENROUTER_KEY)
            assert app._pending_key is None and not prompt.password
            assert app.config.groq_api_key == groq_key
            assert app.config.openrouter_api_key == OPENROUTER_KEY
            assert app.config.openai_api_key == ""

            await _submit(pilot, app, "/unset-keys groq --session")
            assert app.config.groq_api_key == ""
            assert "GROQ_API_KEY" in local.read_text(encoding="utf-8")  # files untouched

            await _submit(pilot, app, "/unset-keys all")
            assert app.config.openrouter_api_key == ""
            assert "deterministic" in str(app.query_one("#topbar", Static).render())

            await _submit(pilot, app, "/set-keys all")
            await pilot.press("escape")  # cancels the rest
            assert app._pending_key is None and not app._key_queue

    _run(scenario())
    text = local.read_text(encoding="utf-8")
    assert "GROQ_API_KEY" not in text and "OPENROUTER_API_KEY" not in text


def test_set_keys_and_unset_keys_without_names_pick_from_a_list(tmp_path, monkeypatch):
    monkeypatch.setattr("drrepo.interfaces.health.check_key", lambda config, target: (True, "up"))
    env = tmp_path / ".env"
    local = env.with_name(".env.local")
    local.write_text(f"OPENROUTER_API_KEY={OPENROUTER_KEY}\n", encoding="utf-8")

    async def scenario():
        app = _app(FakeService(), env_file=str(env))
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, app, "/set-keys")
            assert isinstance(app.screen, tui.KeyPicker)
            await pilot.press("enter")  # nothing picked yet: stays open
            assert isinstance(app.screen, tui.KeyPicker)
            await pilot.press("space", "down", "down", "space", "enter")  # groq, anthropic
            await pilot.pause()
            assert not isinstance(app.screen, tui.KeyPicker)
            assert app._pending_key == "groq" and app._key_queue == ["anthropic"]
            await pilot.press("escape")  # cancels the prompts
            assert app._pending_key is None

            await _submit(pilot, app, "/unset-keys")
            await pilot.press("escape")  # cancelled: nothing removed
            await pilot.pause()
            assert not isinstance(app.screen, tui.KeyPicker)

            app.config = Config(openrouter_api_key=OPENROUTER_KEY)
            await _submit(pilot, app, "/unset-keys")
            await pilot.press("a", "enter")  # all
            await pilot.pause()
            assert app.config.openrouter_api_key == ""

    _run(scenario())
    assert "OPENROUTER_API_KEY" not in local.read_text(encoding="utf-8")


def test_key_commands_need_an_env_file():
    async def scenario():
        app = _app(FakeService(), env_file="")
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, app, "/key groq")
            assert app._pending_key is None
            await _submit(pilot, app, "/unset-keys groq")
            await _submit(pilot, app, "/keys")
            assert _current(app) == "text"

    _run(scenario())


def test_session_only_provider_key_and_fallback_are_never_saved(tmp_path, monkeypatch):
    monkeypatch.setattr("drrepo.interfaces.health.check_key", lambda config, target: (True, "up"))
    env = tmp_path / ".env"
    local = env.with_name(".env.local")

    async def scenario():
        app = _app(FakeService(), env_file=str(env))
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, app, "/key openrouter --session")
            assert app._pending_key == "openrouter" and app._pending_session
            await _submit(pilot, app, OPENROUTER_KEY)
            assert app.config.openrouter_api_key == OPENROUTER_KEY
            await _submit(pilot, app, "/provider openrouter a/b --session")
            assert app.config.model_provider == "openrouter" and app.config.model_for() == "a/b"
            assert "(session)" in str(app.query_one("#topbar", Static).render())
            await _submit(pilot, app, "/fallback groq --session")
            assert app.config.fallback_provider == "groq"
            assert not local.exists()  # nothing written

            await _submit(pilot, app, "/session")
            log = app.query_one("#text", RichLog)
            await _until(
                pilot, lambda: any("MODEL_PROVIDER=openrouter" in line.text for line in log.lines)
            )
            assert not any(OPENROUTER_KEY in line.text for line in log.lines)  # masked

            await _submit(pilot, app, "/session reset")
            assert app.config == app._saved_config and app.config.openrouter_api_key == ""
            assert app.config.model_provider == "groq" and app.config.fallback_provider == ""
            assert "(session)" not in str(app.query_one("#topbar", Static).render())

    _run(scenario())
    assert not local.exists()


def test_a_saved_provider_survives_session_reset_and_brings_its_defaults(tmp_path):
    from drrepo.config import provider_default

    env = tmp_path / ".env"

    async def scenario():
        # Started on Anthropic (defaults as from_env would give them).
        start = Config().with_provider("anthropic")
        app = DrRepoApp(
            start,
            service_factory=lambda _c: FakeService(),  # type: ignore[arg-type,return-value]
            store_factory=lambda _c: FakeStore(),  # type: ignore[arg-type,return-value]
            env_file=str(env),
            sources={"model_provider": "environment"},
        )
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, app, "/provider groq")
            limit = provider_default("groq", "llm_daily_token_limit")
            assert app.config.model_provider == "groq"
            assert app._saved_config.model_provider == "groq"
            await _submit(pilot, app, "/provider openai --session")
            await _submit(pilot, app, "/session reset")
            assert app.config.model_provider == "groq"  # the saved choice stays
            assert app.config.llm_daily_token_limit == limit
            await _submit(pilot, app, "/fallback off")
            assert app.config.fallback_provider == ""

    _run(scenario())
    text = env.with_name(".env.local").read_text(encoding="utf-8")
    assert "MODEL_PROVIDER='groq'" in text and "FALLBACK_PROVIDER=''" in text
    assert "openai" not in text


def test_a_saved_provider_change_clears_the_old_role_models_on_disk(tmp_path):
    env = tmp_path / ".env"
    env.write_text("MODEL_NAME_INVESTIGATION=llama-3.3-70b-versatile\n", encoding="utf-8")

    async def scenario():
        app = _app(FakeService(), env_file=str(env))
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, app, "/provider openrouter")
            assert app.config.model_name_investigation == ""

    _run(scenario())
    text = env.with_name(".env.local").read_text(encoding="utf-8")
    assert "MODEL_NAME_INVESTIGATION=''" in text and "MODEL_PROVIDER='openrouter'" in text


def test_text_view_titles_are_never_read_as_markup():
    """Titles carry report text (a local repository's folder path, say)."""

    async def scenario():
        app = _app(FakeService())
        async with app.run_test(size=(120, 40)) as pilot:
            for title in ("D:/src/[old] app", "x [/] y", "[bold red]z"):
                app._show_text(title, [])
                await pilot.pause()
                shown = app.query_one("#text", RichLog)._border_title
                assert shown is not None and shown.plain == title

    _run(scenario())
