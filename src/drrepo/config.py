"""Configuration for DrRepo.

Every setting and its default lives in `defaults.toml` (next to this module),
with per-provider defaults in its `[providers.<name>]` tables. `Config.from_env()`
layers the environment on top: real environment variables, then `.env.local`,
then `.env`, then the provider's table, then the file's defaults. API keys are
not in the file; they come from the environment only.

Deliberately NOT a module-level singleton. Every collector/agent takes a
`Config` instance via constructor injection, so tests can build one with fake
values and never touch `os.environ` or real credentials. Call `Config.from_env()`
exactly once at a real entrypoint (CLI, terminal UI). `Config()`
alone gives the file's defaults without any provider table.

`Config` is frozen (one instance is shared by concurrent runs) and validated on
construction, however it is built. Derive per-run variants with
`dataclasses.replace(config, ...)`, which validates again.
"""

from __future__ import annotations

import dataclasses
import functools
import os
import tomllib
from dataclasses import dataclass, field, fields
from importlib import resources
from pathlib import Path
from typing import Any

from drrepo import paths
from drrepo.errors import ConfigurationError

SUPPORTED_PROVIDERS = ("groq", "openai", "anthropic", "openrouter", "ollama")
STORE_BACKENDS = ("json", "sqlite")
SCANNER_ISOLATIONS = ("process", "container")
STRUCTURED_OUTPUT_METHODS = ("", "function_calling", "json_schema", "json_mode")
# Used when MODEL_NAME is unset. Override any of them with MODEL_NAME / MODEL_NAME_<ROLE>.
DEFAULT_MODELS = {
    "groq": "openai/gpt-oss-120b",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-sonnet-5-5",
    "openrouter": "openai/gpt-oss-120b",
    "ollama": "llama3.1",
}
# OpenRouter speaks the OpenAI API at this endpoint (the `openrouter` provider).
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
# Roles a model can be chosen for. "planner" also serves the documentation rubric
# (both are structured-output calls); "narrative" writes summaries; "investigation"
# runs the tool-calling deep investigations.
LLM_ROLES = ("planner", "narrative", "investigation", "critic")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
DEFAULTS_FILE = "defaults.toml"

# Secrets: environment only, never in defaults.toml. Field -> variables, first set wins.
_SECRETS = {
    "groq_api_key": ("GROQ_API_KEY",),
    "openai_api_key": ("OPENAI_API_KEY",),
    "anthropic_api_key": ("ANTHROPIC_API_KEY",),
    "openrouter_api_key": ("OPENROUTER_API_KEY",),
    "github_token": ("GH_TOKEN", "GITHUB_TOKEN"),
}
# Secret field -> the variables it reads, for display (`drrepo config`).
SECRET_VARIABLES = dict(_SECRETS)
# The OS keyring service name keys are stored under (USE_KEYRING).
KEYRING_SERVICE = "drrepo"


def keyring_module() -> Any:
    """The `keyring` package (imported on first use: it is an optional extra).

    Raises:
        ConfigurationError: the extra isn't installed.
    """
    try:
        import keyring
    except ImportError as e:
        raise ConfigurationError(
            "USE_KEYRING needs the optional 'keyring' extra: uv sync --extra keyring"
        ) from e
    return keyring


@functools.cache
def _warn_keyring_missing(message: str) -> None:
    """Log the missing keyring extra once per process, not once per unset key."""
    from drrepo.log import logger

    logger.warning(f"{message}; keys in the OS keyring are not read")


def _keyring_secret(name: str) -> str:
    """`name` from the OS keyring, or "" when it holds none or can't be read (a
    locked or missing backend only loses the key, never the run). Without the
    optional extra every command would otherwise fail, including `drrepo keys
    unset` and `drrepo config`, the ones that turn USE_KEYRING off again."""
    try:
        keyring = keyring_module()
    except ConfigurationError as e:
        _warn_keyring_missing(str(e))
        return ""
    try:
        return (keyring.get_password(KEYRING_SERVICE, name) or "").strip()
    except Exception as e:  # keyring.errors.KeyringError, a backend's own errors
        from drrepo.log import logger

        logger.warning(f"OS keyring not read for {name} ({type(e).__name__})")
        return ""


# Values normalized after reading, so `MODEL_PROVIDER=OpenAI` works.
_NORMALIZE = {
    "model_provider": str.lower,
    "fallback_provider": str.lower,
    "log_level": str.upper,
    "log_format": str.lower,
    "store_backend": str.lower,
    "tui_theme": str.lower,
    "scanner_isolation": str.lower,
}

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def _plain(value: Any) -> Any:
    return tuple(value) if isinstance(value, list) else value


