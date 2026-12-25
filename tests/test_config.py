import dataclasses

import pytest

from drrepo import config as config_module
from drrepo.config import Config
from drrepo.errors import ConfigurationError

_ENV_KEYS = [
    "GROQ_API_KEY",
    "OPENAI_API_KEY",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "MODEL_PROVIDER",
    "ENABLE_DEEP_INVESTIGATION",
    "MAX_TOOL_CALLS_PER_INVESTIGATOR",
    "LLM_TOKEN_BUDGET_PER_RUN",
    "TEMPERATURE",
    "LOG_LEVEL",
    "LLM_MAX_PARALLEL_INVESTIGATIONS",
    "INVESTIGATION_CONTEXT_TOKENS",
    "INVESTIGATOR_TIMEOUT_SECONDS",
    "LICENSE_DENY",
]


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    return str(tmp_path / "missing.env")


def test_defaults_without_env_are_the_file_plus_the_provider_table(clean_env):
    config = Config.from_env(env_file=clean_env)
    groq = config_module._PROVIDER_DEFAULTS["groq"]
    assert config == dataclasses.replace(Config(), **groq)
    assert config.llm_max_parallel_investigations == 1
    assert config.investigation_context_tokens == 7000


def test_config_defaults_come_from_the_defaults_file():
    defaults = config_module._DEFAULTS
    config = Config()
    for f in dataclasses.fields(Config):
        if f.name not in config_module._SECRETS:
            assert getattr(config, f.name) == defaults[f.name], f.name
    # Secrets never live in the file.
    assert not defaults.keys() & config_module._SECRETS.keys()


def test_provider_table_applies_only_to_its_provider(clean_env, monkeypatch):
    monkeypatch.setenv("MODEL_PROVIDER", "openai")
    config = Config.from_env(env_file=clean_env)
    assert config.investigation_context_tokens == Config().investigation_context_tokens


def test_environment_wins_over_the_provider_table(clean_env, monkeypatch):
    monkeypatch.setenv("INVESTIGATION_CONTEXT_TOKENS", "20000")
    monkeypatch.setenv("LICENSE_DENY", "GPL-3.0, AGPL-3.0,")
    config = Config.from_env(env_file=clean_env)
    assert config.investigation_context_tokens == 20000
    assert config.license_deny == ("GPL-3.0", "AGPL-3.0")


@pytest.mark.parametrize(
    ("defaults", "providers", "message"),
    [
        ({"surprise": 1}, {}, "unknown setting 'surprise'"),
        ({"max_tokens": "2000"}, {}, "max_tokens = '2000' should be int"),
        ({"enable_semgrep": 1}, {}, "enable_semgrep = 1 should be bool"),
        ({"max_tokens": True}, {}, "max_tokens = True should be int"),
        ({}, {"mistral": {}}, "not a supported provider"),
        ({}, {"groq": {"max_token": 1}}, "unknown setting 'max_token'"),
    ],
)
def test_defaults_file_is_checked(monkeypatch, defaults, providers, message):
    monkeypatch.setattr(config_module, "_DEFAULTS", {**config_module._DEFAULTS, **defaults})
    monkeypatch.setattr(config_module, "_PROVIDER_DEFAULTS", providers)
    with pytest.raises(ConfigurationError, match=message):
        config_module._check_defaults()


def test_env_overrides(clean_env, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", " key ")
    monkeypatch.setenv("ENABLE_DEEP_INVESTIGATION", "no")
    monkeypatch.setenv("MAX_TOOL_CALLS_PER_INVESTIGATOR", "3")
    monkeypatch.setenv("TEMPERATURE", "0.7")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("MODEL_PROVIDER", "OpenAI")
    config = Config.from_env(env_file=clean_env)
    assert config.groq_api_key == "key"
    assert config.enable_deep_investigation is False
    assert config.max_tool_calls_per_investigator == 3
    assert config.temperature == 0.7
    assert config.log_level == "DEBUG"
    assert config.model_provider == "openai"


def test_github_token_fallback(clean_env, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "from-actions")
    assert Config.from_env(env_file=clean_env).github_token == "from-actions"


def test_reads_dotenv_file(clean_env, monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("GROQ_API_KEY=from-file\n", encoding="utf-8")
    try:
        assert Config.from_env(env_file=str(env_file)).groq_api_key == "from-file"
    finally:
        monkeypatch.delenv("GROQ_API_KEY", raising=False)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("ENABLE_DEEP_INVESTIGATION", "maybe", "not a boolean"),
        ("MAX_TOOL_CALLS_PER_INVESTIGATOR", "many", "not an integer"),
        ("TEMPERATURE", "hot", "not a number"),
        ("MODEL_PROVIDER", "anthropic-ish", "not supported"),
    ],
)
def test_invalid_values_raise(clean_env, monkeypatch, key, value, message):
    monkeypatch.setenv(key, value)
    with pytest.raises(ConfigurationError, match=message):
        Config.from_env(env_file=clean_env)


@pytest.mark.parametrize(
    ("provider", "kwargs", "missing"),
    [
        ("groq", {}, ["GROQ_API_KEY"]),
        ("openai", {}, ["OPENAI_API_KEY"]),
        ("groq", {"groq_api_key": "x"}, []),
        ("openai", {"openai_api_key": "x"}, []),
    ],
)
def test_validate_for_llm(provider, kwargs, missing):
    assert Config(model_provider=provider, **kwargs).validate_for_llm() == missing


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"llm_circuit_breaker_threshold": 0}, "LLM_CIRCUIT_BREAKER_THRESHOLD=0"),
        ({"clone_timeout_seconds": -5}, "CLONE_TIMEOUT_SECONDS=-5"),
        ({"llm_token_budget_per_run": -1}, "LLM_TOKEN_BUDGET_PER_RUN=-1"),
        ({"temperature": 3.0}, "TEMPERATURE"),
        ({"log_level": "LOUD"}, "LOG_LEVEL"),
    ],
)
def test_out_of_range_values_are_rejected_at_construction(kwargs, message):
    with pytest.raises(ConfigurationError, match=message):
        Config(**kwargs)


