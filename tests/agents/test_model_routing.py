"""Per-role model routing and provider construction."""

import sys
from types import SimpleNamespace

import pytest

from drrepo.agents.llm import LLMRuntime, TokenBudget, build_chat_model
from drrepo.config import DEFAULT_MODELS, Config
from drrepo.errors import ConfigurationError
from drrepo.report.store import JsonFileStore
from drrepo.resilience import CircuitBreaker
from drrepo.service import AnalysisService


def test_model_resolution_role_then_model_name_then_provider_default():
    assert Config().model_for() == DEFAULT_MODELS["groq"]
    assert (
        Config(model_provider="anthropic", anthropic_api_key="k").model_for("narrative")
        == DEFAULT_MODELS["anthropic"]
    )
    routed = Config(model_name="base", model_name_investigation="big")
    assert routed.models_by_role() == {
        "planner": "base",
        "narrative": "base",
        "investigation": "big",
        "critic": "base",
    }


def test_keys_per_provider():
    assert Config(model_provider="ollama").validate_for_llm() == []
    assert Config(model_provider="anthropic").validate_for_llm() == ["ANTHROPIC_API_KEY"]
    assert Config(model_provider="openai", openai_api_key="k").validate_for_llm() == []
    assert Config(model_provider="openrouter").validate_for_llm() == ["OPENROUTER_API_KEY"]
    assert Config(model_provider="openrouter", openrouter_api_key="k").api_key() == "k"


def test_openrouter_uses_its_endpoint_its_key_and_function_calling(monkeypatch):
    captured = {}

    def ctor(**params):
        captured.update(params)
        return SimpleNamespace(**params)

    monkeypatch.setitem(sys.modules, "langchain_openai", SimpleNamespace(ChatOpenAI=ctor))
    config = Config(model_provider="openrouter", openrouter_api_key="or-key", openai_api_key="oa")
    build_chat_model(config)
    assert captured["base_url"] == "https://openrouter.ai/api/v1"
    assert captured["api_key"].get_secret_value() == "or-key"
    assert captured["model"] == DEFAULT_MODELS["openrouter"] and captured["max_retries"] == 0
    assert config.structured_method() == "function_calling"
    assert "or-key" not in repr(config)


def test_role_runtimes_share_breaker_and_budget():
    breaker, budget = CircuitBreaker(name="llm"), TokenBudget(100)
    main, big = object(), object()
    llm = LLMRuntime(
        client=main, breaker=breaker, budget=budget, role_clients={"investigation": big}
    )
    deep = llm.for_role("investigation")
    assert deep.client is big and deep.breaker is breaker and deep.budget is budget
    assert llm.for_role("narrative").client is main
    plain = LLMRuntime(client=main, budget=budget)
    assert plain.for_role("planner").client is main
    plain.for_role("critic").record_usage(None, "x" * 400)
    plain.for_role("investigation", label="investigation:security").record_usage(None, "x" * 40)
    assert budget.usage()["by_label"] == {"critic": 100, "investigation:security": 10}


def test_service_builds_one_client_per_distinct_model(monkeypatch, tmp_path):
    built = []

    def fake_build(config, model=None):
        built.append(model)
        return SimpleNamespace(model=model)

    monkeypatch.setattr("drrepo.service.build_chat_model", fake_build)
    config = Config(groq_api_key="k", model_name="base", model_name_investigation="big")
    service = AnalysisService(config, store=JsonFileStore(tmp_path / "h.json"))
    assert sorted(built) == ["base", "big"]
    assert service.role_clients["planner"] is service.role_clients["narrative"]
    assert service.role_clients["investigation"].model == "big"
    assert service.llm_client.model == "base"


def test_optional_provider_without_its_extra_explains_how_to_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "langchain_anthropic", None)  # simulate "not installed"
    with pytest.raises(ConfigurationError, match="uv sync --extra anthropic"):
        build_chat_model(Config(model_provider="anthropic", anthropic_api_key="k"))


@pytest.mark.parametrize(
    ("provider", "module", "cls", "kwargs"),
    [
        ("anthropic", "langchain_anthropic", "ChatAnthropic", {"anthropic_api_key": "k"}),
        ("ollama", "langchain_ollama", "ChatOllama", {}),
    ],
)
def test_optional_providers_construct_with_retries_off(monkeypatch, provider, module, cls, kwargs):
    captured = {}

    def ctor(**params):
        captured.update(params)
        return SimpleNamespace(**params)

    monkeypatch.setitem(sys.modules, module, SimpleNamespace(**{cls: ctor}))
    build_chat_model(Config(model_provider=provider, **kwargs), "m")
    assert captured["model"] == "m"
    if provider == "anthropic":
        assert captured["max_retries"] == 0
        # Current Claude models reject a non-default temperature: never send one.
        assert "temperature" not in captured
    else:
        assert captured["base_url"] == "http://localhost:11434"


@pytest.mark.parametrize(
    ("provider", "module", "kwargs"),
    [
        ("anthropic", "langchain_anthropic", {"anthropic_api_key": "k"}),
        ("ollama", "langchain_ollama", {}),
    ],
)
def test_real_provider_classes_accept_our_arguments(provider, module, kwargs):
    """Catches an SDK renaming a constructor argument (CI installs all extras)."""
    pytest.importorskip(module)
    model = build_chat_model(Config(model_provider=provider, **kwargs), "some-model")
    assert type(model).__name__ in ("ChatAnthropic", "ChatOllama")


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"])
def test_anthropic_requests_for_current_models_pass_langchain_checks(model):
    """These models reject a non-default temperature (langchain-anthropic raises
    before sending one to Sonnet 5.5; the API refuses it for the others), and
    DrRepo's default TEMPERATURE is 0.3: no request may carry it."""
    pytest.importorskip("langchain_anthropic")
    from langchain_core.messages import HumanMessage

    client = build_chat_model(Config(model_provider="anthropic", anthropic_api_key="k"), model)
    payload = client._get_request_payload([HumanMessage(content="hi")])
    assert "temperature" not in payload


@pytest.mark.parametrize(
    ("provider", "model", "sends_temperature"),
    [
        ("openai", "gpt-4o-mini", True),
        ("openai", "o3-mini", False),
        ("openai", "o4-mini", False),
        ("openai", "O1", False),
        ("openrouter", "openai/o3", False),
        ("openrouter", "openai/gpt-oss-120b", True),
        ("openai", "omni-moderation", True),  # an "o" not followed by a digit
    ],
)
def test_openai_reasoning_models_get_no_temperature(provider, model, sends_temperature):
    """o-series models reject a non-default temperature; DrRepo's default is 0.3."""
    key = {"openai": "openai_api_key", "openrouter": "openrouter_api_key"}[provider]
    client = build_chat_model(Config(model_provider=provider, **{key: "k"}), model)
    if sends_temperature:
        assert client.temperature == Config().temperature
    else:  # unset, or the default 1 that langchain-openai fills in for o1
        assert client.temperature in (None, 1)
        assert client._default_params.get("temperature") in (None, 1)
