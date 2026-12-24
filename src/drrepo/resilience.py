"""Failure handling for calls to flaky external services: a circuit breaker and a
retry decorator.

Composition used for every LLM call (see `agents/llm.py`):

    breaker.call( retry_with_backoff(client.invoke) )

The breaker wraps the retry loop, never the reverse: retries absorb one
transient blip inside a logical call, the breaker stops *new* logical calls
once failures are sustained. With retry outside, every attempt would pay full
backoff against an already-open circuit.
"""

from __future__ import annotations

import functools
import threading
import time
from collections.abc import Callable
from enum import Enum
from typing import Any, TypeVar

from drrepo import cancellation
from drrepo.errors import BudgetExhaustedError, CircuitOpenError
from drrepo.log import logger

T = TypeVar("T")
F = TypeVar("F", bound=Callable[..., Any])

# ------------------------------------------------------------- breaker ---


class CircuitState(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """Thread-safe circuit breaker shared by every LLM call site in a process.

    CLOSED     calls pass through; consecutive failures are counted.
    OPEN       `failure_threshold` consecutive failures were seen; calls are
               rejected instantly with `CircuitOpenError` for `timeout` seconds.
    HALF_OPEN  the timeout elapsed; exactly one probe call is let through.
               Success closes the circuit, failure re-opens it, and callers that
               arrive while the probe is in flight are rejected -- so a dead
               provider is never hit by a burst of parallel probes.

    An error in `neutral` means the provider answered but the reply didn't parse
    (the LLM breaker passes `ValueError`, which covers pydantic's ValidationError
    and LangChain's OutputParserException): it neither counts as a failure nor
    closes the circuit. A BaseException (a cancelled run, KeyboardInterrupt) never
    counts.
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        timeout: float = 60,
        expected_exception: type[BaseException] = Exception,
        name: str = "circuit",
        neutral: tuple[type[BaseException], ...] = (),
    ):
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        self.failure_threshold = failure_threshold
        self.timeout = timeout
        self.expected_exception = expected_exception
        self.name = name
        self.neutral = neutral

        self.failure_count = 0
        self.last_failure_time: float | None = None
        self.state = CircuitState.CLOSED
        self._probe_in_flight = False
        self._lock = threading.Lock()

    def call(self, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Run `func(*args, **kwargs)` under breaker protection.

        Raises:
            CircuitOpenError: the circuit is open (or a probe is running); `func` was not called.
            Exception: whatever `func` raised, after recording the failure.
        """
        is_probe = self._admit()
        try:
            result = func(*args, **kwargs)
        except BaseException as error:
            if isinstance(error, self.expected_exception) and not isinstance(error, self.neutral):
                self._on_failure(is_probe)
            elif is_probe:
                # Not a counted failure, but a probe slot must never leak or the
                # breaker would reject forever.
                with self._lock:
                    self._probe_in_flight = False
            raise
        self._on_success()
        return result

    def _admit(self) -> bool:
        """Admit or reject a call. Returns True if this call is the half-open probe."""
        with self._lock:
            if self.state == CircuitState.CLOSED:
                return False
            if self.state == CircuitState.OPEN:
                elapsed = time.monotonic() - (self.last_failure_time or 0.0)
                if elapsed < self.timeout:
                    raise CircuitOpenError(
                        f"Circuit breaker '{self.name}' is OPEN; retry after {self.timeout - elapsed:.0f}s"
                    )
                logger.info(f"CircuitBreaker '{self.name}': attempting recovery (HALF_OPEN)")
                self.state = CircuitState.HALF_OPEN
            if self._probe_in_flight:
                raise CircuitOpenError(
                    f"Circuit breaker '{self.name}' is HALF_OPEN with a probe in flight"
                )
            self._probe_in_flight = True
            return True

    def _on_success(self) -> None:
        with self._lock:
            if self.state != CircuitState.CLOSED:
                logger.info(f"CircuitBreaker '{self.name}': recovered, closing circuit")
            self.failure_count = 0
            self.state = CircuitState.CLOSED
            self._probe_in_flight = False

    def _on_failure(self, is_probe: bool) -> None:
        with self._lock:
            self.failure_count += 1
            self.last_failure_time = time.monotonic()
            if is_probe:
                self._probe_in_flight = False
            logger.warning(
                f"CircuitBreaker '{self.name}': failure {self.failure_count}/{self.failure_threshold}"
            )
            if is_probe or self.failure_count >= self.failure_threshold:
                if self.state != CircuitState.OPEN:
                    logger.error(f"CircuitBreaker '{self.name}': opening circuit")
                self.state = CircuitState.OPEN

    def is_rejecting(self) -> bool:
        """Whether a call now would be rejected without reaching the provider."""
        with self._lock:
            if self.state == CircuitState.OPEN:
                elapsed = time.monotonic() - (self.last_failure_time or 0.0)
                return elapsed < self.timeout
            return self.state == CircuitState.HALF_OPEN and self._probe_in_flight

    def trip(self) -> None:
        """Open the circuit now: the provider said it can't serve calls for a while
        (a daily quota, no credits, a rejected key), so counting to the threshold
        would only spend more failed calls."""
        with self._lock:
            if self.state != CircuitState.OPEN:
                logger.error(f"CircuitBreaker '{self.name}': opening circuit")
            self.failure_count = max(self.failure_count, self.failure_threshold)
            self.last_failure_time = time.monotonic()
            self.state = CircuitState.OPEN

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self.name,
                "state": self.state.value,
                "failure_count": self.failure_count,
                "failure_threshold": self.failure_threshold,
                "timeout": self.timeout,
            }


