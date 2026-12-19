"""The enforced token budget: calls the budget can't cover never start, usage is
recorded per model call from the provider's numbers, and an investigation that
runs out wraps up with what it found."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage
from pydantic import BaseModel

from drrepo.agents.investigator import (
    _fixed_tokens,
    build_prompt,
    investigate,
)
from drrepo.agents.llm import LLMRuntime, TokenBudget, build_chat_model, estimate_tokens
from drrepo.agents.tools import build_tools
from drrepo.config import Config
from drrepo.errors import BudgetExhaustedError, InvestigationError
from drrepo.models import Category
from drrepo.resilience import CircuitBreaker, is_retryable_llm_error
from tests.agents.test_agent_loop import GreedyChatModel, ScriptedChatModel, _clone


class Answer(BaseModel):
    value: int


def test_can_afford_only_limits_an_enforced_budget():
    loose, strict = TokenBudget(100), TokenBudget(100, enforced=True)
    for budget in (loose, strict):
        budget.record(90)
    assert loose.can_afford(50)
    assert strict.can_afford(10) and not strict.can_afford(11)


def test_an_unaffordable_call_never_reaches_the_provider_or_the_breaker():
    client = MagicMock()
    breaker = CircuitBreaker(failure_threshold=1)
    llm = LLMRuntime(
        client=client, breaker=breaker, budget=TokenBudget(100, enforced=True), max_tokens=2000
    )
    with pytest.raises(BudgetExhaustedError, match="token budget is spent"):
        llm.complete("system", "user")
    with pytest.raises(BudgetExhaustedError):
        llm.structured(Answer, "system", "user")
    client.invoke.assert_not_called()
    client.with_structured_output.assert_not_called()
    assert breaker.failure_count == 0
    assert not is_retryable_llm_error(BudgetExhaustedError("spent"))


def test_structured_records_the_provider_usage_and_returns_the_parsed_object():
    raw = AIMessage(content="")
    raw.usage_metadata = {"input_tokens": 300, "output_tokens": 21, "total_tokens": 321}
    client = MagicMock()
    client.with_structured_output.return_value.invoke.return_value = {
        "raw": raw,
        "parsed": Answer(value=7),
        "parsing_error": None,
    }
    budget = TokenBudget(10_000)
    llm = LLMRuntime(client=client, budget=budget, structured_method="function_calling")
    assert llm.for_role("planner").structured(Answer, "s", "u") == Answer(value=7)
    assert budget.used_by("planner") == 321
    client.with_structured_output.assert_called_once_with(
        Answer, include_raw=True, method="function_calling"
    )


def test_structured_raises_the_parsing_error():
    client = MagicMock()
    client.with_structured_output.return_value.invoke.return_value = {
        "raw": AIMessage(content="not json"),
        "parsed": None,
        "parsing_error": ValueError("bad output"),
    }
    with patch("drrepo.resilience.time.sleep"), pytest.raises(ValueError, match="bad output"):
        LLMRuntime(client=client).structured(Answer, "s", "u")
    assert client.with_structured_output.return_value.invoke.call_count == 3  # retried


def _investigate(llm, root, max_tool_calls=4, **kwargs):
    return investigate(
        category=Category.SECURITY,
        system_prompt="Investigate security.",
        tools=build_tools(("files",), clone_root=str(root), config=Config(), cache=None),
        llm=llm,
        recon_data={"security": {"findings": []}},
        known_issues=[],
        max_tool_calls=max_tool_calls,
        **kwargs,
    )


def test_every_model_call_is_recorded_once_with_the_provider_numbers(tmp_path):
    budget = TokenBudget(100_000)
    _investigate(LLMRuntime(client=ScriptedChatModel(), budget=budget), _clone(tmp_path))
    # Two model calls (read_file, then the submission) at 50 tokens each, as reported.
    assert budget.usage()["by_label"] == {"other": 100}


def test_an_investigation_that_cannot_afford_its_first_request_is_skipped(tmp_path):
    client = MagicMock()
    llm = LLMRuntime(client=client, budget=TokenBudget(10, enforced=True))
    with pytest.raises(InvestigationError, match="token budget is spent"):
        _investigate(llm, _clone(tmp_path))
    client.bind_tools.assert_not_called()


class CostlyGreedyChatModel(GreedyChatModel):
    """GreedyChatModel whose every call reports `cost` tokens: like a real provider,
    each round trip resends the whole conversation."""

    cost: int = 300

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **_: Any) -> Any:
        result = super()._generate(messages, stop, run_manager)
        message = result.generations[0].message
        message.usage_metadata = {  # type: ignore[attr-defined]
            "input_tokens": self.cost - 10,
            "output_tokens": 10,
            "total_tokens": self.cost,
        }
        return result


def test_running_out_mid_investigation_wraps_up_with_findings(tmp_path):
    root = _clone(tmp_path)
    tools = build_tools(("files",), clone_root=str(root), config=Config(), cache=None)
    first = _fixed_tokens("Investigate security.", tools) + estimate_tokens(
        build_prompt({"security": {"findings": []}}, [])
    )
    model = CostlyGreedyChatModel()
    # Room for the first request and a few round trips, not ten tool calls.
    budget = TokenBudget(first + 2 * model.cost, enforced=True)
    result = _investigate(LLMRuntime(client=model, budget=budget), root, max_tool_calls=10)
    assert 1 <= len(result.trace) < 10  # stopped by tokens, not by the tool budget
    assert [i.title for i in result.issues] == ["Debug mode enabled in production entry point"]
    # At most the wrap-up call past the cap.
    assert budget.usage()["used_tokens"] <= budget.max_tokens + model.cost


def test_anthropic_investigations_use_the_prompt_cache(tmp_path):
    pytest.importorskip("langchain_anthropic.middleware")
    seen = {}

    def create(**kwargs):
        seen["middleware"] = [type(m).__name__ for m in kwargs["middleware"]]
        raise RuntimeError("stop here")

    llm = LLMRuntime(client=MagicMock(), budget=TokenBudget(100_000))
    for provider in ("anthropic", "groq"):
        (tmp_path / provider).mkdir()
        with (
            patch("langchain.agents.create_agent", side_effect=create),
            pytest.raises(RuntimeError),
        ):
            _investigate(llm, _clone(tmp_path / provider), provider=provider)
        cached = "AnthropicPromptCachingMiddleware" in seen["middleware"]
        assert cached is (provider == "anthropic")


def test_an_openai_compatible_endpoint_needs_a_model_and_uses_function_calling():
    from drrepo.errors import ConfigurationError

    with pytest.raises(ConfigurationError, match="MODEL_NAME"):
        Config(model_provider="openai", openai_base_url="https://openrouter.ai/api/v1")
    config = Config(
        model_provider="openai",
        openai_api_key="k",
        openai_base_url="https://openrouter.ai/api/v1",
        model_name="vendor/model",
    )
    assert config.structured_method() == "function_calling"
    assert Config().structured_method() == ""
    assert Config(structured_output_method="json_mode").structured_method() == "json_mode"
    with pytest.raises(ConfigurationError, match="STRUCTURED_OUTPUT_METHOD"):
        Config(structured_output_method="xml")
    client = build_chat_model(config)
    assert str(client.openai_api_base).startswith("https://openrouter.ai/api/v1")


def test_a_reply_that_does_not_fit_the_schema_is_retried_and_each_attempt_counted():
    bad = AIMessage(content="not json")
    bad.usage_metadata = {"input_tokens": 90, "output_tokens": 10, "total_tokens": 100}
    good = AIMessage(content="")
    good.usage_metadata = {"input_tokens": 90, "output_tokens": 20, "total_tokens": 110}
    client = MagicMock()
    client.with_structured_output.return_value.invoke.side_effect = [
        {"raw": bad, "parsed": None, "parsing_error": ValueError("bad output")},
        {"raw": good, "parsed": Answer(value=3), "parsing_error": None},
    ]
    budget = TokenBudget(10_000)
    with patch("drrepo.resilience.time.sleep"):
        answer = LLMRuntime(client=client, budget=budget).structured(Answer, "s", "u")
    assert answer == Answer(value=3)
    assert budget.usage()["used_tokens"] == 210