def _load_defaults() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The file's settings (sections flattened) and its per-provider tables."""
    text = resources.files("drrepo").joinpath(DEFAULTS_FILE).read_text(encoding="utf-8")
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigurationError(f"{DEFAULTS_FILE}: {e}") from e
    providers = data.pop("providers", {})
    settings: dict[str, Any] = {}
    for section, table in data.items():
        if not isinstance(table, dict):
            raise ConfigurationError(f"{DEFAULTS_FILE}: {section!r} must be a [section]")
        for key, value in table.items():
            if key in settings:
                raise ConfigurationError(f"{DEFAULTS_FILE}: {key!r} is set twice")
            settings[key] = _plain(value)
    profiles = {
        name: {key: _plain(value) for key, value in table.items()}
        for name, table in providers.items()
    }
    return settings, profiles


_DEFAULTS, _PROVIDER_DEFAULTS = _load_defaults()


# Settings some `[providers.<name>]` table sets: they follow the provider when it changes.
PROVIDER_SETTINGS = frozenset(name for table in _PROVIDER_DEFAULTS.values() for name in table)
# Settings that name one provider's models or API: cleared when the provider changes.
PROVIDER_MODEL_SETTINGS = (
    "model_name_planner",
    "model_name_narrative",
    "model_name_investigation",
    "model_name_critic",
    "structured_output_method",
)


def provider_default(provider: str, name: str) -> Any:
    """What setting `name` is for `provider` when nothing sets it: the provider's
    `[providers.<name>]` table, else `defaults.toml`."""
    return _PROVIDER_DEFAULTS.get(provider, {}).get(name, _DEFAULTS[name])


def local_env_file(env_file: str | Path) -> Path:
    """The `.env.local` beside `env_file`: loaded first, so its values win."""
    path = Path(env_file)
    return path.with_name(path.name + ".local")


DEFAULT_ENV_FILE = ".env"


def user_env_file() -> Path:
    """The per-user `.env` (`%LOCALAPPDATA%\\drrepo` on Windows, `~/.config/drrepo` on
    Linux: `drrepo.paths`), read in every folder under the folder's own files."""
    return paths.user_config_dir() / DEFAULT_ENV_FILE


def resolve_env_file(env_file: str) -> str:
    """The env file to use (and save to) for `--env-file env_file`.

    An explicit path is kept. The default `.env` is kept when the current folder has a
    `.env` or `.env.local`; otherwise it becomes the per-user file, so saves from a
    folder without one go there. The per-user pair is read in every folder anyway,
    under the folder's own files (`Config.from_env`).
    """
    if env_file != DEFAULT_ENV_FILE:
        return env_file
    here = Path(DEFAULT_ENV_FILE)
    if here.is_file() or local_env_file(here).is_file():
        return env_file
    return str(user_env_file())


def _default(name: str) -> Any:
    try:
        return _DEFAULTS[name]
    except KeyError:
        raise ConfigurationError(f"{DEFAULTS_FILE} has no {name!r} setting") from None


def _env_str(name: str, default: str) -> str:
    return os.getenv(name, default).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigurationError(f"{name}={raw!r} is not a boolean (use true/false)")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as e:
        raise ConfigurationError(f"{name}={raw!r} is not an integer") from e


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError as e:
        raise ConfigurationError(f"{name}={raw!r} is not a number") from e