# --------------------------------------------------------------- retry ---


def retry_with_backoff(
    max_retries: int = 3,
    backoff_factor: float = 2.0,
    initial_delay: float = 1.0,
    max_delay: float = 60.0,
    exceptions: tuple[type[BaseException], ...] = (Exception,),
    should_retry: Callable[[BaseException], bool] | None = None,
) -> Callable[[F], F]:
    """Retry the decorated function with exponential backoff.

    Up to `max_retries + 1` calls; delays are `initial_delay * backoff_factor**n`,
    or the error's `retry-after` hint when it has one, capped at `max_delay`.
    `should_retry(e) -> False` re-raises immediately, for errors that can't succeed
    on a second try (bad credentials, 404s).

    Failures are logged by type and HTTP status only, with the raw error at INFO:
    a provider's message can carry an account id, and WARNING reaches the console.
    """

    def decorator(func: F) -> F:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            for attempt in range(max_retries + 1):
                try:
                    result = func(*args, **kwargs)
                except exceptions as e:
                    retryable = should_retry(e) if should_retry else True
                    if not retryable or attempt >= max_retries:
                        if retryable:
                            logger.error(
                                f"{func.__name__} failed after {max_retries + 1} attempts: "
                                f"{error_brief(e)}"
                            )
                            logger.info(f"{func.__name__}: raw error: {e!r}")
                        raise
                    hinted = retry_after_seconds(e)
                    backoff = initial_delay * (backoff_factor**attempt)
                    wait = min(hinted if hinted is not None else backoff, max_delay)
                    logger.warning(
                        f"{func.__name__} attempt {attempt + 1}/{max_retries + 1} failed: "
                        f"{error_brief(e)}. Retrying in {wait:.1f}s"
                    )
                    logger.info(f"{func.__name__}: raw error: {e!r}")
                    cancellation.sleep(wait)  # a cancelled run stops waiting at once
                else:
                    if attempt > 0:
                        logger.info(f"{func.__name__} succeeded on attempt {attempt + 1}")
                    return result
            raise AssertionError("unreachable")  # pragma: no cover

        return wrapper  # type: ignore[return-value]

    return decorator


def retry_after_seconds(error: BaseException) -> float | None:
    """The provider's `retry-after` hint on a rate-limit error, in seconds, if it gave one."""
    headers = getattr(getattr(error, "response", None), "headers", None)
    if headers is None:
        return None
    try:
        value = headers.get("retry-after")
        return max(0.0, float(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def error_brief(error: BaseException) -> str:
    """`error`'s type and HTTP status, without its message (safe for the console)."""
    status = _http_status(error)
    return type(error).__name__ + (f" (HTTP {status})" if isinstance(status, int) else "")


# 402: out of credits (OpenRouter); no retry within a run tops the account up.
_PERMANENT_HTTP_STATUSES = frozenset({400, 401, 402, 403, 404, 413, 422})
# A 400 that blames the model's own output, not the request: the provider
# rejected a malformed tool call the model generated (Groq: "tool_use_failed"),
# or reasoning text where a tool call should be (Groq: "output_parse_failed").
# Sampling again usually succeeds.
_MODEL_OUTPUT_ERRORS = (
    "tool_use_failed",
    "output_parse_failed",
    "tool call validation failed",
    "failed to call a function",
)
# A 429 for a daily quota won't clear within a run: retrying only burns time.
# Groq: "tokens per day (TPD)"; OpenRouter: "Rate limit exceeded: free-models-per-day".
_DAILY_QUOTA_ERRORS = ("tokens per day", "requests per day", "(tpd)", "(rpd)", "per-day")


def _http_status(error: BaseException) -> object:
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    return status


def is_daily_quota_error(error: BaseException) -> bool:
    """True for a 429 that names a daily quota, which won't reset within a run."""
    message = str(error).lower()
    return _http_status(error) == 429 and any(m in message for m in _DAILY_QUOTA_ERRORS)


# Statuses that mean the account can't be served this run, whatever is retried.
_ACCOUNT_HTTP_STATUSES = frozenset({401, 402, 403})


def is_account_error(error: BaseException) -> bool:
    """True when the provider refuses the account rather than the request: a
    rejected key, no credits, no access, or a daily quota. Another provider may
    still serve the call (see `LLMRuntime.fallback`)."""
    status = _http_status(error)
    return is_daily_quota_error(error) or (
        isinstance(status, int) and status in _ACCOUNT_HTTP_STATUSES
    )


def is_model_output_error(error: BaseException) -> bool:
    """True for a 400 that blames the model's own reply (a malformed or missing
    tool call), not the request: sampling again, told what went wrong, usually works."""
    message = str(error).lower()
    return _http_status(error) == 400 and any(m in message for m in _MODEL_OUTPUT_ERRORS)


def is_retryable_llm_error(error: BaseException) -> bool:
    """False for LLM errors that fail identically on every retry.

    An open circuit and HTTP 400/401/402/403/404/413/422 (bad request, auth,
    out of credits, too large) are permanent for the run; retrying only burns backoff. Rate limits
    (429, except a daily quota), 5xx, and a 400 caused by a malformed tool call
    the model generated are retried. Duck-typed on `status_code` so it works for the Groq and
    OpenAI SDKs without importing either.
    """
    if isinstance(error, (CircuitOpenError, BudgetExhaustedError)):
        return False
    if is_model_output_error(error):
        return True
    if is_daily_quota_error(error):
        return False
    status = _http_status(error)
    return not (isinstance(status, int) and status in _PERMANENT_HTTP_STATUSES)
