import httpx

from drrepo.config import DEFAULT_MODELS, Config
from drrepo.interfaces import health
from drrepo.interfaces.health import check_all, check_github, check_key, check_llm
from tests.conftest import mock_http

GOOD = {
    "GET api.groq.com/openai/v1/models": {"data": [{"id": "openai/gpt-oss-120b"}]},
    "GET api.github.com/rate_limit": {"resources": {"core": {"remaining": 4999, "limit": 5000}}},
    "POST api.osv.dev/v1/query": {"vulns": []},
}


def test_all_healthy():
    status = check_all(Config(groq_api_key="k", github_token="t"), client=mock_http(GOOD))
    assert status["status"] == "healthy"
    assert status["components"]["llm_groq"]["status"] == "up"
    assert status["components"]["github_api"]["extra"]["rate_limit_remaining"] == 4999


def test_missing_key_and_unknown_model_are_degraded_not_down():
    client = mock_http({**GOOD, "GET api.groq.com/openai/v1/models": {"data": [{"id": "other"}]}})
    assert check_llm(Config(groq_api_key="k"), client).status == "degraded"
    assert check_llm(Config(groq_api_key=""), client).status == "not_configured"
    # Runs still work without a key (deterministic only), so the setup is degraded.
    assert check_all(Config(groq_api_key=""), client=mock_http(GOOD))["status"] == "degraded"


def test_rejected_key_is_down_and_unhealthy():
    client = mock_http({**GOOD, "GET api.groq.com/openai/v1/models": httpx.Response(401)})
    status = check_all(Config(groq_api_key="bad"), client=client)
    assert status["components"]["llm_groq"]["status"] == "down"
    assert status["status"] == "unhealthy"


def test_github_unauthenticated_works_with_note():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"resources": {"core": {"remaining": 30, "limit": 60}}})

    result = check_github(Config(github_token=""), mock_http({"GET rate_limit": handler}))
    assert seen["auth"] is None
    assert result.status == "degraded" and "unauthenticated" in result.detail


def test_network_error_is_down():
    def boom(_request):
        raise httpx.ConnectError("no route")

    result = check_github(Config(), mock_http({"GET rate_limit": boom}))
    assert result.status == "down" and "ConnectError" in result.detail


def test_anthropic_uses_its_own_auth_header_and_checks_every_role_model():
    seen = {}

    def models(request):
        seen.update(request.headers)
        return httpx.Response(200, json={"data": [{"id": "claude-sonnet-5-5"}]})

    client = mock_http({"GET api.anthropic.com/v1/models": models})
    config = Config(model_provider="anthropic", anthropic_api_key="k")
    assert check_llm(config, client).status == "up"
    assert seen["x-api-key"] == "k" and "anthropic-version" in seen
    routed = Config(
        model_provider="anthropic",
        anthropic_api_key="k",
        model_name_investigation="claude-opus-5-5",
    )
    result = check_llm(routed, client)
    assert result.status == "degraded" and "claude-opus-5-5" in result.detail


def test_openrouter_checks_the_key_before_the_public_model_listing():
    seen = {}

    def key(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"data": {}})

    models = {"data": [{"id": "openai/gpt-oss-120b"}]}
    client = mock_http(
        {"GET openrouter.ai/api/v1/key": key, "GET openrouter.ai/api/v1/models": models}
    )
    config = Config(model_provider="openrouter", openrouter_api_key="k")
    assert check_llm(config, client).status == "up"
    assert seen["auth"] == "Bearer k"
    rejected = mock_http(
        {
            "GET openrouter.ai/api/v1/key": httpx.Response(401),
            "GET openrouter.ai/api/v1/models": models,
        }
    )
    assert check_llm(config, rejected).status == "down"


def test_a_fallback_provider_is_checked_and_only_degrades():
    routes = {
        **GOOD,
        "GET openrouter.ai/api/v1/key": httpx.Response(401),
        "GET openrouter.ai/api/v1/models": {"data": []},
    }
    config = Config(
        groq_api_key="k", github_token="t", openrouter_api_key="o", fallback_provider="openrouter"
    )
    status = check_all(config, client=mock_http(routes))
    assert status["components"]["llm_fallback_openrouter"]["status"] == "down"
    assert status["status"] == "degraded"


def test_ollama_needs_no_key_and_matches_latest_tags():
    client = mock_http({"GET localhost:11434/api/tags": {"models": [{"name": "llama3.1:latest"}]}})
    assert check_llm(Config(model_provider="ollama"), client).status == "up"
    down = check_llm(Config(model_provider="ollama"), mock_http({}))
    assert down.status == "down" and "HTTP 404" in down.detail


def test_check_key_checks_another_provider_as_if_it_were_chosen(monkeypatch):
    """The primary's MODEL_NAME and per-role models mean nothing to another provider."""
    offered = {"data": [{"id": DEFAULT_MODELS["openai"]}]}
    monkeypatch.setattr(health, "new_client", lambda: mock_http({"GET api.openai.com": offered}))
    config = Config(
        groq_api_key="g",
        openai_api_key="o",
        model_name="llama-3.3-70b-versatile",
        model_name_critic="llama-3.1-8b-instant",
    )
    assert check_key(config, "openai") == (True, "up")


def test_an_openai_compatible_key_is_only_sent_to_its_own_endpoint(monkeypatch):
    hosts = []

    def models(request):
        hosts.append(request.url.host)
        return httpx.Response(200, json={"data": [{"id": "gemini-x"}]})

    client = mock_http({"GET example.test/v1beta/openai/models": models})
    config = Config(
        model_provider="openai",
        openai_api_key="o",
        openai_base_url="https://example.test/v1beta/openai/",
        model_name="gemini-x",
    )
    assert check_llm(config, client).status == "up"
    assert hosts == ["example.test"]
    # Another provider's key check can't know the endpoint's model: it says so, sends nothing.
    monkeypatch.setattr(health, "new_client", lambda: mock_http({}))
    usable, status = check_key(
        Config(openai_api_key="o", openai_base_url="https://example.test/v1"), "openai"
    )
    assert not usable and status.startswith("not checked")
