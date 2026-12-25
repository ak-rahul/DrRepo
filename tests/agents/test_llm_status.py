"""The report says whether the LLM took part, and if a run went deterministic, why."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult

from drrepo.agents.llm import LLMOutcomes, LLMRuntime, TokenBudget, describe_llm_problem
from drrepo.config import Config
from drrepo.errors import BudgetExhaustedError, CircuitOpenError
from drrepo.models import RepoRef
from drrepo.pipeline import RunContext, Workflow
from drrepo.report.exporters import to_markdown
from drrepo.report.html import to_html
from drrepo.report.schema import validate
from drrepo.report.synthesis import llm_notice
from drrepo.resilience import CircuitBreaker
from tests.agents.test_agent_loop import ScriptedChatModel, _patch_pipeline, _plan

KEY_REJECTED = "Groq rejected the API key (invalid, expired or revoked)"


def http_error(status: int, message: str = "x") -> Exception:
    error = Exception(message)
    error.status_code = status  # type: ignore[attr-defined]
    return error


class ConnectError(Exception):
    """Named like httpx's, which is what a provider that can't be reached raises."""


@pytest.mark.parametrize(
    ("error", "provider", "expected"),
    [
        (http_error(401), "groq", KEY_REJECTED),
        (http_error(402), "openrouter", "OpenRouter says the account is out of credits"),
        (http_error(404), "openai", "OpenAI doesn't offer the configured model"),
        (http_error(503), "groq", "Groq had a server error (HTTP 503)"),
        (
            http_error(429, "Rate limit reached on tokens per day (TPD)"),
            "groq",
            "Groq's daily quota is used up",
        ),
        (http_error(429), "groq", "Groq rate limited the run"),
        (
            ConnectError("boom"),
            "ollama",
            "could not reach Ollama (network problem or service down)",
        ),
        (TimeoutError(), "anthropic", "Anthropic did not answer in time"),
        (
            CircuitOpenError("open"),
            "groq",
            "Groq failed repeatedly, so DrRepo stopped calling it for this run",
        ),
        (BudgetExhaustedError("spent"), "groq", "the run's LLM token budget is spent"),
        (ValueError("bad json"), "groq", "Groq's model gave a reply DrRepo could not read"),
        (RuntimeError("?"), "", "a call to the LLM provider failed (RuntimeError)"),
    ],
)
def test_problems_are_described_for_the_person_running_drrepo(error, provider, expected):
    assert describe_llm_problem(error, provider) == expected


def test_a_problem_never_quotes_the_providers_raw_message():
    error = http_error(401, "Invalid API Key for organization org_secret123")
    assert "org_secret123" not in describe_llm_problem(error, "groq")
    assert "org_secret123" not in describe_llm_problem(RuntimeError("org_secret123"), "groq")


def test_each_new_problem_is_announced_once():
    outcomes = LLMOutcomes()
    heard: list[str] = []
    outcomes.listener = heard.append
    for _ in range(3):
        outcomes.failure(http_error(401), "groq")
    outcomes.success()
    assert (outcomes.failed, outcomes.succeeded) == (3, 1)
    assert outcomes.reasons == [KEY_REJECTED]
    assert heard == [
        f"{KEY_REJECTED}. Steps that needed the LLM use the deterministic results instead."
    ]


class Client:
    def __init__(self, reply: str = "ok", error: Exception | None = None):
        self.reply, self.error = reply, error

    def invoke(self, _messages: Any) -> Any:
        if self.error is not None:
            raise self.error
        return SimpleNamespace(content=self.reply, usage_metadata={"total_tokens": 7})


def test_a_failed_call_is_recorded_with_its_reason():
    outcomes = LLMOutcomes()
    llm = LLMRuntime(client=Client(error=http_error(401)), provider="groq", outcomes=outcomes)
    with pytest.raises(Exception):
        llm.complete("system", "user")
    assert (outcomes.failed, outcomes.reasons) == (1, [KEY_REJECTED])


def test_a_call_the_fallback_serves_is_a_switch_not_a_failure():
    outcomes = LLMOutcomes()
    heard: list[str] = []
    outcomes.listener = heard.append
    budget = TokenBudget(10_000)
    backup = LLMRuntime(
        client=Client("from fallback"), budget=budget, provider="openrouter", outcomes=outcomes
    )
    llm = LLMRuntime(
        client=Client(error=http_error(401)),
        breaker=CircuitBreaker(name="a"),
        budget=budget,
        fallback=backup,
        provider="groq",
        outcomes=outcomes,
    )
    assert llm.for_role("narrative").complete("system", "user") == "from fallback"
    assert (outcomes.failed, outcomes.succeeded) == (0, 1)
    assert outcomes.reasons == [f"{KEY_REJECTED}; switched to OpenRouter"]
    assert heard == [f"{KEY_REJECTED}; switched to OpenRouter (FALLBACK_PROVIDER)."]


def _context(llm: LLMRuntime, **kwargs: Any) -> RunContext:
    return RunContext(config=Config(groq_api_key="k"), llm=llm, **kwargs)


@pytest.mark.parametrize(
    ("succeeded", "failed", "mode"),
    [(3, 0, "llm"), (2, 1, "partial"), (0, 4, "deterministic"), (0, 0, "llm")],
)
def test_the_status_says_how_the_llm_calls_went(succeeded, failed, mode):
    ctx = _context(LLMRuntime(client=Client()))
    outcomes = ctx.track_llm_outcomes()
    outcomes.succeeded, outcomes.failed = succeeded, failed
    status = ctx.llm_status()
    assert status["mode"] == mode
    assert status["calls"] == {"succeeded": succeeded, "failed": failed}


def test_without_a_client_the_status_is_off_with_its_reason():
    ctx = _context(LLMRuntime(client=None), llm_off_reason="GROQ_API_KEY not set")
    assert ctx.llm_status() == {
        "mode": "off",
        "reasons": ["GROQ_API_KEY not set"],
        "calls": {"succeeded": 0, "failed": 0},
    }
    ctx.llm_requested_off = True
    assert ctx.llm_status()["requested"] is True


class RejectedKeyChatModel(ScriptedChatModel):
    """A provider that refuses the key on every call, structured output included."""

    def with_structured_output(self, schema: Any, **_kwargs: Any) -> Any:
        return self

    def _generate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **_: Any
    ) -> ChatResult:
        raise http_error(401, "Invalid API Key")


def test_a_run_whose_key_is_rejected_says_so_and_why(tmp_path, monkeypatch):
    _patch_pipeline(tmp_path, monkeypatch)
    progress: list[str] = []
    ctx = _context(
        LLMRuntime(
            client=RejectedKeyChatModel(plan=_plan("deep")),
            budget=TokenBudget(1_000_000),
            provider="groq",
        ),
        progress=progress.append,
    )
    report = Workflow().run(RepoRef("octo", "demo"), ctx)
    validate(report)
    status = report["llm_status"]
    assert status["mode"] == "deterministic"
    assert status["reasons"] == [KEY_REJECTED]
    assert status["calls"]["succeeded"] == 0 and status["calls"]["failed"] > 0
    problems = [m for m in progress if m.startswith("LLM problem:")]
    assert problems == [
        f"LLM problem: {KEY_REJECTED}. Steps that needed the LLM use the deterministic "
        "results instead."
    ]


def test_a_working_run_reports_mode_llm(tmp_path, monkeypatch):
    _patch_pipeline(tmp_path, monkeypatch)
    ctx = _context(
        LLMRuntime(client=ScriptedChatModel(plan=_plan("shallow")), budget=TokenBudget(1_000_000))
    )
    report = Workflow().run(RepoRef("octo", "demo"), ctx)
    assert report["llm_status"]["mode"] == "llm"
    assert report["llm_status"]["calls"]["failed"] == 0
    assert llm_notice(report) is None


def test_a_missing_key_and_no_llm_reach_the_runs_context():
    workflow = MagicMock()
    workflow.run.return_value = {"category_scores": {"security": {"assessed": True}}}
    service = _service(Config(groq_api_key=""), workflow)
    assert service.llm_off_reason == "GROQ_API_KEY not set"
    service.analyze("https://github.com/octo/demo", record_history=False)
    assert workflow.run.call_args.args[1].llm_off_reason == "GROQ_API_KEY not set"
    service.analyze("https://github.com/octo/demo", record_history=False, llm=False)
    ctx = workflow.run.call_args.args[1]
    assert ctx.llm_requested_off and "--no-llm" in ctx.llm_off_reason


def _service(config: Config, workflow: Any) -> Any:
    from drrepo.service import AnalysisService

    return AnalysisService(config, workflow=workflow, store=MagicMock())


def _report(status: dict[str, Any]) -> dict[str, Any]:
    return {"repository": {"name": "demo"}, "overall_score": 50, "llm_status": status}


@pytest.mark.parametrize(
    ("status", "start", "warning"),
    [
        (
            {"mode": "off", "reasons": ["GROQ_API_KEY not set"], "calls": {}},
            "LLM off (GROQ_API_KEY not set)",
            True,
        ),
        (
            {"mode": "off", "reasons": ["x"], "calls": {}, "requested": True},
            "LLM off for this run",
            False,
        ),
        (
            {
                "mode": "deterministic",
                "reasons": [KEY_REJECTED],
                "calls": {"failed": 3, "succeeded": 0},
            },
            f"LLM failed ({KEY_REJECTED})",
            True,
        ),
        (
            {
                "mode": "partial",
                "reasons": ["Groq rate limited the run"],
                "calls": {"failed": 1, "succeeded": 3},
            },
            "LLM partly failed (Groq rate limited the run): 1 of 4",
            True,
        ),
        (
            {
                "mode": "llm",
                "reasons": ["Groq's daily quota is used up; switched to OpenRouter"],
                "calls": {},
            },
            "LLM: Groq's daily quota",
            False,
        ),
    ],
)
def test_the_notice_names_the_mode_and_the_reason(status, start, warning):
    notice = llm_notice(_report(status))
    assert notice is not None
    assert notice[0].startswith(start) and notice[1] is warning


def test_markdown_and_html_carry_the_notice_inert():
    status = {
        "mode": "deterministic",
        "reasons": ["[click](https://evil.example) <b>x</b>"],
        "calls": {},
    }
    markdown = to_markdown(_report(status))
    assert "> **Warning:** LLM failed" in markdown
    assert "[click](https://evil.example)" not in markdown
    html = to_html(_report(status))
    assert "<strong>Warning:</strong> LLM failed" in html
    assert "<b>x</b>" not in html


def test_reports_from_before_llm_status_get_no_notice():
    assert llm_notice({"overall_score": 50}) is None


def test_the_cli_summary_shows_the_warning(capsys):
    from drrepo.interfaces.cli import print_summary

    status = {"mode": "deterministic", "reasons": [KEY_REJECTED], "calls": {}}
    print_summary(_report(status))
    assert f" Warning:  LLM failed ({KEY_REJECTED})" in capsys.readouterr().out


def test_the_cli_warns_on_stderr_when_the_summary_is_not_shown(capsys):
    from argparse import Namespace

    from drrepo.interfaces.cli import _warn_llm

    status = {"mode": "partial", "reasons": [KEY_REJECTED], "calls": {"failed": 1, "succeeded": 1}}
    _warn_llm(_report(status), Namespace(json=True, quiet=False))
    assert capsys.readouterr().err.startswith("warning: LLM partly failed")
    _warn_llm(_report(status), Namespace(json=False, quiet=False))  # the summary says it
    assert capsys.readouterr().err == ""


def test_an_open_breaker_after_named_failures_adds_no_reason():
    outcomes = LLMOutcomes()
    outcomes.failure(http_error(401), "groq")
    outcomes.failure(CircuitOpenError("open"), "groq")
    assert (outcomes.failed, outcomes.reasons) == (2, [KEY_REJECTED])
    fresh = LLMOutcomes()  # a breaker already open from an earlier run is the reason
    fresh.failure(CircuitOpenError("open"), "groq")
    assert fresh.reasons == ["Groq failed repeatedly, so DrRepo stopped calling it for this run"]
