import json
from unittest.mock import MagicMock

import pytest

from drrepo.config import Config
from drrepo.interfaces import cli

REPORT = {
    "repository": {"name": "demo", "full_name": "octo/demo", "url": "https://github.com/octo/demo"},
    "overall_score": 42.0,
    "issue_counts": {"critical": 0, "high": 1, "medium": 0, "low": 0},
    "category_scores": {
        "security": {
            "score": 42,
            "assessed": True,
            "investigation_depth": "deep",
            "summary": "s",
            "notes": ["n"],
            "issues": [],
            "investigation_trace": [
                {"tool": "read_file", "tool_input": {"path": "a"}, "observation": "o"}
            ],
        },
        "code_quality": {
            "score": 0,
            "assessed": False,
            "investigation_depth": "shallow",
            "summary": "s",
            "notes": [],
            "issues": [],
            "investigation_trace": [],
        },
    },
    "issues": [
        {
            "severity": "high",
            "category": "security",
            "title": "Shell",
            "file": "a.py",
            "line": None,
            "recommendation": "fix",
            "occurrences": 2,
            "description": "d",
            "source": "bandit",
            "rule_id": "B602",
            "locations": [{"file": "a.py", "line": None}],
        }
    ],
    "quick_wins": [],
    "collector_status": {"security": {"status": "ok", "detail": None}},
    "investigation_plan": {},
}


@pytest.fixture
def fake_service(monkeypatch):
    service = MagicMock()
    service.return_value.analyze.return_value = REPORT
    monkeypatch.setattr("drrepo.service.AnalysisService", service)
    monkeypatch.setattr(cli, "_load_config", lambda _e: Config(groq_api_key="k"))
    return service


def test_timing_line_names_the_slowest_stages():
    from drrepo.interfaces.cli import _timing_line

    timings = {
        "total_seconds": 41.4,
        "collectors": {"security": 29.8, "readme": 0.0},
        "categories": {"security": 120.2, "documentation": 3.0},
    }
    assert _timing_line(timings) == (
        "41s, slowest collector security 30s, slowest category security 120s"
    )
    assert _timing_line({"total_seconds": 2.0, "collectors": {}, "categories": {}}) == "2s"


def test_analyze_prints_summary_and_writes_reports(fake_service, tmp_path, capsys):
    code = cli.main(
        [
            "https://github.com/octo/demo",
            "-o",
            str(tmp_path),
            "--format",
            "json,sarif",
            "--log-file",
            "",
        ]
    )
    out = capsys.readouterr()
    assert code == 0
    assert "DrRepo report: octo/demo" in out.out and "[deep]" in out.out and "n/a" in out.out
    assert "(a.py)" in out.out  # no ":None"
    assert sorted(p.suffix for p in tmp_path.iterdir()) == [".json", ".sarif"]


def test_json_output_and_fail_under(fake_service, capsys):
    code = cli.main(
        [
            "analyze",
            "https://github.com/octo/demo",
            "--json",
            "--format",
            "",
            "--fail-under",
            "50",
            "--log-file",
            "",
        ]
    )
    assert code == cli.EXIT_FAIL_UNDER
    assert json.loads(capsys.readouterr().out)["overall_score"] == 42.0


def test_shallow_flag_propagates(fake_service):
    cli.main(
        [
            "analyze",
            "https://github.com/octo/demo",
            "--shallow",
            "--no-history",
            "--format",
            "",
            "-q",
            "--log-file",
            "",
        ]
    )
    config = fake_service.call_args.args[0]
    assert config.enable_deep_investigation is False and config.enable_score_history is False


def test_quick_makes_no_llm_calls(fake_service, capsys):
    assert cli.main(["quick", "octo/demo", "--format", "", "-q", "--log-file", ""]) == cli.EXIT_OK
    assert fake_service.return_value.analyze.call_args.kwargs["llm"] is False
    assert "running without an LLM" not in capsys.readouterr().err


