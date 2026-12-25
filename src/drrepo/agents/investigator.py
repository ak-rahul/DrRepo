"""Bounded tool-calling investigator (ReAct loop) for one category.

Built on `langchain.agents.create_agent` (the current API;
`langgraph.prebuilt.create_react_agent` is deprecated since LangGraph 1.0).
The LLM chooses which tools to call, with what arguments, and when it has
enough evidence, then submits structured findings via `response_format`.

Bounds on every investigation:
- tool calls: at most `max_tool_calls` run; further calls are answered with
  BUDGET_SPENT so the agent submits what it has;
- steps: `recursion_limit = max_tool_calls * 2 + 8` (each tool round-trip is
  ~2 graph steps, plus room to wrap up); exhaustion raises `GraphRecursionError`;
- wall clock: `timeout_seconds`, enforced with a daemon thread so a stuck
  provider call can't hang the process at interpreter shutdown;
- prompt size: recon data is trimmed by `summarize_recon_data` (a single
  untrimmed prompt was once observed requesting ~112k tokens), harder until the
  first prompt takes at most half of the conversation's share of a request;
- tokens: every model call is recorded against the run's budget as it happens;
  with the budget enforced, an investigation that can't afford its first
  request is skipped, and one that runs out stops calling tools and submits.

Failures raise `InvestigationError`; the workflow then falls back to the
category's deterministic shallow result, so a failed deep dive never costs
the report its recon findings.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field

from drrepo import cancellation
from drrepo.agents.llm import (
    FALLBACK_LABEL,
    LLMRuntime,
    describe_llm_error,
    estimate_tokens,
    extract_actual_tokens,
    log_llm_failure,
)
from drrepo.errors import (
    BudgetExhaustedError,
    CircuitOpenError,
    InvestigationError,
    RunCancelled,
)
from drrepo.log import logger
from drrepo.models import Category, Issue, Location, Severity, ToolCallTrace
from drrepo.recon.secrets import redact_secrets
from drrepo.resilience import is_model_output_error, is_retryable_llm_error, retry_after_seconds
from drrepo.untrusted import fence, one_line, sanitize, unfence

MAX_LIST_ITEMS_IN_PROMPT = 15
MAX_TEXT_FIELD_CHARS = 1500
MAX_OBSERVATION_CHARS = 600
# Caps on what an agent writes into the report.
MAX_TITLE_CHARS = 160
MAX_TEXT_CHARS = 1500  # description, recommendation
MAX_SUMMARY_CHARS = 1200
# Recon fields left out of the prompt: the agent reads these with its tools
# when it needs them, so inlining them only spends tokens.
_OMITTED_FIELDS = frozenset({"readme_content"})
# Retries of one model call in the agent loop, and the longest wait for one.
# Generous on purpose: on a per-minute token limit the window drains in seconds,
# and the investigation's deadline bounds the total wait anyway.
MODEL_CALL_RETRIES = 5
MAX_RETRY_WAIT_SECONDS = 60.0
# Resamples of a reply the provider rejected as malformed, counted apart from the
# retries above: rate-limit waits must not use up the resamples, or the reverse.
MODEL_OUTPUT_RESAMPLES = 3
# Added before resampling a reply the provider rejected for a missing or malformed
# tool call (Groq: tool_use_failed): with the same request the model repeats it.
TOOL_CALL_REQUIRED = (
    "ERROR: your last reply was rejected because it was not a valid tool call. Every "
    "reply must be a tool call: call a tool, or call InvestigationOutput to submit your "
    "findings. Do not answer in plain text."
)
# How long a timed-out investigation gets to notice its cancel signal and stop.
CANCEL_GRACE_SECONDS = 5.0


# Public names on purpose -- see the naming gotcha in planner.py.
class IssueOutput(BaseModel):
    severity: str = Field(description="One of: critical, high, medium, low")
    title: str = Field(description="Short, specific title")
    description: str = Field(description="What is wrong and the evidence you found for it")
    recommendation: str = Field(description="Concrete fix")
    file: str | None = Field(default=None, description="Repo-relative path where the evidence is")
    line: int | None = None
    evidence: str | None = Field(
        default=None,
        description="Exact excerpt (one or a few lines) copied from the file that shows the problem; required for high and critical issues",
    )


class InvestigationOutput(BaseModel):
    summary: str = Field(description="3-5 sentence narrative of what you checked and found")
    issues: list[IssueOutput] = Field(default_factory=list)


@dataclass
class InvestigationResult:
    summary: str
    issues: list[Issue]
    trace: list[ToolCallTrace] = field(default_factory=list)
    # issue index -> code excerpt the agent quoted (checked by agents/grounding.py)
    evidence: dict[int, str] = field(default_factory=dict)
    over_cap: int = 0  # findings dropped past the per-category limit


# Tighter (text characters, list items) limits, tried in turn until the first
# prompt fits its share of the request (see build_prompt).
_TRIM_LEVELS = ((MAX_TEXT_FIELD_CHARS, MAX_LIST_ITEMS_IN_PROMPT), (600, 8), (250, 4), (100, 2))
# Known issues listed in the prompt at each level.
_KNOWN_ISSUES_IN_PROMPT = (25, 15, 8, 4)


def _summarize_value(
    value: Any, text_chars: int = MAX_TEXT_FIELD_CHARS, list_items: int = MAX_LIST_ITEMS_IN_PROMPT
) -> Any:
    if isinstance(value, str) and len(value) > text_chars:
        return value[:text_chars] + f"... [truncated, {len(value)} chars total]"
    if isinstance(value, list):
        kept = [_summarize_value(v, text_chars, list_items) for v in value[:list_items]]
        if len(value) > list_items:
            kept.append(f"... and {len(value) - list_items} more")
        return kept
    if isinstance(value, dict):
        return {
            k: _summarize_value(v, text_chars, list_items)
            for k, v in value.items()
            if k not in _OMITTED_FIELDS
        }
    return value


def summarize_recon_data(
    recon_data: dict[str, Any],
    text_chars: int = MAX_TEXT_FIELD_CHARS,
    list_items: int = MAX_LIST_ITEMS_IN_PROMPT,
) -> dict[str, Any]:
    """Bound every long string and list (recursively) before it enters a prompt, and
    drop fields the agent can read itself (the README). The investigator can still
    `read_file`/`search_code` for anything trimmed."""
    return {
        name: _summarize_value(data, text_chars, list_items) for name, data in recon_data.items()
    }


class _Cancelled(BaseException):
    """Raised inside an abandoned (timed-out or cancelled) investigation to stop its
    loop. A BaseException, so the circuit breaker around the model call never counts
    the stop as a provider failure, and no `except Exception` swallows it."""


@dataclass
class _Progress:
    """Shared between an investigation's thread and its caller: the cancel signal,
    the latest conversation, and what the model calls so far have been recorded as."""

    cancel: threading.Event = field(default_factory=threading.Event)
    messages: list[Any] = field(default_factory=list)
    calls_recorded: int = 0
    # Tokens the latest model call cost: the next one costs at least that much again.
    last_call_tokens: int = 0
    # Wall time of the slowest model call so far, rate-limit waits included.
    slowest_call_seconds: float = 0.0

    def check(self) -> None:
        if self.cancel.is_set():
            raise _Cancelled


def _is_ai_message(message: Any) -> bool:
    return getattr(message, "type", None) == "ai"


def _with_correction(request: Any) -> Any:
    """`request` with TOOL_CALL_REQUIRED as its last message (added once)."""
    from langchain_core.messages import HumanMessage

    messages = list(getattr(request, "messages", None) or [])
    if messages and getattr(messages[-1], "content", None) == TOOL_CALL_REQUIRED:
        return request
    return request.override(messages=[*messages, HumanMessage(content=TOOL_CALL_REQUIRED)])


def _model_retry_middleware(
    deadline: float | None,
    llm: LLMRuntime | None = None,
    progress: _Progress | None = None,
    fixed_tokens: int = 0,
) -> Any:
    """Retry each model call in the agent loop like every other LLM call: rate limits
    and 5xx back off, permanent errors fail at once. A provider's `retry-after`
    is honored when it fits in the investigation's remaining time.

    The circuit breaker wraps each model call with its retries (breaker outside the
    retry loop, as for every other LLM call), so a tool error or a spent step
    budget never counts as a provider failure. A cancelled investigation stops
    before its next model call.

    Each successful call is recorded against the run's budget as it happens (the
    provider's usage when reported, else an estimate of the request, with
    `fixed_tokens` for the system prompt and tool schemas, plus the reply), so the
    tool budget below can see the budget running out mid-investigation."""
    from langchain.agents.middleware import AgentMiddleware
    from langgraph.errors import GraphBubbleUp

    def _with_retries(request: Any, handler: Any) -> Any:
        retries = resamples = 0
        while True:
            if progress is not None:
                progress.check()
            try:
                return handler(request)
            except GraphBubbleUp:
                raise
            except Exception as error:
                if not is_retryable_llm_error(error):
                    raise
                if is_model_output_error(error):
                    if resamples == MODEL_OUTPUT_RESAMPLES:
                        raise
                    resamples += 1
                    # Not a provider fault: resample at once, told what was wrong.
                    logger.info("model reply was not a valid tool call; asking again")
                    request = _with_correction(request)
                    continue
                if retries == MODEL_CALL_RETRIES:
                    raise
                hinted = retry_after_seconds(error)
                if hinted is not None and hinted > MAX_RETRY_WAIT_SECONDS:
                    raise  # the provider asks for a longer wait than is worth it
                delay = min(
                    MAX_RETRY_WAIT_SECONDS,
                    hinted if hinted is not None else 2.0 * 2**retries,
                )
                retries += 1
                if deadline is not None and time.monotonic() + delay >= deadline:
                    raise  # waiting would outlast the investigation's time budget
                logger.info(f"model call failed ({type(error).__name__}); retrying in {delay:.0f}s")
                if progress is None:
                    time.sleep(delay)
                elif progress.cancel.wait(delay):
                    raise _Cancelled from error

    def _record(request: Any, response: Any) -> None:
        if llm is None or llm.budget is None:
            return
        # ModelResponse.result (inside ExtendedModelResponse when a middleware adds a
        # Command): the AIMessage, plus a locally made ToolMessage for structured
        # output, which costs nothing and carries no usage.
        inner = getattr(response, "model_response", response)
        result = getattr(inner, "result", None)
        replies = [
            m for m in (result if isinstance(result, list) else [inner]) if _is_ai_message(m)
        ] or [inner]
        actual = [extract_actual_tokens(r) for r in replies]
        if actual and all(t is not None for t in actual):
            tokens = sum(t for t in actual if t is not None)
        else:
            sent = list(getattr(request, "messages", None) or [])
            tokens = fixed_tokens + sum(
                estimate_tokens(str(getattr(m, "content", ""))) for m in [*sent, *replies]
            )
        llm.budget.record(tokens, llm.label)
        if progress is not None:
            progress.calls_recorded += 1
            progress.last_call_tokens = tokens

    class ProviderRetry(AgentMiddleware):
        def wrap_model_call(self, request: Any, handler: Any) -> Any:
            if progress is not None:
                progress.check()
                progress.messages = list(getattr(request, "messages", None) or [])
            started = time.monotonic()
            if llm is None:
                response = _with_retries(request, handler)
            else:
                try:
                    response = llm.guarded(_with_retries, request, handler)
                except Exception as error:
                    llm.note_failure(error)
                    raise
                llm.note_success()
                _record(request, response)
            if progress is not None:
                progress.slowest_call_seconds = max(
                    progress.slowest_call_seconds, time.monotonic() - started
                )
            return response

    return ProviderRetry()


def build_prompt(
    recon_data: dict[str, Any],
    known_issues: list[Issue],
    user_context: str = "",
    max_tokens: int | None = None,
) -> str:
    """The investigation's first message. With `max_tokens`, recon data and the
    known-issue list are trimmed harder, level by level, until the prompt fits
    (the tightest level is used even if it doesn't): the first message is never
    cleared from the conversation, so it must leave room for tool results."""
    known_issues = sorted(known_issues, key=lambda i: i.severity.rank)  # most severe first
    prompt = ""
    for (text_chars, list_items), known_count in zip(
        _TRIM_LEVELS, _KNOWN_ISSUES_IN_PROMPT, strict=True
    ):
        prompt = _render_prompt(
            summarize_recon_data(recon_data, text_chars, list_items),
            known_issues[:known_count],
            len(known_issues),
            user_context,
        )
        if max_tokens is None or estimate_tokens(prompt) <= max_tokens:
            break
    return prompt


def _render_prompt(
    recon: dict[str, Any], known_issues: list[Issue], known_total: int, user_context: str
) -> str:
    known = "\n".join(
        f"- [{i.severity.value}] {one_line(i.title)} ({one_line(i.file) or 'n/a'})"
        for i in known_issues
    )
    if known_total > len(known_issues):
        known += f"\n- ... and {known_total - len(known_issues)} more, less severe"
    known = known.strip() or "- none"
    # Compact JSON: indentation would cost about a quarter more tokens. Its default
    # ensure_ascii also escapes invisible characters, so they can't hide in it.
    recon_json = json.dumps(recon, separators=(",", ":"), default=str)
    return (
        "Recon data already collected for this repository (trimmed):\n"
        f"{fence('RECON', recon_json)}\n\n"
        "Issues already reported by automated tools (do not repeat these):\n"
        f"{fence('KNOWN_ISSUES', known)}\n\n"
        + (f"User context: {user_context.strip()}\n\n" if user_context.strip() else "")
        + "Investigate using the tools available. Only call tools that are useful, and stop once "
        "you have enough evidence. Report only NEW issues you verified with a tool; cite the file. "
        "If you find nothing new, return an empty issue list -- that is a valid outcome."
    )


# The conversation never gets less than this, however small the cap.
MIN_MESSAGE_TOKENS = 1500
# Answer to a tool call over the budget: the agent then submits what it has
# instead of the run ending with nothing (a GraphRecursionError).
BUDGET_SPENT = (
    "ERROR: the tool-call budget is used up. Call no more tools: submit your findings now."
)
# Model turns left after the budget is spent, to read that answer and submit.
_WRAP_UP_STEPS = 4
# Model calls a tool call must leave time for: the one that reads its result,
# and, if that one asks for another tool (refused), the one that submits.
_WRAP_UP_CALLS = 2


def _share_used(llm: LLMRuntime) -> int:
    """Tokens this investigation has spent on either provider. A retry on the
    fallback records under `fallback:<label>`, so counting only its own label would
    hand it a fresh share on top of what the primary already spent."""
    if llm.budget is None:
        return 0
    label = llm.label.removeprefix(FALLBACK_LABEL)
    return llm.budget.used_by(label) + llm.budget.used_by(FALLBACK_LABEL + label)


def _tool_budget_middleware(
    max_tool_calls: int,
    progress: _Progress | None = None,
    llm: LLMRuntime | None = None,
    token_cap: int | None = None,
    deadline: float | None = None,
) -> Any:
    """Run at most `max_tool_calls` real tool calls; answer any further call with
    BUDGET_SPENT, so the agent concludes with the evidence it has. The same answer
    comes once the run's enforced token budget can't cover another round trip
    (the last call's cost plus a reply), once this investigation would pass its
    own share of it (`token_cap`), or once the time left before `deadline` can't
    fit the model calls that follow a tool (each taken as long as the slowest so
    far, which on a small rate limit is mostly waiting). So a spent budget or a
    slow provider ends the investigation with its findings instead of failing it,
    and one investigation can't starve the rest of the plan. A cancelled
    investigation runs no further tool."""
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import ToolMessage

    def _tokens_left(first: bool) -> bool:
        if llm is None or llm.budget is None or progress is None:
            return True
        next_call = progress.last_call_tokens + llm.max_tokens
        # The share never refuses the first tool: an investigation with no tool
        # call has spent its tokens for nothing. The run's budget still can.
        if (
            token_cap
            and not first
            and llm.budget.enforced
            and _share_used(llm) + next_call > token_cap
        ):
            return False
        return llm.active().can_afford(next_call)

    def _time_left() -> bool:
        if deadline is None or progress is None:
            return True
        needed = _WRAP_UP_CALLS * progress.slowest_call_seconds
        return time.monotonic() + needed < deadline

    class ToolBudget(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self._used = 0
            self._lock = threading.Lock()

        def wrap_tool_call(self, request: Any, handler: Any) -> Any:
            if progress is not None:
                progress.check()
            with self._lock:
                allowed = (
                    self._used < max_tool_calls
                    and _tokens_left(first=self._used == 0)
                    and _time_left()
                )
                self._used += allowed
            if allowed:
                return handler(request)
            call = request.tool_call
            return ToolMessage(
                content=BUDGET_SPENT, tool_call_id=call.get("id") or "", name=call.get("name")
            )

    return ToolBudget()


def _spotlight_middleware() -> Any:
    """Mark every tool result as data: sanitized, and inside a `TOOL_OUTPUT` fence
    whose nonce the repository can't guess, so file contents can't pose as the
    conversation. That includes a tool's own "ERROR: ..." text, which can quote a
    path, and any output that merely starts with "ERROR" (a file name can). Only
    results marked `status="error"` stay bare: those are DrRepo's own (a tool
    that raised, see `_tool_error_middleware`, or a call the agent loop
    rejected), and are sanitized."""
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import ToolMessage

    class Spotlight(AgentMiddleware):
        def wrap_tool_call(self, request: Any, handler: Any) -> Any:
            result = handler(request)
            content = getattr(result, "content", None)
            if isinstance(result, ToolMessage) and isinstance(content, str):
                result.content = (
                    sanitize(content)
                    if getattr(result, "status", None) == "error"
                    else fence("TOOL_OUTPUT", content)
                )
            return result

    return Spotlight()


def _tool_error_middleware() -> Any:
    """A tool that raises becomes an "ERROR: ..." result the agent can read and work
    around, like any other tool error, instead of ending the investigation."""
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import ToolMessage

    class ToolErrors(AgentMiddleware):
        def wrap_tool_call(self, request: Any, handler: Any) -> Any:
            try:
                return handler(request)
            except Exception as e:
                call = request.tool_call
                name = call.get("name") or "tool"
                logger.warning(f"tool {name} failed: {type(e).__name__}: {e}")
                return ToolMessage(
                    content=f"ERROR: tool {name} failed ({type(e).__name__})",
                    tool_call_id=call.get("id") or "",
                    name=call.get("name"),
                    status="error",
                )

    return ToolErrors()


def _prompt_cache_middleware() -> list[Any]:
    """Anthropic prompt caching for the agent loop: every round trip resends the
    system prompt, tool schemas and earlier turns, which the cache then serves at a
    fraction of the cost. Empty when the optional `anthropic` extra is missing."""
    try:
        from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware
    except ImportError:
        return []
    return [AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore")]


def _fixed_tokens(system_prompt: str, tools: list[Any]) -> int:
    """Tokens every request spends before the conversation: system prompt and tool schemas."""
    schemas = [
        {"name": t.name, "description": t.description, "args": getattr(t, "args", {})}
        for t in tools
    ]
    return estimate_tokens(system_prompt) + estimate_tokens(json.dumps(schemas, default=str))


def _context_middleware(message_tokens: int) -> list[Any]:
    """Keep the conversation under `message_tokens`: clear older tool results, and cut
    any one result to a third of the budget (the agent can read a narrower range)."""
    from langchain.agents.middleware import (
        AgentMiddleware,
        ClearToolUsesEdit,
        ContextEditingMiddleware,
    )
    from langchain_core.messages import ToolMessage

    budget = max(MIN_MESSAGE_TOKENS, message_tokens)
    max_chars = budget * 4 // 3  # ~4 characters per token, a third of the budget

    class ToolOutputCap(AgentMiddleware):
        def wrap_tool_call(self, request: Any, handler: Any) -> Any:
            result = handler(request)
            content = getattr(result, "content", None)
            if (
                isinstance(result, ToolMessage)
                and isinstance(content, str)
                and len(content) > max_chars
            ):
                # Redacted before the cut: Spotlight's fence redacts again, but a key
                # cut short there would no longer match.
                result.content = (
                    redact_secrets(content)[:max_chars]
                    + f"\n[truncated at {max_chars} of {len(content)} "
                    "characters to fit the token budget; request a narrower range]"
                )
            return result

    return [
        ToolOutputCap(),
        ContextEditingMiddleware(
            edits=[
                ClearToolUsesEdit(
                    trigger=budget,
                    keep=1,
                    placeholder="[cleared to save tokens; call the tool again if needed]",
                )
            ]
        ),
    ]


def investigate(
    *,
    category: Category,
    system_prompt: str,
    tools: list[Any],
    llm: LLMRuntime,
    recon_data: dict[str, Any],
    known_issues: list[Issue],
    max_tool_calls: int,
    timeout_seconds: float | None = None,
    user_context: str = "",
    context_tokens: int | None = None,
    reserve_tokens: int = 0,
    max_issues: int | None = None,
    provider: str = "",
    token_cap: int | None = None,
) -> InvestigationResult:
    """Run one bounded investigation. Raises `InvestigationError` on any failure.

    At most `max_issues` findings are kept, most severe first; every text field the
    agent wrote is sanitized and length-capped, since a prompt-injected agent writes
    whatever the repository told it to.

    `context_tokens` caps one model request: the system prompt, tool schemas
    and conversation, plus `reserve_tokens` for the reply (MAX_TOKENS). Older
    tool results are cleared to stay under it, and each new result is cut to a
    share of it, so a long tool loop fits a provider's per-request limit.

    The run's token budget is checked before the first request (too little left:
    `InvestigationError`, skipped) and after every call (running out: no more
    tools, the agent submits what it has). With `provider="anthropic"` each
    round trip reuses the provider's prompt cache for the unchanged prefix.
    `token_cap` is this investigation's share of an enforced budget: past it the
    agent gets no more tools and submits, as when the whole budget runs out. It
    also submits once `timeout_seconds` has too little left for the calls a
    further tool would need, so a slow (rate-limited) provider shortens an
    investigation instead of discarding it at the timeout."""
    from langchain.agents import create_agent
    from langchain.agents.structured_output import ToolStrategy

    deadline = time.monotonic() + timeout_seconds if timeout_seconds else None
    fixed = _fixed_tokens(system_prompt, tools)
    message_tokens = context_tokens - reserve_tokens - fixed if context_tokens else None
    # Half the conversation's share at most: the rest is for tool results and replies.
    prompt = build_prompt(
        recon_data,
        known_issues,
        user_context,
        max_tokens=max(MIN_MESSAGE_TOKENS // 2, message_tokens // 2) if message_tokens else None,
    )
    try:
        # The first request alone must fit what is left of the run's budget.
        llm.check_budget(fixed + llm.call_estimate(prompt))
    except BudgetExhaustedError as e:
        raise InvestigationError("skipped: the run's token budget is spent") from e
    progress = _Progress()
    middleware: list[Any] = [
        _model_retry_middleware(deadline, llm, progress, fixed),
        _tool_budget_middleware(max_tool_calls, progress, llm, token_cap, deadline),
        # Outside the output cap below, so a cut never removes the closing marker.
        _spotlight_middleware(),
        _tool_error_middleware(),
    ]
    if message_tokens:
        middleware += _context_middleware(message_tokens)
    if provider == "anthropic":
        middleware += _prompt_cache_middleware()

    agent = create_agent(
        model=llm.client,
        tools=tools,
        system_prompt=system_prompt,
        # Always submit findings as a tool call. With a bare schema, models with
        # native structured output get a JSON response_format alongside the tools,
        # which providers such as Groq reject ("json mode cannot be combined with
        # tool/function calling").
        response_format=ToolStrategy(InvestigationOutput),
        middleware=middleware,
    )
    # Two graph steps per tool round trip, plus room to wrap up once the budget is spent.
    recursion_limit = max_tool_calls * 2 + 4 + _WRAP_UP_STEPS

    def _invoke() -> Any:
        return agent.invoke(
            {"messages": [{"role": "user", "content": prompt}]},
            config={"recursion_limit": recursion_limit},
        )

    from langgraph.errors import GraphRecursionError

    try:
        result = _run_with_timeout(_invoke, timeout_seconds, progress.cancel)
    except TimeoutError as e:
        # The abandoned loop stops at its next model or tool call. Its finished
        # calls are already recorded; estimate only when none was.
        if llm.budget is not None and not progress.calls_recorded:
            llm.budget.record(estimate_run_tokens(prompt, progress.messages), llm.label)
        raise InvestigationError(
            f"stopped after exceeding its {timeout_seconds:.0f}s time budget"
        ) from e
    except GraphRecursionError as e:
        raise InvestigationError(
            f"reached its {max_tool_calls}-tool-call budget before concluding"
        ) from e
    except CircuitOpenError as e:
        raise InvestigationError(
            "skipped: the LLM circuit breaker is open (provider failing or quota exhausted)"
        ) from e
    except Exception as e:
        log_llm_failure(f"Investigator for {category.value} failed", e, level=logging.ERROR)
        raise InvestigationError(f"failed: {describe_llm_error(e)}") from e

    messages = result.get("messages", [])
    if llm.budget is not None and not progress.calls_recorded:
        # Normally every model call was recorded as it happened (see
        # _model_retry_middleware); this covers an agent loop that bypassed it.
        llm.budget.record(estimate_run_tokens(prompt, messages), llm.label)

    structured = result.get("structured_response")
    if not isinstance(structured, InvestigationOutput):
        raise InvestigationError("finished without submitting structured findings")

    # Most severe first, so a cap keeps what matters; the sort is stable.
    reported = sorted(
        (item for item in structured.issues if sanitize(item.title).strip()),
        key=lambda item: Severity.parse(item.severity).rank,
    )
    over_cap = max(0, len(reported) - max_issues) if max_issues is not None else 0
    if over_cap:
        reported = reported[:max_issues]
    issues = [
        Issue(
            severity=Severity.parse(item.severity),
            category=category,
            title=one_line(item.title, MAX_TITLE_CHARS),
            description=sanitize(item.description, MAX_TEXT_CHARS).strip(),
            recommendation=sanitize(item.recommendation, MAX_TEXT_CHARS).strip(),
            source=f"investigator:{category.value}",
            rule_id="agent-finding",
            locations=[Location(file=one_line(item.file).removeprefix("./"), line=item.line)]
            if item.file and one_line(item.file)
            else [],
        )
        for item in reported
    ]
    return InvestigationResult(
        summary=sanitize(structured.summary, MAX_SUMMARY_CHARS).strip(),
        issues=issues,
        trace=extract_trace(messages),
        evidence={i: item.evidence for i, item in enumerate(reported) if item.evidence},
        over_cap=over_cap,
    )


# How often a waiting investigation looks at the run's cancel signal.
_CANCEL_POLL_SECONDS = 0.25


def _run_with_timeout(
    func: Any, timeout_seconds: float | None, cancel: threading.Event | None = None
) -> Any:
    """Run `func` on a daemon thread, raising TimeoutError if it overruns, or
    `RunCancelled` within a quarter second of the run being cancelled.

    Either way `cancel` is set, so the loop stops at its next model or tool call,
    and the thread gets CANCEL_GRACE_SECONDS to do so before this returns: the
    caller's investigation slot is then rarely released while the loop still runs.

    Deliberately not `ThreadPoolExecutor`: its workers are non-daemon and its
    atexit hook joins them, so a stuck call would hang interpreter shutdown.
    An abandoned daemon thread is simply killed at process exit.
    """
    run_cancel = cancellation.current()
    if timeout_seconds is None and run_cancel is None:
        return func()
    outcome: dict[str, Any] = {}

    def _target() -> None:
        try:
            outcome["result"] = func()
        except BaseException as e:  # re-raised on the caller's thread below
            outcome["error"] = e

    thread = cancellation.spawn(_target, name="drrepo-investigator")
    deadline = time.monotonic() + timeout_seconds if timeout_seconds is not None else None
    stopped = False
    while thread.is_alive():
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 0:
            break
        thread.join(
            timeout=_CANCEL_POLL_SECONDS if left is None else min(_CANCEL_POLL_SECONDS, left)
        )
        if run_cancel is not None and run_cancel.is_set():
            stopped = True
            break
    if thread.is_alive():
        if cancel is not None:
            cancel.set()
            thread.join(timeout=CANCEL_GRACE_SECONDS)
        if stopped:
            raise RunCancelled
        raise TimeoutError(f"investigation exceeded {timeout_seconds}s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


def estimate_run_tokens(prompt: str, messages: list[Any]) -> int:
    """Total tokens for one investigation. Each agent turn is its own request,
    billed for its full context, so summing per-message usage is correct."""
    total = estimate_tokens(prompt)
    for msg in messages:
        tokens = extract_actual_tokens(msg)
        total += tokens if tokens is not None else estimate_tokens(str(getattr(msg, "content", "")))
    return total


def extract_trace(messages: list[Any]) -> list[ToolCallTrace]:
    """(tool, input, observation) triples from the agent's message history.

    `create_agent` submits structured output as a synthetic tool call named
    after the response-format class; that's the answer, not an investigation
    step, so it is excluded.
    """
    trace: list[ToolCallTrace] = []
    pending: dict[str, tuple[str, dict[str, Any]]] = {}
    for msg in messages:
        for call in getattr(msg, "tool_calls", None) or []:
            if call.get("name") == InvestigationOutput.__name__:
                continue
            pending[call.get("id") or ""] = (call.get("name", "?"), call.get("args") or {})
        call_id = getattr(msg, "tool_call_id", None)
        if type(msg).__name__ == "ToolMessage" and call_id in pending:
            tool, tool_input = pending.pop(call_id)
            if msg.content == BUDGET_SPENT:
                continue  # refused over budget: never ran
            trace.append(
                ToolCallTrace(
                    tool=tool,
                    tool_input=tool_input,
                    observation=unfence(str(msg.content))[:MAX_OBSERVATION_CHARS],
                )
            )
    return trace