def _env_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """Comma-separated values, stripped; empty entries dropped."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return tuple(v.strip() for v in raw.split(",") if v.strip())


def _env_value(name: str, default: Any) -> Any:
    """`name` from the environment, parsed like `default` (bool before int: bool is an int)."""
    if isinstance(default, bool):
        return _env_bool(name, default)
    if isinstance(default, int):
        return _env_int(name, default)
    if isinstance(default, float):
        return _env_float(name, default)
    if isinstance(default, tuple):
        return _env_list(name, default)
    return _env_str(name, default)


@dataclass(frozen=True)
class Config:
    """Application configuration. Build via `Config.from_env()` or directly for tests.

    Defaults (and what each setting does) are in `defaults.toml`."""

    # [secrets]
    use_keyring: bool = _default("use_keyring")

    # API keys (kept out of repr, so a logged or printed Config never shows them)
    groq_api_key: str = field(default="", repr=False)
    openai_api_key: str = field(default="", repr=False)
    anthropic_api_key: str = field(default="", repr=False)
    openrouter_api_key: str = field(default="", repr=False)
    github_token: str = field(default="", repr=False)

    # [llm]
    model_provider: str = _default("model_provider")
    model_name: str = _default("model_name")
    model_name_planner: str = _default("model_name_planner")
    model_name_narrative: str = _default("model_name_narrative")
    model_name_investigation: str = _default("model_name_investigation")
    model_name_critic: str = _default("model_name_critic")
    fallback_provider: str = _default("fallback_provider")
    fallback_model_name: str = _default("fallback_model_name")
    ollama_base_url: str = _default("ollama_base_url")
    openai_base_url: str = _default("openai_base_url")
    structured_output_method: str = _default("structured_output_method")
    temperature: float = _default("temperature")
    max_tokens: int = _default("max_tokens")
    llm_request_timeout_seconds: int = _default("llm_request_timeout_seconds")

    # [logging]
    log_level: str = _default("log_level")
    log_format: str = _default("log_format")

    # [clone]
    clone_timeout_seconds: int = _default("clone_timeout_seconds")
    clone_max_size_mb: int = _default("clone_max_size_mb")
    clone_cache_ttl_seconds: int = _default("clone_cache_ttl_seconds")
    clone_cache_max_mb: int = _default("clone_cache_max_mb")
    clone_cache_dir: str = _default("clone_cache_dir")

    # [scanners]
    enable_scanner_limits: bool = _default("enable_scanner_limits")
    scanner_file_size_mb: int = _default("scanner_file_size_mb")
    scanner_memory_mb: int = _default("scanner_memory_mb")
    collector_timeout_seconds: int = _default("collector_timeout_seconds")
    scanner_isolation: str = _default("scanner_isolation")
    scanner_container_runtime: str = _default("scanner_container_runtime")
    scanner_image: str = _default("scanner_image")
    scanner_network_tools: tuple[str, ...] = _default("scanner_network_tools")

    # [collectors]
    enable_semgrep: bool = _default("enable_semgrep")
    enable_bandit: bool = _default("enable_bandit")
    enable_dependency_audit: bool = _default("enable_dependency_audit")
    enable_license_audit: bool = _default("enable_license_audit")
    enable_maintenance_audit: bool = _default("enable_maintenance_audit")
    enable_complexity_metrics: bool = _default("enable_complexity_metrics")
    enable_workflow_audit: bool = _default("enable_workflow_audit")
    enable_dockerfile_audit: bool = _default("enable_dockerfile_audit")
    enable_scorecard: bool = _default("enable_scorecard")
    scan_history_commits: int = _default("scan_history_commits")
    license_deny: tuple[str, ...] = _default("license_deny")
    license_allow: tuple[str, ...] = _default("license_allow")

    # [investigation]
    enable_deep_investigation: bool = _default("enable_deep_investigation")
    enable_llm_judgment: bool = _default("enable_llm_judgment")
    enable_agent_critic: bool = _default("enable_agent_critic")
    enable_suggested_fixes: bool = _default("enable_suggested_fixes")
    max_suggested_fixes: int = _default("max_suggested_fixes")
    max_tool_calls_per_investigator: int = _default("max_tool_calls_per_investigator")
    max_agent_issues_per_category: int = _default("max_agent_issues_per_category")
    investigator_timeout_seconds: int = _default("investigator_timeout_seconds")
    llm_max_parallel_investigations: int = _default("llm_max_parallel_investigations")
    investigation_context_tokens: int = _default("investigation_context_tokens")

    # [circuit_breaker]
    enable_llm_circuit_breaker: bool = _default("enable_llm_circuit_breaker")
    llm_circuit_breaker_threshold: int = _default("llm_circuit_breaker_threshold")
    llm_circuit_breaker_timeout_seconds: int = _default("llm_circuit_breaker_timeout_seconds")

    # [budget]
    enable_llm_budget_tracking: bool = _default("enable_llm_budget_tracking")
    llm_token_budget_per_run: int = _default("llm_token_budget_per_run")
    enforce_llm_token_budget: bool = _default("enforce_llm_token_budget")
    llm_daily_token_limit: int = _default("llm_daily_token_limit")
    estimated_tokens_per_deep_investigation: int = _default(
        "estimated_tokens_per_deep_investigation"
    )
    estimated_tokens_per_summary: int = _default("estimated_tokens_per_summary")
    llm_cost_per_million_tokens: float = _default("llm_cost_per_million_tokens")

    # [cache]
    enable_dependency_lookup_cache: bool = _default("enable_dependency_lookup_cache")
    persist_dependency_cache: bool = _default("persist_dependency_cache")
    dependency_cache_ttl_seconds: int = _default("dependency_cache_ttl_seconds")
    dependency_cache_max_entries: int = _default("dependency_cache_max_entries")

    # [suppressions]
    suppressions_file: str = _default("suppressions_file")
    trust_repo_suppressions: bool = _default("trust_repo_suppressions")

    # [store]
    enable_score_history: bool = _default("enable_score_history")
    store_backend: str = _default("store_backend")
    store_path: str = _default("store_path")
    data_dir: str = _default("data_dir")

    # [tui]
    tui_theme: str = _default("tui_theme")

    def __post_init__(self) -> None:
        """Reject values that would only fail later, deep inside a run.

        Raises:
            ConfigurationError: naming the offending setting by its env var.
        """
        problems: list[str] = []
        if self.model_provider not in SUPPORTED_PROVIDERS:
            problems.append(
                f"MODEL_PROVIDER={self.model_provider!r} is not supported "
                f"(choose one of: {', '.join(SUPPORTED_PROVIDERS)})"
            )
        if self.fallback_provider and self.fallback_provider not in SUPPORTED_PROVIDERS:
            problems.append(
                f"FALLBACK_PROVIDER={self.fallback_provider!r} is not supported "
                f"(choose one of: {', '.join(SUPPORTED_PROVIDERS)}, or leave it empty)"
            )
        if self.store_backend not in STORE_BACKENDS:
            problems.append(
                f"STORE_BACKEND={self.store_backend!r} is not one of {', '.join(STORE_BACKENDS)}"
            )
        if self.scanner_isolation not in SCANNER_ISOLATIONS:
            problems.append(
                f"SCANNER_ISOLATION={self.scanner_isolation!r} is not one of "
                f"{', '.join(SCANNER_ISOLATIONS)}"
            )
        if self.structured_output_method not in STRUCTURED_OUTPUT_METHODS:
            problems.append(
                f"STRUCTURED_OUTPUT_METHOD={self.structured_output_method!r} is not one of "
                f"{', '.join(m for m in STRUCTURED_OUTPUT_METHODS if m)} (or empty)"
            )
        if self.openai_base_url and self.model_provider == "openai" and not self.model_name:
            problems.append(
                "OPENAI_BASE_URL is set: also set MODEL_NAME to a model that endpoint serves"
            )
        if self.log_format not in ("text", "json"):
            problems.append(f"LOG_FORMAT={self.log_format!r} is not text or json")
        if self.log_level not in LOG_LEVELS:
            problems.append(f"LOG_LEVEL={self.log_level!r} is not one of {', '.join(LOG_LEVELS)}")
        if not 0.0 <= self.temperature <= 2.0:
            problems.append(f"TEMPERATURE={self.temperature} must be between 0 and 2")
        for f in fields(self):
            value = getattr(self, f.name)
            if f.name in _MUST_BE_POSITIVE and value < 1:
                problems.append(f"{f.name.upper()}={value} must be at least 1")
            elif f.name in _MUST_BE_NON_NEGATIVE and value < 0:
                problems.append(f"{f.name.upper()}={value} must not be negative")
        if problems:
            raise ConfigurationError("; ".join(problems))

    @classmethod
    def from_env(cls, env_file: str | None = ".env") -> Config:
        """Load configuration from environment variables (and `env_file` if present)
        over the defaults in `defaults.toml`.

        This is the ONE place that touches `os.environ` -- call it once at a
        real entrypoint, then pass the resulting `Config` down explicitly.

        Raises:
            ConfigurationError: a variable is set but can't be parsed, or its
                value is out of range (see `__post_init__`).
        """
        return cls.from_env_with_sources(env_file)[0]

    @classmethod
    def from_env_with_sources(cls, env_file: str | None = ".env") -> tuple[Config, dict[str, str]]:
        """`from_env()`, plus which layer set each field: `environment`, the
        `.env.local` or `.env` file's name, `[providers.<name>]`, or `defaults.toml`
        (for `drrepo config`)."""
        from dotenv import dotenv_values, load_dotenv

        already = set(os.environ)
        files: list[tuple[str, set[str]]] = []
        if env_file:
            # `.env.local` (machine-specific secrets, never committed) wins over `.env`,
            # and both over the per-user pair under them; real environment variables win
            # over every file (load_dotenv never overrides).
            user = user_env_file()
            seen: set[Path] = set()
            for path in (local_env_file(env_file), Path(env_file), local_env_file(user), user):
                if path.is_file() and (where := path.absolute()) not in seen:
                    seen.add(where)
                    files.append((str(path), set(dotenv_values(path))))
                    load_dotenv(path)

        provider = _env_str("MODEL_PROVIDER", _DEFAULTS["model_provider"]).lower()
        provider_table = _PROVIDER_DEFAULTS.get(provider, {})
        defaults = {**_DEFAULTS, **provider_table}

        use_keyring = _env_value("USE_KEYRING", defaults["use_keyring"])

        def source(names: tuple[str, ...], field_name: str) -> str:
            present = [name for name in names if os.environ.get(name, "").strip()]
            if not present:
                if field_name in _SECRETS:
                    return "keyring" if values.get(field_name) else "not set"
                return f"[providers.{provider}]" if field_name in provider_table else DEFAULTS_FILE
            if present[0] in already:
                return "environment"
            return next((path for path, keys in files if present[0] in keys), "environment")

        values: dict[str, Any] = {}
        sources: dict[str, str] = {}
        for f in fields(cls):
            if f.name in _SECRETS:
                values[f.name] = next(
                    (v for name in _SECRETS[f.name] if (v := _env_str(name, ""))), ""
                )
                if not values[f.name] and use_keyring:
                    values[f.name] = _keyring_secret(_SECRETS[f.name][0])
                sources[f.name] = source(_SECRETS[f.name], f.name)
                continue
            value = _env_value(f.name.upper(), defaults[f.name])
            values[f.name] = _NORMALIZE[f.name](value) if f.name in _NORMALIZE else value
            sources[f.name] = source((f.name.upper(),), f.name)
        return cls(**values), sources

    def model_for(self, role: str | None = None) -> str:
        """The model for `role` (one of LLM_ROLES), else MODEL_NAME, else the provider default."""
        by_role = {
            "planner": self.model_name_planner,
            "narrative": self.model_name_narrative,
            "investigation": self.model_name_investigation,
            "critic": self.model_name_critic,
        }
        return by_role.get(role or "") or self.model_name or DEFAULT_MODELS[self.model_provider]

    def structured_method(self) -> str:
        """How structured outputs are requested ("" = the provider's default).
        OpenAI-compatible endpoints (OpenRouter included) default to function calling:
        many of the models behind them lack `json_schema`."""
        if self.structured_output_method:
            return self.structured_output_method
        if self.model_provider == "openrouter" or (
            self.model_provider == "openai" and self.openai_base_url
        ):
            return "function_calling"
        return ""

    def models_by_role(self) -> dict[str, str]:
        return {role: self.model_for(role) for role in LLM_ROLES}

    def secret_values(self) -> list[str]:
        """Every API key and token set in this configuration (for `log.register_secrets`)."""
        return [value for name in _SECRETS if (value := getattr(self, name))]

    def api_key(self) -> str:
        """The API key for the configured provider ("" for keyless providers like Ollama)."""
        return {
            "groq": self.groq_api_key,
            "openai": self.openai_api_key,
            "anthropic": self.anthropic_api_key,
            "openrouter": self.openrouter_api_key,
        }.get(self.model_provider, "")

    def with_provider(self, provider: str, model: str = "") -> Config:
        """This configuration with `provider` (and `model`, "" = its default) as the
        LLM provider, as if MODEL_PROVIDER had named it from the start.

        A setting still at the old provider's default takes the new provider's
        (`[providers.<name>]`: Groq's free-tier limits must neither follow a switch
        away from Groq nor be missing after a switch to it); one set to anything
        else was chosen and is kept. Per-role models and the structured-output
        method name the old provider's models, so a change of provider clears them.

        Raises:
            ConfigurationError: an unsupported provider (`__post_init__`).
        """
        provider = provider.strip().lower()
        changes: dict[str, Any] = {"model_provider": provider, "model_name": model.strip()}
        if provider != self.model_provider:
            changes.update(dict.fromkeys(PROVIDER_MODEL_SETTINGS, ""))
            for name in PROVIDER_SETTINGS:
                if getattr(self, name) == provider_default(self.model_provider, name):
                    changes[name] = provider_default(provider, name)
        return dataclasses.replace(self, **changes)

    def with_fallback(self, provider: str, model: str = "") -> Config:
        """This configuration with FALLBACK_PROVIDER `provider` ("" = none) and its model.

        Raises:
            ConfigurationError: an unsupported provider (`__post_init__`).
        """
        provider = provider.strip().lower()
        return dataclasses.replace(
            self, fallback_provider=provider, fallback_model_name=model.strip() if provider else ""
        )

    def fallback_config(self) -> Config | None:
        """This configuration with FALLBACK_PROVIDER as the provider (one model for
        every role), or None without a usable fallback: none set, the same provider
        and model as the primary, or no key for it."""
        if not self.fallback_provider:
            return None
        try:
            # Its own provider's defaults (Groq's free-tier limits, say), like a primary.
            fallback = dataclasses.replace(
                self.with_provider(self.fallback_provider, self.fallback_model_name),
                model_name_planner="",
                model_name_narrative="",
                model_name_investigation="",
                model_name_critic="",
                fallback_provider="",
                fallback_model_name="",
                structured_output_method="",
            )
        except ConfigurationError:
            return None  # e.g. an OPENAI_BASE_URL fallback without a model name
        if fallback.model_provider != self.model_provider:
            # LLM_DAILY_TOKEN_LIMIT is the primary provider's quota; another has its own.
            fallback = dataclasses.replace(
                fallback,
                llm_daily_token_limit=provider_default(
                    fallback.model_provider, "llm_daily_token_limit"
                ),
            )
        if fallback.validate_for_llm():
            return None
        if (
            fallback.model_provider == self.model_provider
            and fallback.model_for() == self.model_for()
        ):
            return None
        return fallback

    def validate_for_llm(self) -> list[str]:
        """Return the missing required keys for the configured LLM provider.

        Empty list means valid (Ollama needs no key). Never raises, so callers decide.
        """
        if self.model_provider == "ollama":
            return []
        if not self.api_key():
            return [f"{self.model_provider.upper()}_API_KEY"]
        return []


# Field names double as env var names (upper-cased) in validation messages.
_MUST_BE_POSITIVE = frozenset(
    {
        "max_tokens",
        "llm_request_timeout_seconds",
        "clone_timeout_seconds",
        "clone_max_size_mb",
        "collector_timeout_seconds",
        "max_tool_calls_per_investigator",
        "max_agent_issues_per_category",
        "max_suggested_fixes",
        "investigator_timeout_seconds",
        "llm_circuit_breaker_threshold",
        "estimated_tokens_per_deep_investigation",
        "estimated_tokens_per_summary",
        "investigation_context_tokens",
        "clone_cache_max_mb",
        "dependency_cache_ttl_seconds",
        "dependency_cache_max_entries",
    }
)
_MUST_BE_NON_NEGATIVE = frozenset(
    {
        "llm_circuit_breaker_timeout_seconds",
        "llm_token_budget_per_run",
        "llm_daily_token_limit",
        "scan_history_commits",
        "llm_max_parallel_investigations",
        "clone_cache_ttl_seconds",
        "scanner_file_size_mb",
        "scanner_memory_mb",
        "llm_cost_per_million_tokens",
    }
)
_TYPES: dict[str, tuple[type, ...]] = {
    "str": (str,),
    "int": (int,),
    "float": (int, float),
    "bool": (bool,),
    "tuple[str, ...]": (tuple,),
}


def _check_defaults() -> None:
    """`defaults.toml` sets exactly the non-secret settings, each with the right type,
    and its provider tables name known providers and settings."""
    settings = {f.name: str(f.type) for f in fields(Config) if f.name not in _SECRETS}
    problems = [f"unknown setting {k!r}" for k in _DEFAULTS.keys() - settings.keys()]
    for name, table in _PROVIDER_DEFAULTS.items():
        if name not in SUPPORTED_PROVIDERS:
            problems.append(f"[providers.{name}] is not a supported provider")
        problems += [
            f"[providers.{name}] unknown setting {k!r}" for k in table.keys() - settings.keys()
        ]
    tables = [("", _DEFAULTS)]
    tables += [(f"[providers.{p}] ", t) for p, t in _PROVIDER_DEFAULTS.items()]
    for source, table in tables:
        for key, value in table.items():
            expected = _TYPES.get(settings.get(key, ""), ())
            is_bool = isinstance(value, bool)
            if expected and (not isinstance(value, expected) or (is_bool and bool not in expected)):
                problems.append(f"{source}{key} = {value!r} should be {settings[key]}")
    if problems:
        raise ConfigurationError(f"{DEFAULTS_FILE}: " + "; ".join(problems))


_check_defaults()