def test_bad_format_and_bad_url(fake_service, capsys):
    assert (
        cli.main(["analyze", "https://github.com/a/b", "--format", "pdf", "--log-file", ""])
        == cli.EXIT_USAGE
    )
    fake_service.return_value.analyze.side_effect = ValueError("Only GitHub")
    assert (
        cli.main(["analyze", "https://x.com/a/b", "--format", "", "--log-file", ""])
        == cli.EXIT_USAGE
    )
    assert "Only GitHub" in capsys.readouterr().err


def test_configuration_error_exit_code(monkeypatch, capsys):
    from drrepo.errors import ConfigurationError

    def bad(_e):
        raise ConfigurationError("MODEL_PROVIDER='x' is not supported")

    monkeypatch.setattr(cli, "_load_config", bad)
    assert cli.main(["health"]) == cli.EXIT_USAGE
    assert "not supported" in capsys.readouterr().err


def test_health_command(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_load_config", lambda _e: Config())
    monkeypatch.setattr(
        "drrepo.interfaces.health.check_all",
        lambda _c: {
            "status": "degraded",
            "version": "x",
            "components": {
                "github_api": {"status": "degraded", "latency_ms": 5, "detail": "unauthenticated"}
            },
        },
    )
    assert cli.main(["health"]) == 0
    assert "github_api" in capsys.readouterr().out


def test_doctor_offline(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_load_config", lambda _e: Config(groq_api_key="k", github_token="t"))
    code = cli.main(["doctor", "--offline"])
    out = capsys.readouterr().out
    assert "[ OK ] Python" in out and "configuration" in out
    assert code in (0, 1)  # depends on whether git is installed on the test host


def test_version(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out.startswith("drrepo ")


def test_doctor_reports_missing_semgrep_with_install_hint(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_load_config", lambda _e: Config())
    monkeypatch.setattr(
        "drrepo.recon.scanners.find_executable",
        lambda name: None if name == "semgrep" else f"/bin/{name}",
    )
    cli.main(["doctor", "--offline"])
    out = capsys.readouterr().out
    assert "[WARN] semgrep" in out and "uv tool install semgrep" in out


def test_unexpected_error_and_interrupt_exit_codes(monkeypatch, capsys):
    def boom(_e):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(cli, "_load_config", boom)
    assert cli.main(["health"]) == cli.EXIT_ERROR
    assert "RuntimeError: kaboom" in capsys.readouterr().err

    def interrupt(_e):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_load_config", interrupt)
    assert cli.main(["health"]) == 130


def test_baseline_writes_suppressions_and_refuses_to_overwrite(monkeypatch, tmp_path, capsys):
    report = {
        "issues": [
            {
                "title": "Shell",
                "category": "security",
                "source": "bandit",
                "rule_id": "B605",
                "file": "a.py",
                "line": 1,
            },
        ]
    }

    class Service:
        def __init__(self, config):
            assert config.enable_deep_investigation is False

        def analyze(self, url, **kwargs):
            assert kwargs["suppressions"] == []  # a baseline sees every current finding
            return report

    monkeypatch.setattr("drrepo.service.AnalysisService", Service)
    monkeypatch.setattr(cli, "_load_config", lambda _e: Config())
    out = tmp_path / ".drrepo.toml"
    argv = ["baseline", "https://github.com/o/r", "-o", str(out), "--log-file", ""]
    assert cli.main(argv) == cli.EXIT_OK
    assert 'rule = "bandit/B605"' in out.read_text(encoding="utf-8")
    assert cli.main(argv) == cli.EXIT_USAGE  # exists, no --force
    assert "--force" in capsys.readouterr().err


def test_analyze_reports_a_bad_suppressions_file_as_usage_error(monkeypatch, tmp_path, capsys):
    bad = tmp_path / "s.toml"
    bad.write_text("[[suppress]]\nrule = 'x'\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_load_config", lambda _e: Config())
    code = cli.main(
        ["analyze", "https://github.com/o/r", "--suppressions", str(bad), "--log-file", ""]
    )
    assert code == cli.EXIT_USAGE
    assert "reason" in capsys.readouterr().err


def test_diff_command_gates_and_writes(fake_service, tmp_path, capsys):
    from drrepo.report.diff import diff_reports

    head = dict(REPORT, overall_score=30.0)
    head["issues"] = [dict(REPORT["issues"][0], title="New", rule_id="B9", severity="critical")]
    diff = diff_reports(REPORT, head)
    diff["head_report"] = head
    fake_service.return_value.compare.return_value = diff
    args = ["diff", "https://github.com/octo/demo", "main", "b" * 40]
    code = cli.main(
        [
            *args,
            "-o",
            str(tmp_path),
            "--report-formats",
            "sarif",
            "--fail-on-new",
            "high",
            "--log-file",
            "",
        ]
    )
    assert code == cli.EXIT_FAIL_UNDER
    out, err = capsys.readouterr()
    assert "DrRepo diff: octo/demo" in out and "[critical] New (a.py)" in out
    assert "Gate: 1 new or worsened issue(s) at high severity or above" in err
    written = sorted(p.suffix for p in tmp_path.iterdir())
    assert written == [".json", ".md", ".sarif"]
    kwargs = fake_service.return_value.compare.call_args
    assert kwargs.args[1:3] == ("main", "b" * 40) and kwargs.kwargs["deep"] is False
    assert cli.main([*args, "--format", "", "--log-file", ""]) == cli.EXIT_OK
    assert cli.main([*args, "--format", "sarif", "--log-file", ""]) == cli.EXIT_USAGE


def test_quick_and_audit_are_the_analysis_commands(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "cmd_analyze", lambda args: seen.append(args) or cli.EXIT_OK)
    for argv in (
        ["quick", "https://github.com/a/b"],
        ["audit", "https://github.com/a/b"],
        ["analyze", "https://github.com/a/b", "--shallow"],
        ["https://github.com/a/b"],
    ):
        assert cli.main([*argv, "--log-file", ""]) == cli.EXIT_OK
    assert [a.shallow for a in seen] == [True, False, True, False]
    assert [getattr(a, "no_llm", False) for a in seen] == [True, False, False, False]
    assert {a.repo_url for a in seen} == {"https://github.com/a/b"}
    with pytest.raises(SystemExit):
        cli.main(["quick", "https://github.com/a/b", "--shallow"])  # quick is always shallow


def test_terminal_output_carries_no_escape_sequences(fake_service, capsys):
    report = json.loads(json.dumps(REPORT))
    report["issues"][0]["title"] = "Shell\x1b]8;;https://evil.example\x07click\x1b]8;;\x07\x1b[2J"
    report["issues"][0]["file"] = "a\x1b[31m.py\u202e"
    report["category_scores"]["security"]["notes"] = ["note\nwith newline\x07"]
    fake_service.return_value.analyze.return_value = report
    assert cli.main(["https://github.com/octo/demo", "--format", "", "--log-file", ""]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out and "\u202e" not in out
    assert "Shellclick" in out and "(a.py)" in out and "note with newline" in out


@pytest.mark.parametrize("gate", [["--fail-under", "10"], []])
def test_a_failed_clone_never_passes_the_score_gate(fake_service, capsys, gate):
    report = json.loads(json.dumps(REPORT))
    report["overall_score"] = 90.0
    report["collector_status"]["repo_clone"] = {"status": "error", "detail": "clone timed out"}
    fake_service.return_value.analyze.return_value = report
    code = cli.main(["https://github.com/octo/demo", "--format", "", "--log-file", "", *gate])
    if gate:
        assert code == cli.EXIT_ERROR
        assert "could not be cloned (clone timed out)" in capsys.readouterr().err
    else:
        assert code == cli.EXIT_OK  # without a gate, the degraded report is still printed


@pytest.mark.parametrize("command", [[], ["baseline", "--output", "b.toml"]])
def test_a_run_that_assessed_nothing_is_an_error(fake_service, capsys, tmp_path, command):
    from drrepo.errors import CloneFailedError

    fake_service.return_value.analyze.side_effect = CloneFailedError(
        "octo/demo could not be analyzed: Repository not found"
    )
    argv = [*command[:1], "https://github.com/octo/demo", *command[1:]]
    if command:
        argv[-1] = str(tmp_path / "b.toml")
    assert cli.main([*argv, "--log-file", ""]) == cli.EXIT_ERROR
    assert "error: octo/demo could not be analyzed" in capsys.readouterr().err


def test_diff_with_a_failed_clone_is_an_error(fake_service, capsys):
    from drrepo.errors import CloneFailedError

    fake_service.return_value.compare.side_effect = CloneFailedError(
        "head commit could not be analyzed: clone failed"
    )
    code = cli.main(["diff", "https://github.com/octo/demo", "main", "--log-file", ""])
    assert code == cli.EXIT_ERROR
    assert "head commit could not be analyzed" in capsys.readouterr().err


def test_doctor_checks_every_provenance_tool_and_creates_nothing(monkeypatch, capsys, tmp_path):
    from drrepo.report.provenance import TOOLS

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_load_config", lambda _e: Config())
    monkeypatch.setattr("drrepo.recon.scanners.find_executable", lambda name: f"/bin/{name}")
    cli.main(["doctor", "--offline"])
    out = capsys.readouterr().out
    for tool in TOOLS:
        assert f"] {tool}" in out, tool
    assert "store (json)" in out and "created on first use" in out
    assert not (tmp_path / "reports").exists() and not (tmp_path / "logs").exists()


def test_doctor_fails_when_container_mode_has_no_runtime(monkeypatch, capsys, tmp_path):
    from drrepo.recon import limits

    def unavailable(runtime, image):
        raise limits.SandboxUnavailable("container runtime unavailable: docker not on PATH")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_load_config", lambda _e: Config(scanner_isolation="container"))
    monkeypatch.setattr(limits, "container_runtime", unavailable)
    assert cli.main(["doctor", "--offline"]) == cli.EXIT_ERROR
    assert "[FAIL] scanner container: container runtime unavailable" in capsys.readouterr().out


@pytest.mark.parametrize(("level", "code"), [("critical", 0), ("high", 3), ("low", 3)])
def test_fail_on_gates_on_unsuppressed_severity(fake_service, capsys, level, code):
    argv = ["octo/demo", "--format", "", "-q", "--fail-on", level, "--log-file", ""]
    assert cli.main(argv) == code
    if code:
        assert "1 issue(s) at" in capsys.readouterr().err


def test_open_writes_html_and_opens_it(fake_service, tmp_path, monkeypatch):
    import webbrowser

    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda uri: opened.append(uri) or True)
    argv = ["octo/demo", "-o", str(tmp_path), "--format", "json", "-q", "--open", "--log-file", ""]
    assert cli.main(argv) == 0
    [html] = tmp_path.glob("*.html")
    assert opened == [html.resolve().as_uri()]


def test_history_prints_recorded_runs(monkeypatch, tmp_path, capsys):
    from drrepo.report.store import JsonFileStore

    store = JsonFileStore(tmp_path / "h.json")
    report = dict(REPORT, repository={**REPORT["repository"], "commit_sha": "c" * 40})
    store.record(report)
    monkeypatch.setattr(cli, "_load_config", lambda _e: Config(store_path=str(store.path)))
    assert cli.main(["history", "octo/demo"]) == 0
    out = capsys.readouterr().out
    assert "cccccccccccc" in out and "42.0" in out and "Security" in out
    assert cli.main(["history", "octo/other"]) == 0
    assert "No recorded runs for octo/other" in capsys.readouterr().out
    assert cli.main(["history", "octo/demo", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["overall_score"] == 42.0
    assert cli.main(["history", "not a repo"]) == cli.EXIT_USAGE


def test_config_shows_each_setting_and_its_source(monkeypatch, tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("LOG_LEVEL=DEBUG\nGROQ_API_KEY=gsk_secret\n", encoding="utf-8")
    for name in ("LOG_LEVEL", "GROQ_API_KEY", "MODEL_PROVIDER"):
        monkeypatch.setenv(name, "x")  # so teardown also removes what the .env file sets
        monkeypatch.delenv(name)
    monkeypatch.setenv("CLONE_TIMEOUT_SECONDS", "77")
    assert cli.main(["config", "--json", "--env-file", str(env)]) == 0
    rows = {r["setting"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows["LOG_LEVEL"] == {"setting": "LOG_LEVEL", "value": "DEBUG", "source": str(env)}
    assert rows["CLONE_TIMEOUT_SECONDS"]["source"] == "environment"
    assert rows["CLONE_TIMEOUT_SECONDS"]["value"] == 77
    assert rows["GROQ_API_KEY"]["value"] == "***"
    assert "gsk_secret" not in json.dumps(rows)
    assert rows["MAX_TOOL_CALLS_PER_INVESTIGATOR"]["source"] == "defaults.toml"
    assert rows["GH_TOKEN/GITHUB_TOKEN"]["source"] in ("not set", "environment")


def test_help_lists_exit_codes_and_hides_the_deprecated_alias(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = capsys.readouterr().out
    assert "exit codes:" in out and "--fail-on" in out
    assert "serve" not in out


@pytest.fixture
def org_batch(monkeypatch):
    from drrepo import batch

    monkeypatch.setattr(cli, "_load_config", lambda _e: Config(groq_api_key=""))
    monkeypatch.setattr(
        batch,
        "list_repositories",
        lambda owner, config, **_k: ["https://github.com/octo/demo", "https://github.com/octo/bad"],
    )
    seen = {}

    def run_batch(service, urls, **_k):
        seen["config"] = service.config
        return [batch.BatchResult(urls[0], report=REPORT), batch.BatchResult(urls[1], error="boom")]

    monkeypatch.setattr(batch, "run_batch", run_batch)
    monkeypatch.setattr("drrepo.service.AnalysisService", lambda config: MagicMock(config=config))
    return seen


def test_org_writes_reports_and_fails_on_a_partial_failure(org_batch, tmp_path, capsys):
    rules = tmp_path / "rules.toml"
    rules.write_text("", encoding="utf-8")
    argv = [
        "org", "octo", "-o", str(tmp_path), "-q", "--report-formats", "json",
        "--suppressions", str(rules), "--log-file", "",
    ]  # fmt: skip
    assert cli.main(argv) == cli.EXIT_ERROR
    assert "failed: https://github.com/octo/bad: boom" in capsys.readouterr().err
    assert len(list((tmp_path / "octo").glob("octo__demo_*.json"))) == 1
    assert org_batch["config"].suppressions_file == str(rules)


def test_org_refuses_an_owner_that_would_escape_the_output_folder(tmp_path, capsys):
    code = cli.main(["org", "../evil", "--output-dir", str(tmp_path / "out")])
    assert code == cli.EXIT_USAGE
    assert "not a GitHub user or organization" in capsys.readouterr().err
    assert not (tmp_path / "out").exists() and not (tmp_path / "evil_leaderboard.md").exists()


def test_org_rejects_a_bad_suppressions_file(org_batch, tmp_path, capsys):
    rules = tmp_path / "rules.toml"
    rules.write_text("[[suppress]]\nrule = 1\n", encoding="utf-8")
    argv = ["org", "octo", "-o", str(tmp_path), "--suppressions", str(rules), "--log-file", ""]
    assert cli.main(argv) == cli.EXIT_USAGE
    assert "config" not in org_batch


class _Tty:
    def __init__(self, tty: bool) -> None:
        self._tty = tty
        self.written = ""

    def isatty(self) -> bool:
        return self._tty

    def write(self, text: str) -> int:
        self.written += text
        return len(text)

    def flush(self) -> None:
        pass


def test_bare_drrepo_opens_the_terminal_ui_only_in_a_terminal(monkeypatch):
    from drrepo.interfaces import tui

    opened = []
    monkeypatch.setattr(
        tui,
        "run",
        lambda config, theme=None, env_file=".env", sources=None: opened.append(theme) or 0,
    )
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_load_config_and_sources", lambda _env: (Config(), {}))
    monkeypatch.setattr(cli.sys, "stdin", _Tty(True))
    out = _Tty(True)
    monkeypatch.setattr(cli.sys, "stdout", out)
    assert cli.main([]) == 0
    assert cli.main(["tui", "--theme", "amber"]) == 0
    assert opened == [None, "amber"]
    # A "starting" line shows while Textual loads, blanked before the UI opens.
    blank = cli.TUI_STARTING + "\r" + " " * len(cli.TUI_STARTING) + "\r"
    assert out.written == blank * 2

    monkeypatch.setattr(cli.sys, "stdout", _Tty(False))  # piped, or CI: no UI
    with pytest.raises(SystemExit) as exc:
        cli.main([])
    assert exc.value.code == cli.EXIT_USAGE


def test_tui_logs_to_the_file_only(monkeypatch):
    from drrepo.interfaces import tui

    seen = {}
    monkeypatch.setattr(tui, "run", lambda config, theme=None, env_file=".env", sources=None: 0)
    monkeypatch.setattr(cli, "_load_config_and_sources", lambda _env: (Config(), {}))
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: seen.update(k))
    assert cli.main(["tui", "--log-file", ""]) == 0
    assert seen["console"] is False and seen["log_file"] is None


def test_provider_and_model_flags_apply_to_this_command_only(monkeypatch, tmp_path):
    import argparse

    monkeypatch.setattr(
        Config, "from_env_with_sources", classmethod(lambda cls, env_file=None: (Config(), {}))
    )
    base = {"env_file": str(tmp_path / ".env")}
    assert cli._load_config(argparse.Namespace(**base)) == Config()
    switched = cli._load_config(argparse.Namespace(**base, provider="anthropic", model="m"))
    assert switched.model_provider == "anthropic" and switched.model_for() == "m"
    model_only = cli._load_config(argparse.Namespace(**base, provider=None, model="other"))
    assert model_only.model_provider == "groq" and model_only.model_for() == "other"
    assert not list(tmp_path.iterdir())  # nothing saved
    parsed = cli.build_parser().parse_args(["audit", "o/r", "--provider", "openrouter"])
    assert parsed.provider == "openrouter" and parsed.model is None
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["audit", "o/r", "--provider", "mistral"])


@pytest.mark.parametrize(
    "argv",
    [
        ["history", "o/r", "--limit", "0"],  # runs[-0:] would be every run
        ["audit", "o/r", "--top", "-1"],
        ["org", "octo", "--workers", "0"],
        ["baseline", "o/r", "--expires-days", "-5"],
        ["audit", "o/r", "--scan-history", "x"],
    ],
)
def test_counts_out_of_range_are_usage_errors(argv):
    with pytest.raises(SystemExit) as raised:
        cli.build_parser().parse_args(argv)
    assert raised.value.code == 2


def test_tui_sources_name_the_env_file_not_the_environment(monkeypatch, tmp_path):
    """One read: a second `from_env` would see the loaded files as real env vars."""
    import argparse

    from drrepo.interfaces import tui

    env = tmp_path / ".env"
    (tmp_path / ".env.local").write_text("GROQ_API_KEY=gsk_from_file\n")
    # Registered first, so the value load_dotenv copies in is undone at teardown.
    monkeypatch.setenv("GROQ_API_KEY", "")
    monkeypatch.delenv("GROQ_API_KEY")
    seen = {}
    monkeypatch.setattr(
        tui,
        "run",
        lambda config, theme=None, env_file=".env", sources=None: seen.update(sources) or 0,
    )
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)
    args = argparse.Namespace(env_file=str(env), theme=None, log_file="", provider=None, model=None)
    assert cli.cmd_tui(args) == 0
    assert seen["groq_api_key"].endswith(".env.local")
