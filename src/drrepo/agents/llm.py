"""LLM client construction, the per-run token budget, and the one guarded call
path every agent uses.

`LLMRuntime` bundles the chat model with the run's circuit breaker and token
budget, so each call site doesn't re-implement "retry, but not past an open
breaker, and record usage". Layering (load-bearing, see docs/architecture.md):

    breaker.call( retry_with_backoff( client.invoke ) )

The breaker wraps the retry loop, not the other way around: retries absorb a
single transient blip inside one logical call, while the breaker stops *new*
logical calls once failures are sustained. Nesting retry outside the breaker
would make every attempt pay full backoff against an already-open circuit.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from drrepo.config import OPENROUTER_BASE_URL, Config
from drrepo.errors import BudgetExhaustedError, CircuitOpenError, ConfigurationError
from drrepo.log import logger
from drrepo.resilience import (
    CircuitBreaker,
    is_account_error,
    is_daily_quota_error,
    is_retryable_llm_error,
    retry_with_backoff,
)

# -------------------------------------------------------------- budget ---
# Token counts are approximate: real usage is read from provider metadata when
# present, otherwise estimated at ~4 characters per token. The budget makes
# shallow/deep planning cost-aware; the pipeline reserves it *before* the
# parallel fan-out (see pipeline.py). Built after a live Groq 413 "tokens per
# day" failure.

_CHARS_PER_TOKEN_ESTIMATE = 4


def estimate_tokens(text: str) -> int:
    """Rough token estimate for text that hasn't been sent to the LLM yet."""
    return max(1, len(text) // _CHARS_PER_TOKEN_ESTIMATE)


def extract_actual_tokens(response: Any) -> int | None:
    """Real total-token usage from an LLM response, or None if not reported.

    Returns None -- not 0 -- when absent, so callers fall back to an estimate.
    The `isinstance(..., dict)` checks are load-bearing: a plain
    `unittest.mock.Mock()` auto-vivifies attributes, so without them an
    unconfigured test double reads as "usage present" and then crashes.
    """
    usage = getattr(response, "usage_metadata", None)
    if isinstance(usage, dict) and usage.get("total_tokens"):
        return int(usage["total_tokens"])

    response_metadata = getattr(response, "response_metadata", None)
    if isinstance(response_metadata, dict):
        token_usage = response_metadata.get("token_usage")
        if isinstance(token_usage, dict) and token_usage.get("total_tokens"):
            return int(token_usage["total_tokens"])

    return None


_STATUS_REASONS = {
    400: "the provider rejected the request",
    401: "the provider rejected the API key",
    402: "the provider account is out of credits",
    403: "the provider refused access",
    404: "the provider doesn't offer this model",
    413: "the request is larger than the provider's per-request limit",
    429: "rate limited by the provider",
}


def describe_llm_error(error: BaseException) -> str:
    """A short, shareable reason for a failed LLM call. Reports end up in pull requests,
    so the provider's raw message (account and organization ids) stays in the log."""
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(status, int):
        reason = _STATUS_REASONS.get(status, "the provider failed")
        if is_daily_quota_error(error):
            reason = "the provider's daily quota is used up"
        return f"{type(error).__name__} (HTTP {status}): {reason}"
    return f"{type(error).__name__}: {str(error)[:200]}"


def log_llm_failure(what: str, error: BaseException, *, level: int = logging.WARNING) -> None:
    """Log a failed LLM call: the short reason at `level`, the provider's raw message
    at INFO. The CLI console shows WARNING and up, and is often a CI log, so account
    and organization ids in raw provider errors reach only the log file."""
    logger.log(level, f"{what}: {describe_llm_error(error)}")
    logger.info(f"{what}: raw provider error: {error!r}")


class TokenBudget:
    """Accumulates token usage for one workflow run. Safe to share across threads.

    Usage is also kept per label ("planner", "critic", "investigation:security",
    ...), so a report shows where the tokens went and the next run can size its
    deep investigations from what they really cost (see `report.history`).
    """

    def __init__(self, max_tokens: int, *, enforced: bool = False):
        self.max_tokens = max_tokens
        # Enforced: `can_afford` refuses what the remaining budget can't cover, so
        # no LLM call starts past it. Otherwise the budget only sizes the plan.
        self.enforced = enforced
        self._used = 0
        self._by_label: dict[str, int] = {}
        self._lock = threading.Lock()
        # Told (used, max_tokens) after every record: the terminal UI's live meter.
        # Called on the recording thread, outside the lock; it must not raise.
        self.listener: Callable[[int, int], None] | None = None

    def remaining(self) -> int:
        with self._lock:
            return max(0, self.max_tokens - self._used)

    def affordable_count(self, cost_each: int, reserve: int = 0) -> int:
        """How many operations of `cost_each` tokens the remaining budget covers,
        after setting `reserve` tokens aside for other calls."""
        if cost_each <= 0:
            return 0
        return max(0, self.remaining() - reserve) // cost_each

    def can_afford(self, tokens: int) -> bool:
        """Whether a call expected to cost `tokens` may start (always, unless enforced).

        Parallel categories check and record separately, so concurrent calls can
        overshoot by at most one call each."""
        return not self.enforced or self.remaining() >= tokens

    def record(self, tokens: int, label: str = "other") -> None:
        """Add to the running total and to `label`'s line. Zero/negative values are ignored."""
        if tokens <= 0:
            return
        with self._lock:
            self._used += tokens
            self._by_label[label] = self._by_label.get(label, 0) + tokens
            used = self._used
        if self.listener is not None:
            try:
                self.listener(used, self.max_tokens)
            except Exception as e:  # a display hook must never fail an LLM call
                logger.debug(f"token listener failed: {type(e).__name__}: {e}")

    def used_by(self, label: str) -> int:
        with self._lock:
            return self._by_label.get(label, 0)

    def usage(self) -> dict[str, Any]:
        with self._lock:
            return {
                "used_tokens": self._used,
                "max_tokens": self.max_tokens,
                "remaining_tokens": max(0, self.max_tokens - self._used),
                "by_label": dict(sorted(self._by_label.items())),
            }


# -------------------------------------------------------------- client ---


def _optional_import(module: str, extra: str) -> Any:
    import importlib

    try:
        return importlib.import_module(module)
    except ImportError as e:
        raise ConfigurationError(
            f"MODEL_PROVIDER needs the optional '{extra}' extra: uv sync --extra {extra} "
            f"in the checkout, `uv run poe install` again for the global drrepo "
            f"(or pip install 'drrepo[{extra}]')"
        ) from e


def build_chat_model(config: Config, model: str | None = None) -> Any:
    """Construct the LangChain chat model for the configured provider.

    `model` defaults to `config.model_for()`. SDK retries are always off: retries
    are ours (`retry_with_backoff`), layered inside the circuit breaker.
    """
    from pydantic import SecretStr

    model = model or config.model_for()
    if config.model_provider == "groq":
        from langchain_groq import ChatGroq

        return ChatGroq(
            model=model,
            temperature=config.temperature,
            max_tokens=config.max_tokens,
            timeout=config.llm_request_timeout_seconds,
            max_retries=0,  # retries are ours (see retry_with_backoff), not the SDK's
            api_key=SecretStr(config.groq_api_key),
        )
    if config.model_provider == "openai":
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            model=model,
            temperature=config.temperature,
            max_completion_tokens=config.max_tokens,
            timeout=config.llm_request_timeout_seconds,
            max_retries=0,
            api_key=SecretStr(config.openai_api_key),
            # Any OpenAI-compatible endpoint; None is api.openai.com.
            base_url=config.openai_base_url or None,
        )
    if config.model_provider == "openrouter":
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            model=model,
            temperature=config.temperature,
            max_completion_tokens=config.max_tokens,
            timeout=config.llm_request_timeout_seconds,
            max_retries=0,
            api_key=SecretStr(config.openrouter_api_key),
            base_url=OPENROUTER_BASE_URL,
        )
    if config.model_provider == "anthropic":
        anthropic = _optional_import("langchain_anthropic", "anthropic")
        return anthropic.ChatAnthropic(
            model=model,
            temperature=config.temperature,
            max_tokens=config.max_tokens,
            timeout=config.llm_request_timeout_seconds,
            max_retries=0,
            api_key=SecretStr(config.anthropic_api_key),
        )
    if config.model_provider == "ollama":
        ollama = _optional_import("langchain_ollama", "ollama")
        return ollama.ChatOllama(
            model=model,
            temperature=config.temperature,
            num_predict=config.max_tokens,
            base_url=config.ollama_base_url,
            client_kwargs={"timeout": config.llm_request_timeout_seconds},
        )
    # Unreachable: Config.__post_init__ rejects unknown providers.
    raise ValueError(f"Unsupported model provider: {config.model_provider!r}")  # pragma: no cover


