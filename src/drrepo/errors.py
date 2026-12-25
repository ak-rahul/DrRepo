"""Every exception DrRepo raises on purpose. Catch `DrRepoError` to handle them all."""

from __future__ import annotations


class DrRepoError(Exception):
    """Base class for DrRepo-specific errors."""


class ConfigurationError(DrRepoError):
    """A configuration value is present but invalid."""


class CircuitOpenError(DrRepoError):
    """`CircuitBreaker.call` refused to run because the circuit is open.

    Treated as "the LLM provider is known to be failing right now": callers fall
    back to deterministic output instead of retrying.
    """


class BudgetExhaustedError(DrRepoError):
    """An LLM call was refused before it started: the run's token budget can't cover
    it (`ENFORCE_LLM_TOKEN_BUDGET`). Callers fall back to deterministic output, as
    for any failed LLM call; it never counts as a provider failure."""


class InvestigationError(DrRepoError):
    """A deep investigation produced no result. `reason` is user-presentable and
    completes the sentence "Deep investigation ..."."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class RunCancelled(BaseException):
    """The run was cancelled (see `drrepo.cancellation`), or a progress callback
    raised it to stop the run at its next step.

    A BaseException, so the pipeline's degrade-don't-crash `except Exception`
    handlers let it through, the circuit breaker never counts it as a provider
    failure, and `Workflow.run`'s `finally` still removes the clone.
    """


class CloneFailedError(DrRepoError):
    """A repository or commit could not be analyzed: nothing could be assessed at
    all, or a comparison or score gate needs a clone it didn't get (every finding
    of the other side would look fixed or new)."""
