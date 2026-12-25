"""FALLBACK_PROVIDER: a second provider serves calls the first can't."""

import json
from types import SimpleNamespace

import pytest

from drrepo.agents.llm import LLMRuntime, TokenBudget
from drrepo.config import Config
from drrepo.errors import BudgetExhaustedError, ConfigurationError
from drrepo.report.store import JsonFileStore
from drrepo.resilience import CircuitBreaker
from drrepo.service import AnalysisService


class Client:
    """A chat model that answers `reply`, or raises `error`, and counts its calls."""

    def __init__(self, reply="ok", error=None):
        self.reply, self.error, self.calls = reply, error, 0

    def invoke(self, _messages):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return SimpleNamespace(content=self.reply, usage_metadata={"total_tokens": 7})


def http_error(status, message="x"):
    error = Exception(message)
    error.status_code = status  # type: ignore[attr-defined]
    return error


def runtimes(primary, fallback, budget=None):
    budget = budget or TokenBudget(10_000)
    backup = LLMRuntime(
        client=fallback, breaker=CircuitBreaker(name="b"), budget=budget, provider="openrouter"
    )
    main = LLMRuntime(
        client=primary,
        breaker=CircuitBreaker(failure_threshold=3, name="a"),
        budget=budget,
        fallback=backup,
        provider="groq",
    )
    return main, budget


@pytest.mark.parametrize(
    "error",
    [
        http_error(402, "insufficient credits"),
        http_error(401),
        http_error(429, "Rate limit reached on tokens per day (TPD)"),
    ],
)
def test_an_account_error_moves_the_call_and_the_rest_of_the_run_to_the_fallback(error):
    primary, backup = Client(error=error), Client("from fallback")
    llm, budget = runtimes(primary, backup)
    narrative = llm.for_role("narrative")
    assert narrative.complete("s", "u") == "from fallback"
    assert llm.breaker is not None and llm.breaker.is_rejecting()  # tripped at once
    assert narrative.complete("s", "u") == "from fallback"
    assert primary.calls == 1 and backup.calls == 2
    assert budget.usage()["by_label"] == {"fallback:narrative": 14}


def test_a_request_error_is_not_retried_elsewhere():
    primary, backup = Client(error=http_error(400, "context length exceeded")), Client()
    llm, _ = runtimes(primary, backup)
    with pytest.raises(Exception, match="context length"):
        llm.for_role("planner").complete("s", "u")
    assert backup.calls == 0


def test_an_open_breaker_skips_the_primary_and_active_names_the_fallback():
    primary, backup = Client(), Client("b")
    llm, _ = runtimes(primary, backup)
    assert llm.breaker is not None
    llm.breaker.trip()
    role = llm.for_role("investigation", label="investigation:security")
    assert role.complete("s", "u") == "b" and primary.calls == 0
    active = role.active()
    assert active.client is backup and active.provider == "openrouter"
    assert active.label == "fallback:investigation:security"


def test_without_a_primary_client_the_fallback_alone_serves():
    backup = Client("b")
    llm, _ = runtimes(None, backup)
    assert llm.available and llm.for_role("critic").complete("s", "u") == "b"
    alone = LLMRuntime(client=None)
    assert not alone.available and alone.active() is alone


def test_fallback_config_needs_a_key_and_a_different_model():
    assert Config(fallback_provider="openrouter").fallback_config() is None  # no key
    config = Config(
        groq_api_key="g",
        openrouter_api_key="o",
        fallback_provider="OpenRouter".lower(),
        model_name_investigation="big",
    )
    fallback = config.fallback_config()
    assert fallback is not None and fallback.model_provider == "openrouter"
    assert set(fallback.models_by_role().values()) == {"openai/gpt-oss-120b"}
    assert fallback.fallback_provider == "" and fallback.structured_method() == "function_calling"
    same = Config(groq_api_key="g", fallback_provider="groq")
    assert same.fallback_config() is None
    other_model = Config(groq_api_key="g", fallback_provider="groq", fallback_model_name="m")
    assert other_model.fallback_config() is not None
    with pytest.raises(ConfigurationError, match="FALLBACK_PROVIDER"):
        Config(fallback_provider="nope")


def test_service_builds_a_fallback_client_with_its_own_breaker(monkeypatch, tmp_path):
    built = []

    def fake_build(config, model=None):
        built.append((config.model_provider, model))
        return SimpleNamespace(provider=config.model_provider)

    monkeypatch.setattr("drrepo.service.build_chat_model", fake_build)
    config = Config(groq_api_key="g", openrouter_api_key="o", fallback_provider="openrouter")
    service = AnalysisService(config, store=JsonFileStore(tmp_path / "h.json"))
    assert ("openrouter", None) in built
    llm = service.new_context().llm
    assert llm.fallback is not None and llm.fallback.client.provider == "openrouter"
    assert llm.fallback.breaker is not llm.breaker and llm.fallback.budget is llm.budget
    deterministic = AnalysisService(Config(), llm_client=None, store=JsonFileStore(tmp_path / "x"))
    assert deterministic.new_context().llm.fallback is None