# Every LLM call's retry policy (the breaker sits outside it, see LLMRuntime.guarded).
# A rate limit's retry-after is honored up to max_delay: on Groq's free tier a
# per-minute window takes up to a minute to drain.
_llm_retry = retry_with_backoff(
    max_retries=2, initial_delay=2.0, max_delay=60.0, should_retry=is_retryable_llm_error
)


@_llm_retry
def _invoke_with_retry(runnable: Any, messages: Any) -> Any:
    return runnable.invoke(messages)


FALLBACK_LABEL = "fallback:"


@dataclass
class LLMRuntime:
    """The chat model plus the run's shared breaker and budget (either may be None).

    `fallback` is a second provider's runtime (FALLBACK_PROVIDER). It shares the
    budget, has its own breaker, and records under `fallback:<label>`. A call goes
    to it when this runtime has no client, its breaker is open, or the provider
    refused the account (`is_account_error`: daily quota, no credits, bad key),
    which also trips this breaker so later calls skip the primary at once.
    """

    client: Any  # None means "no LLM configured": callers skip LLM work entirely
    breaker: CircuitBreaker | None = None
    budget: TokenBudget | None = None
    # Optional per-role clients (config.LLM_ROLES); roles without one use `client`.
    role_clients: dict[str, Any] = field(default_factory=dict)
    # The budget line this runtime's usage is recorded under.
    label: str = "other"
    # Most completion tokens per call (config.max_tokens): what a call may cost on
    # top of its prompt, when checking that the budget can cover it.
    max_tokens: int = 0
    # with_structured_output's `method` ("" = the provider's default).
    structured_method: str = ""
    fallback: LLMRuntime | None = None
    # The provider `client` talks to ("" = the configured MODEL_PROVIDER).
    provider: str = ""

    @property
    def available(self) -> bool:
        return self.client is not None or (self.fallback is not None and self.fallback.available)

    @property
    def is_fallback(self) -> bool:
        """Whether this is the FALLBACK_PROVIDER's runtime (its usage is labelled so)."""
        return self.label.startswith(FALLBACK_LABEL)

    def _primary_usable(self) -> bool:
        return self.client is not None and not (
            self.breaker is not None and self.breaker.is_rejecting()
        )

    def active(self) -> LLMRuntime:
        """The runtime the next call should use: this one, or its fallback when this
        provider can't serve it. For callers that drive the client themselves (the
        tool-calling investigator)."""
        if self._primary_usable() or self.fallback is None or not self.fallback.available:
            return self
        return self.fallback.active()

    def _falls_back(self, error: Exception) -> bool:
        if self.fallback is None or not self.fallback.available:
            return False
        if is_account_error(error):
            if self.breaker is not None:
                self.breaker.trip()
            log_llm_failure(f"{self.label}: switching to the fallback provider", error)
            return True
        return isinstance(error, CircuitOpenError)

    def fallback_for(self, error: BaseException | None) -> LLMRuntime | None:
        """The runtime to retry on after `error` ended a call this runtime drove
        itself (the investigator's agent loop), or None to give up.

        As for `complete`: an account refusal (which also trips this breaker) or
        an open breaker moves to the fallback provider; anything else does not.
        """
        if self.fallback is None or not isinstance(error, Exception):
            return None
        return self.fallback.active() if self._falls_back(error) else None

    def for_role(self, role: str, label: str | None = None) -> LLMRuntime:
        """The runtime for one role, recording usage under `label` (default: the role).

        It shares this run's breaker and budget, so routing roles to different
        models can't hide an outage or double the spend. Without a base client (no
        LLM, or the daily limit is spent) no role gets one either.
        """
        label = label or role
        fallback = None
        if self.fallback is not None:
            fallback = self.fallback.for_role(role, label=FALLBACK_LABEL + label)
        return LLMRuntime(
            client=None if self.client is None else self.role_clients.get(role, self.client),
            breaker=self.breaker,
            budget=self.budget,
            label=label,
            max_tokens=self.max_tokens,
            structured_method=self.structured_method,
            fallback=fallback,
            provider=self.provider,
        )

    def guarded(self, func: Any, *args: Any, **kwargs: Any) -> Any:
        """Run `func` under the circuit breaker (if any)."""
        if self.breaker is None:
            return func(*args, **kwargs)
        return self.breaker.call(func, *args, **kwargs)

    def call_estimate(self, prompt_text: str) -> int:
        """What one call with this prompt may cost: the prompt plus a full reply."""
        return estimate_tokens(prompt_text) + self.max_tokens

    def check_budget(self, tokens: int) -> None:
        """Refuse a call the run's budget can't cover (only when the budget is enforced).

        Raises:
            BudgetExhaustedError: before any provider request, so the breaker never sees it.
        """
        if self.budget is not None and not self.budget.can_afford(tokens):
            raise BudgetExhaustedError(
                f"the run's token budget is spent ({self.budget.remaining()} of "
                f"{self.budget.max_tokens} tokens left, this call needs about {tokens})"
            )

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        """One system+user chat completion; returns the text content.

        Raises whatever the provider raised (after retries), `CircuitOpenError` if
        the breaker is open, or `BudgetExhaustedError` if the budget can't cover it
        (after trying the fallback provider, when there is one and it applies).
        """
        if not self._primary_usable() and self.fallback is not None and self.fallback.available:
            return self.fallback.complete(system_prompt, user_prompt)
        try:
            return self._complete(system_prompt, user_prompt)
        except Exception as e:
            if self.fallback is None or not self._falls_back(e):
                raise
            return self.fallback.complete(system_prompt, user_prompt)

    def structured(self, schema: type, system_prompt: str, user_prompt: str) -> Any:
        """A structured-output call returning an instance of the pydantic `schema`.

        Raises like `complete`, or the parser's error when the reply doesn't fit `schema`.
        """
        if not self._primary_usable() and self.fallback is not None and self.fallback.available:
            return self.fallback.structured(schema, system_prompt, user_prompt)
        try:
            return self._structured(schema, system_prompt, user_prompt)
        except Exception as e:
            if self.fallback is None or not self._falls_back(e):
                raise
            return self.fallback.structured(schema, system_prompt, user_prompt)

    def _complete(self, system_prompt: str, user_prompt: str) -> str:
        from langchain_core.messages import HumanMessage, SystemMessage

        self.check_budget(self.call_estimate(system_prompt + user_prompt))
        messages = [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
        response = self.guarded(_invoke_with_retry, self.client, messages)
        content = str(getattr(response, "content", response))
        self.record_usage(response, system_prompt + user_prompt + content)
        return content.strip()

    def _structured(self, schema: type, system_prompt: str, user_prompt: str) -> Any:
        from langchain_core.messages import HumanMessage, SystemMessage

        self.check_budget(self.call_estimate(system_prompt + user_prompt))
        options: dict[str, Any] = {"include_raw": True}
        if self.structured_method:
            options["method"] = self.structured_method
        runnable = self.client.with_structured_output(schema, **options)
        messages = [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)]
        prompt_text = system_prompt + user_prompt

        @_llm_retry
        def attempt() -> Any:
            # include_raw gives {"raw": AIMessage, "parsed": ..., "parsing_error": ...}:
            # the raw message carries the real usage. Each attempt is recorded, a reply
            # that doesn't fit `schema` included, and raising its error inside the
            # retry loop retries it as before. Anything else is the parsed object.
            result = runnable.invoke(messages)
            if not (isinstance(result, dict) and "parsed" in result):
                self.record_usage(None, prompt_text + str(result))
                return result
            raw, parsed = result.get("raw"), result.get("parsed")
            self.record_usage(raw, prompt_text + str(parsed or raw or ""))
            error = result.get("parsing_error")
            if error is not None:
                raise error if isinstance(error, BaseException) else ValueError(str(error))
            if parsed is None:
                raise ValueError(f"the model returned no {schema.__name__}")
            return parsed

        return self.guarded(attempt)

    def record_usage(self, response: Any, fallback_text: str) -> None:
        if self.budget is None:
            return
        tokens = extract_actual_tokens(response) if response is not None else None
        self.budget.record(
            tokens if tokens is not None else estimate_tokens(fallback_text), self.label
        )