def test_config_is_frozen_and_replace_revalidates():
    config = Config()
    with pytest.raises(dataclasses.FrozenInstanceError):
        config.enable_semgrep = False  # type: ignore[misc]
    assert dataclasses.replace(config, enable_semgrep=False).enable_semgrep is False
    with pytest.raises(ConfigurationError):
        dataclasses.replace(config, max_tokens=0)


def test_zero_budget_is_allowed():
    assert Config(llm_token_budget_per_run=0).llm_token_budget_per_run == 0


@pytest.mark.parametrize("present", [None, ".env", ".env.local"])
def test_default_env_file_falls_back_to_the_user_file(monkeypatch, tmp_path, present):
    monkeypatch.chdir(tmp_path)
    if present:
        (tmp_path / present).write_text("", encoding="utf-8")
    resolved = config_module.resolve_env_file(".env")
    expected = ".env" if present else str(config_module.user_env_file())
    assert resolved == expected


def test_user_env_files_are_read_under_the_folders(monkeypatch, tmp_path):
    for name in ("MODEL_NAME", "LOG_LEVEL", "TEMPERATURE"):
        monkeypatch.setenv(name, "x")  # remembered, so teardown restores the original state
        monkeypatch.delenv(name)
    user = config_module.user_env_file()
    user.parent.mkdir(parents=True)
    user.write_text("TEMPERATURE=0.7\nLOG_LEVEL=WARNING\n", encoding="utf-8")
    config_module.local_env_file(user).write_text("MODEL_NAME=from-user\n", encoding="utf-8")
    (tmp_path / ".env").write_text("LOG_LEVEL=DEBUG\n", encoding="utf-8")
    config, sources = Config.from_env_with_sources(str(tmp_path / ".env"))
    assert (config.model_name, config.log_level, config.temperature) == ("from-user", "DEBUG", 0.7)
    assert sources["model_name"] == str(config_module.local_env_file(user))


def test_an_explicit_env_file_is_kept(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert config_module.resolve_env_file("custom/settings.env") == "custom/settings.env"


def test_env_local_wins_over_env_and_real_variables_win_over_both(tmp_path, monkeypatch):
    for name in ("MODEL_NAME", "LOG_LEVEL"):
        monkeypatch.setenv(name, "x")  # remembered, so teardown restores the original state
        monkeypatch.delenv(name)
    (tmp_path / ".env").write_text("MODEL_NAME=from-env\nLOG_LEVEL=DEBUG\n", encoding="utf-8")
    (tmp_path / ".env.local").write_text("MODEL_NAME=from-local\n", encoding="utf-8")
    config = Config.from_env(env_file=str(tmp_path / ".env"))
    assert config.model_name == "from-local" and config.log_level == "DEBUG"

    monkeypatch.setenv("MODEL_NAME", "from-shell")
    assert Config.from_env(env_file=str(tmp_path / ".env")).model_name == "from-shell"


def test_switching_provider_matches_starting_with_it(clean_env, monkeypatch):
    # /provider and --provider must give what MODEL_PROVIDER would have from the
    # start: Groq's free-tier limits neither follow a switch away from Groq nor
    # go missing after a switch to it.
    groq = Config.from_env(env_file=clean_env)
    monkeypatch.setenv("MODEL_PROVIDER", "anthropic")
    anthropic = Config.from_env(env_file=clean_env)
    assert groq.with_provider("anthropic") == anthropic
    assert anthropic.with_provider("groq") == groq
    assert anthropic.with_provider("GROQ", " m ").model_name == "m"


def test_switching_provider_keeps_what_was_chosen_and_clears_model_names(clean_env, monkeypatch):
    monkeypatch.setenv("INVESTIGATION_CONTEXT_TOKENS", "20000")  # chosen, not a default
    config = dataclasses.replace(
        Config.from_env(env_file=clean_env),
        model_name_investigation="llama-3.3-70b-versatile",
        structured_output_method="json_mode",
    )
    switched = config.with_provider("openrouter", "a/b")
    assert switched.investigation_context_tokens == 20000
    assert switched.llm_max_parallel_investigations == Config().llm_max_parallel_investigations
    assert switched.model_name_investigation == "" and switched.structured_output_method == ""
    assert switched.model_for("investigation") == "a/b"
    # Same provider, new model: nothing else moves.
    same = config.with_provider("groq", "other")
    assert same.model_name_investigation == "llama-3.3-70b-versatile"
    with pytest.raises(ConfigurationError):
        config.with_provider("mistral")


def test_a_fallback_gets_its_own_providers_defaults(clean_env, monkeypatch):
    monkeypatch.setenv("MODEL_PROVIDER", "anthropic")
    config = dataclasses.replace(
        Config.from_env(env_file=clean_env), anthropic_api_key="k"
    ).with_fallback("groq")
    config = dataclasses.replace(config, groq_api_key="g")
    fallback = config.fallback_config()
    assert fallback is not None and fallback.model_provider == "groq"
    assert fallback.llm_max_parallel_investigations == 1  # Groq's free tier, not Anthropic's
    assert config.with_fallback("").fallback_config() is None
    assert config.with_fallback("", "ignored").fallback_model_name == ""