def test_a_spent_daily_limit_hands_the_run_to_the_fallback_and_counts_only_the_primary(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("drrepo.service.build_chat_model", lambda c, m=None: object())
    config = Config(
        groq_api_key="g",
        openrouter_api_key="o",
        fallback_provider="openrouter",
        llm_daily_token_limit=1000,
        store_path=str(tmp_path / "history.json"),
    )
    service = AnalysisService(config, store=JsonFileStore(tmp_path / "history.json"))
    service.ledger.record("groq", 1000)
    context = service.new_context()
    daily, reserved = service._reserve_daily_tokens(config, context)
    assert daily is not None and "fallback provider" in daily["note"] and reserved == 0
    assert context.llm.client is None and context.llm.available
    assert context.llm.budget is not None
    assert context.llm.budget.max_tokens == config.llm_token_budget_per_run
    context.llm.budget.record(50, "planner")
    context.llm.budget.record(300, "fallback:narrative")
    service._record_daily_usage(config, context, reserved)
    entries = json.loads(service.ledger.path.read_text(encoding="utf-8"))
    assert [e["tokens"] for e in entries if e["provider"] == "groq"] == [1000, 50]


def test_the_fallbacks_own_daily_limit_is_counted_and_enforced(monkeypatch, tmp_path):
    # Groq as the fallback brings Groq's free-tier daily limit with it.
    monkeypatch.setattr("drrepo.service.build_chat_model", lambda c, m=None: object())
    config = Config(
        model_provider="openai",
        openai_api_key="o",
        groq_api_key="g",
        fallback_provider="groq",
        store_path=str(tmp_path / "history.json"),
    )
    service = AnalysisService(config, store=JsonFileStore(tmp_path / "history.json"))
    assert config.llm_daily_token_limit == 0  # OpenAI: none of its own
    groq_limit = service.fallback_config.llm_daily_token_limit
    assert groq_limit > 0
    context = service.new_context()
    assert context.fallback_config is service.fallback_config
    assert context.llm.budget is not None
    context.llm.budget.record(50, "planner")
    context.llm.budget.record(300, "fallback:narrative")
    service._record_daily_usage(config, context, 0)
    assert service.ledger.used("groq") == 300 and service.ledger.used("openai") == 0
    assert service.fallback_tokens_left() == groq_limit - 300

    service.ledger.record("groq", groq_limit)  # spent: the next run gets no fallback
    spent = service.new_context()
    assert spent.llm.fallback is None and spent.fallback_config is None


def test_another_model_of_the_same_provider_has_its_own_daily_line(monkeypatch, tmp_path):
    monkeypatch.setattr("drrepo.service.build_chat_model", lambda c, m=None: object())
    config = Config(
        model_provider="openai",
        groq_api_key="g",
        fallback_provider="groq",
        fallback_model_name="m2",
        store_path=str(tmp_path / "history.json"),
    ).with_provider("groq")  # with Groq's own defaults, as from_env gives them
    service = AnalysisService(config, store=JsonFileStore(tmp_path / "history.json"))
    service.ledger.record("groq", config.llm_daily_token_limit)  # the primary model's
    assert service.new_context().llm.fallback is not None  # Groq's quota is per model


def test_fallback_for_names_where_a_self_driven_call_retries():
    # The investigator drives the client itself, so it asks after a failure.
    llm, _ = runtimes(Client(), Client())
    role = llm.for_role("investigation", label="investigation:security")
    quota = http_error(429, "Rate limit reached on tokens per day (TPD)")
    backup = role.fallback_for(quota)
    assert backup is not None and backup.label == "fallback:investigation:security"
    assert llm.breaker is not None and llm.breaker.is_rejecting()  # later calls skip it
    assert role.fallback_for(http_error(400, "context length")) is None
    assert role.fallback_for(None) is None
    assert LLMRuntime(client=Client()).fallback_for(quota) is None  # no fallback configured


def test_a_fallback_without_its_extra_is_dropped_not_fatal(monkeypatch, tmp_path):
    def fake_build(config, model=None):
        if config.model_provider == "openrouter":
            raise ConfigurationError("The x provider needs the optional 'x' extra")
        return object()

    monkeypatch.setattr("drrepo.service.build_chat_model", fake_build)
    config = Config(groq_api_key="g", openrouter_api_key="o", fallback_provider="openrouter")
    service = AnalysisService(config, store=JsonFileStore(tmp_path / "h.json"))
    assert service.fallback_client is None and service.fallback_config is None
    assert "FALLBACK_PROVIDER (openrouter)" in service.fallback_off_reason
    assert service.new_context().llm.fallback is None


def test_the_fallback_is_capped_at_its_daily_limit_even_when_the_primary_has_none(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("drrepo.service.build_chat_model", lambda c, m=None: object())
    config = Config(
        model_provider="openai",
        openai_api_key="o",
        groq_api_key="g",
        fallback_provider="groq",
        store_path=str(tmp_path / "history.json"),
    )
    service = AnalysisService(config, store=JsonFileStore(tmp_path / "history.json"))
    groq_limit = service.fallback_config.llm_daily_token_limit
    service.ledger.record("groq", groq_limit - 5_000)
    first, second = service.new_context(), service.new_context()
    service._reserve_daily_tokens(config, first)
    fallback = first.llm.fallback
    assert fallback is not None and fallback.daily_cap == 5_000 == first.fallback_hold
    assert first.llm.for_role("narrative").fallback.daily_cap == 5_000
    assert first.llm.budget.max_tokens == config.llm_token_budget_per_run  # the primary's own
    # A parallel run sees what the first one holds: nothing left for its fallback.
    service._reserve_daily_tokens(config, second)
    assert second.llm.fallback is None and second.fallback_config is None
    # Past the cap a fallback call is refused before any request.
    first.llm.budget.record(4_900, "fallback:narrative")
    assert not fallback.can_afford(200) and fallback.can_afford(50)
    with pytest.raises(BudgetExhaustedError, match="daily token limit"):
        fallback.check_budget(200)
    service._record_daily_usage(config, first, 0)
    assert service._fallback_reserved == 0 and first.fallback_hold == 0
    assert service.fallback_tokens_left() == 100
