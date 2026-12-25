"""`AnalysisService`: the single façade every interface (CLI, terminal UI, Python) uses.

One service per process owns everything that should outlive a run:

- one `Workflow` (stateless, so it is built once);
- one chat-model client;
- the LLM `CircuitBreaker`, so "the provider is down" carries across runs;
- the `DependencyLookupCache`, so a package looked up once is free afterwards;
- the latest report per repository (reopened without a store read).

Each `analyze()` call gets its own `RunContext` with a fresh `TokenBudget`, so
concurrent runs (threads) never share per-run state.
"""

from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from drrepo import cancellation
from drrepo.agents.llm import FALLBACK_LABEL, LLMRuntime, TokenBudget, build_chat_model
from drrepo.config import Config
from drrepo.errors import CloneFailedError, ConfigurationError
from drrepo.log import logger, register_secrets
from drrepo.models import RepoRef
from drrepo.pipeline import ProgressCallback, ReconHandoff, RunContext, Workflow
from drrepo.recon.clone import validate_ref
from drrepo.recon.dependencies import DependencyLookupCache
from drrepo.report.diff import diff_reports, worsened_categories
from drrepo.report.exporters import EXPORTERS, EXTENSIONS, diff_to_markdown
from drrepo.report.history import deep_investigation_estimate
from drrepo.report.store import ReportStore, attach_history, open_store
from drrepo.report.suppressions import Suppression
from drrepo.report.suppressions import load_file as load_suppression_file
from drrepo.resilience import CircuitBreaker
from drrepo.usage import DailyLedger, ledger_path

DEPENDENCY_CACHE_FILE = "dependency_cache.json"

MAX_REPORTS_IN_MEMORY = 20
_UNSET: Any = object()


_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}\Z")


def analyzed_commit(report: dict[str, Any]) -> str | None:
    """The full commit SHA a report analyzed, or None when it doesn't record one."""
    sha = (report.get("repository") or {}).get("commit_sha")
    return sha if isinstance(sha, str) and _COMMIT_SHA.match(sha) else None


def dependency_cache_path(config: Config) -> Path:
    """`dependency_cache.json` beside the score history (`reports/` by default)."""
    return ledger_path(config).with_name(DEPENDENCY_CACHE_FILE)


def _first_failure(
    runs: list[Future[Any]], cancel: threading.Event | None, stop: threading.Event
) -> Future[Any] | None:
    """Wait for `runs`; the first one that failed, with `stop` set so the others end
    at their next cancellation check, or None when all succeeded. The caller's
    `cancel` is polled and passed on through `stop`, which every run watches."""
    pending = set(runs)
    while pending:
        if cancel is not None and cancel.is_set():
            stop.set()
        done, pending = wait(pending, timeout=0.2, return_when=FIRST_EXCEPTION)
        for future in done:
            if future.exception() is not None:
                stop.set()
                return future
    return None


def _name_key(name: str) -> str:
    """A repository name as a lookup key: hosted names are case-insensitive, a local
    path keeps its case (as `watch._key` and `history.normalize_repo_key` do)."""
    return name if Path(name).is_absolute() else name.lower()


class AnalysisService:
    def __init__(
        self,
        config: Config,
        *,
        llm_client: Any = _UNSET,
        workflow: Workflow | None = None,
        store: ReportStore | None = None,
    ):
        """`llm_client` defaults to the configured provider's chat model, or None
        (deterministic, no-LLM mode) when its API key is missing."""
        self.config = config
        # Every way a run can log (scripts included) passes here: its keys never reach a log.
        register_secrets(config.secret_values())
        # Score history, full reports where the backend keeps them, and API jobs.
        self.store = store if store is not None else open_store(config)
        self.workflow = workflow or Workflow()
        self.role_clients: dict[str, Any] = {}
        build_clients = llm_client is _UNSET  # an injected client (tests) gets no fallback
        if build_clients:
            llm_client = None
            if not config.validate_for_llm():
                # One client per distinct model: roles sharing a model share a client.
                by_model: dict[str, Any] = {}
                for role, model in config.models_by_role().items():
                    if model not in by_model:
                        by_model[model] = build_chat_model(config, model)
                    self.role_clients[role] = by_model[model]
                llm_client = by_model.get(config.model_for()) or build_chat_model(config)
        self.llm_client = llm_client
        # Why runs have no LLM client of their own (a missing key), for `llm_status`.
        missing = config.validate_for_llm() if build_clients and llm_client is None else []
        self.llm_off_reason = f"{', '.join(missing)} not set" if missing else ""
        # FALLBACK_PROVIDER: one client and its own breaker, so its health is apart.
        self.fallback_config = config.fallback_config() if build_clients else None
        self.fallback_client: Any = None
        # Why FALLBACK_PROVIDER is set but unused (its extra isn't installed), for runs.
        self.fallback_off_reason = ""
        if self.fallback_config is not None:
            try:
                self.fallback_client = build_chat_model(self.fallback_config)
            except ConfigurationError as e:  # the fallback is optional: run without it
                self.fallback_off_reason = (
                    f"FALLBACK_PROVIDER ({self.fallback_config.model_provider}) is not used: {e}"
                )
                logger.warning(self.fallback_off_reason)
                self.fallback_config = None
        self.fallback_breaker = (
            CircuitBreaker(
                failure_threshold=config.llm_circuit_breaker_threshold,
                timeout=config.llm_circuit_breaker_timeout_seconds,
                name="llm-fallback",
                neutral=(ValueError,),
            )
            if self.fallback_client is not None and config.enable_llm_circuit_breaker
            else None
        )
        self.breaker = (
            CircuitBreaker(
                failure_threshold=config.llm_circuit_breaker_threshold,
                timeout=config.llm_circuit_breaker_timeout_seconds,
                name="llm",
                # A reply that didn't parse is the model's fault, not an outage.
                neutral=(ValueError,),
            )
            if config.enable_llm_circuit_breaker
            else None
        )
        self.cache = (
            DependencyLookupCache(
                ttl_seconds=config.dependency_cache_ttl_seconds,
                max_entries=config.dependency_cache_max_entries,
            )
            if config.enable_dependency_lookup_cache
            else None
        )
        self.cache_file = (
            dependency_cache_path(config)
            if self.cache is not None and config.persist_dependency_cache
            else None
        )
        if self.cache is not None and self.cache_file is not None:
            kept = self.cache.load(self.cache_file)
            if kept:
                logger.debug(f"Loaded {kept} dependency lookups from {self.cache_file}")
        self._cache_save_lock = threading.Lock()
        # Tokens all runs used in the last 24 hours (LLM_DAILY_TOKEN_LIMIT), plus the
        # budgets of this process's runs in progress, which the ledger can't see yet.
        self.ledger = DailyLedger(ledger_path(config))
        self._daily_reserved = 0
        self._fallback_reserved = 0  # the same, against the fallback's own daily limit
        self._reports: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def fallback_tokens_left(self) -> int | None:
        """Tokens the fallback provider's own LLM_DAILY_TOKEN_LIMIT leaves (Groq's
        free tier, say), or None without a fallback or a limit."""
        fallback = self.fallback_config
        if (
            fallback is None
            or not fallback.llm_daily_token_limit
            or not fallback.enable_llm_budget_tracking
        ):
            return None
        used = self.ledger.used(self._fallback_ledger_key(fallback))
        with self._lock:
            return max(0, fallback.llm_daily_token_limit - used - self._fallback_reserved)

    def _fallback_ledger_key(self, fallback: Config) -> str:
        """The ledger line the fallback's tokens count under: its provider's, or, for
        another model of the primary's provider (Groq's quota is per model), its own."""
        if fallback.model_provider != self.config.model_provider:
            return fallback.model_provider
        return f"{fallback.model_provider}/{fallback.model_for()}"

    def _fallback_runtime(self, budget: TokenBudget | None) -> LLMRuntime | None:
        """The FALLBACK_PROVIDER runtime for one run: the run's budget, its own breaker.
        None when its own daily limit is spent: a run can't push it past its quota."""
        if self.fallback_client is None or self.fallback_config is None:
            return None
        left = self.fallback_tokens_left()
        if left is not None and left < self.fallback_config.estimated_tokens_per_summary:
            logger.info(
                f"Fallback provider ({self.fallback_config.model_provider}) not used: "
                "its daily token limit is spent"
            )
            return None
        return LLMRuntime(
            client=self.fallback_client,
            breaker=self.fallback_breaker,
            budget=budget,
            label=FALLBACK_LABEL + "other",
            max_tokens=self.fallback_config.max_tokens,
            structured_method=self.fallback_config.structured_method(),
            provider=self.fallback_config.model_provider,
        )

    def new_context(
        self,
        config: Config | None = None,
        progress: ProgressCallback | None = None,
        suppressions: list[Suppression] | None = None,
    ) -> RunContext:
        """A `RunContext` for one run: shared client/breaker/cache, fresh budget.
        (`analyze` then fits the budget to LLM_DAILY_TOKEN_LIMIT.)"""
        config = config or self.config
        budget = (
            TokenBudget(config.llm_token_budget_per_run, enforced=config.enforce_llm_token_budget)
            if config.enable_llm_budget_tracking
            else None
        )
        fallback = self._fallback_runtime(budget)
        context = RunContext(
            config=config,
            llm=LLMRuntime(
                client=self.llm_client,
                breaker=self.breaker,
                budget=budget,
                role_clients=dict(self.role_clients),
                max_tokens=config.max_tokens,
                structured_method=config.structured_method(),
                fallback=fallback,
                provider=config.model_provider,
            ),
            cache=self.cache,
            suppressions=list(suppressions or []),
            fallback_config=self.fallback_config if fallback is not None else None,
        )
        if progress is not None:
            context.progress = progress
        return context

    def analyze(
        self,
        repo_url: str,
        description: str = "",
        *,
        deep: bool | None = None,
        record_history: bool | None = None,
        progress: ProgressCallback | None = None,
        ref: str | None = None,
        suppressions: list[Suppression] | None = None,
        deep_categories: Iterable[str] | None = None,
        llm: bool = True,
        judgment: bool | None = None,
        cancel: threading.Event | None = None,
        keep_recon: ReconHandoff | None = None,
        reuse_recon: ReconHandoff | None = None,
        on_tokens: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        """Run one analysis and return the report dict.

        `deep=False`/`True` overrides `enable_deep_investigation` for this run
        only, and `judgment` overrides `enable_llm_judgment` (the bounded rubric).
        `llm=False` makes the run fully deterministic: no planner, narrative,
        rubric or investigation call, so the same commit always scores the same.
        `ref` is a branch, tag, or full commit SHA (default branch if None).
        `suppressions` defaults to the file named by `SUPPRESSIONS_FILE`, if any.
        `deep_categories` limits tool-calling investigations to those categories.
        Setting `cancel` from another thread stops the run within about a second:
        scanners are killed, investigations stop, the clone is removed, and
        `RunCancelled` is raised. `keep_recon`/`reuse_recon` hand one run's clone
        and recon to a later run of the same commit (see `pipeline.ReconHandoff`).
        `on_tokens(used, max)` is called after every LLM call (a live meter).

        Raises:
            ValueError: a non-GitHub URL or an invalid ref.
            SuppressionError: the suppressions file is unreadable or malformed.
            CloneFailedError: not one category could be assessed (the repository
                could not be cloned and GitHub knew nothing of it, as for a private
                or misspelled one). Such a run is not recorded in score history.
        """
        repo = RepoRef.parse(repo_url)
        if ref is not None:
            ref = validate_ref(ref)
        config = self.config
        if deep is not None and deep != config.enable_deep_investigation:
            config = dataclasses.replace(config, enable_deep_investigation=deep)
        if judgment is not None and judgment != config.enable_llm_judgment:
            config = dataclasses.replace(config, enable_llm_judgment=judgment)

        if suppressions is None:
            suppressions = (
                load_suppression_file(Path(config.suppressions_file))
                if config.suppressions_file
                else []
            )
        use_history = config.enable_score_history if record_history is None else record_history
        context = self.new_context(config, progress, suppressions)
        context.cancel = cancel
        context.keep_recon, context.reuse_recon = keep_recon, reuse_recon
        if deep_categories is not None:
            context.deep_allowed = frozenset(deep_categories)
        context.llm_off_reason = self.llm_off_reason
        if not llm:
            context.llm = dataclasses.replace(
                context.llm, client=None, role_clients={}, fallback=None
            )
            context.llm_off_reason = "turned off for this run (--no-llm or quick)"
            context.llm_requested_off = True
        if use_history:
            context.deep_investigation_tokens = self._deep_estimate(repo, config)
        daily, reserved = self._reserve_daily_tokens(config, context) if llm else (None, 0)
        if on_tokens is not None and context.llm.budget is not None:
            context.llm.budget.listener = on_tokens
        try:
            # Inside the try: `emit` raises RunCancelled once the run is
            # cancelled, and the reservation must still be released.
            if daily:
                context.emit(daily["note"])
            if self.fallback_off_reason and llm:
                context.emit(self.fallback_off_reason)
            report = self.workflow.run(repo, context, description, ref)
        finally:
            self._record_daily_usage(config, context, reserved)
            self._save_cache()
        if daily and isinstance(report.get("llm_usage"), dict):
            report["llm_usage"]["daily"] = daily
        if not any(c.get("assessed") for c in report.get("category_scores", {}).values()):
            # A report that assessed nothing would read as a score of 0 (grade F).
            reason = unassessed_reason(report)
            raise CloneFailedError(f"{repo.full_name} could not be analyzed: {reason}")

        if use_history:
            report = attach_history(report, self.store)

        key = _name_key(repo.full_name)
        with self._lock:
            self._reports[key] = report
            self._reports.move_to_end(key)
            while len(self._reports) > MAX_REPORTS_IN_MEMORY:
                self._reports.popitem(last=False)
        return report

    def compare(
        self,
        repo_url: str,
        base: str,
        head: str | None = None,
        description: str = "",
        *,
        deep: bool = False,
        progress: ProgressCallback | None = None,
        suppressions: list[Suppression] | None = None,
        cancel: threading.Event | None = None,
    ) -> dict[str, Any]:
        """What changed from commit `base` to `head` (default branch if None).

        Both commits get a deterministic pass (no LLM at all, so no score moves
        because a model graded the two commits differently), run side by side.
        With `deep=True`, the head commit is then analyzed again (the same commit
        the first pass saw, even if the branch moved since) with tool-calling investigations
        limited to the categories that got worse, so tokens go only where the
        change matters; that pass still skips the rubric for the same reason.
        Neither run is recorded in score history (they describe a change, not
        the repository's state). Returns a `report.diff` document with the head
        report under `head_report` (not part of the diff contract).

        Raises:
            ValueError: a non-GitHub URL or an invalid ref.
            SuppressionError: the suppressions file is unreadable or malformed.
            CloneFailedError: either commit could not be cloned.
        """
        validate_ref(base)
        if head is not None:
            validate_ref(head)

        def step(label: str) -> ProgressCallback | None:
            return None if progress is None else (lambda m: progress(f"[{label}] {m}"))

        common: dict[str, Any] = {
            "record_history": False,
            "suppressions": suppressions,
            "cancel": cancel,
        }
        # The two fixed passes stop together: on the caller's cancel, or as soon as
        # one fails (a mistyped base must not wait for a whole head audit).
        stop = threading.Event()
        fixed: dict[str, Any] = {**common, "cancel": stop, "deep": False, "llm": False}

        # The deep pass analyzes the head pass's commit: it takes that pass's clone
        # and recon instead of cloning and scanning the same commit again.
        # Either provider can serve it: analyze() investigates on the fallback alone.
        has_llm = self.llm_client is not None or self.fallback_client is not None
        handoff = ReconHandoff() if deep and has_llm else None

        def run(label: str, ref: str | None, keep: ReconHandoff | None = None) -> dict[str, Any]:
            try:
                report = self.analyze(
                    repo_url, description, ref=ref, progress=step(label), keep_recon=keep, **fixed
                )
            except CloneFailedError as e:
                raise CloneFailedError(f"{label} commit could not be analyzed: {e}") from e
            if reason := clone_failure(report):
                raise CloneFailedError(f"{label} commit could not be analyzed: {reason}")
            return report

        try:
            # Two independent runs: each clones and scans on its own threads, and the
            # Workflow holds no per-run state, so running them together halves the wait.
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="drrepo-diff") as pool:
                runs = [
                    cancellation.submit(pool, run, "base", base),
                    cancellation.submit(pool, run, "head", head, handoff),
                ]
                failed = _first_failure(runs, cancel, stop)
                if failed is not None:
                    failed.result()  # its error, not the other pass's RunCancelled
                before, after = runs[0].result(), runs[1].result()
            diff = diff_reports(before, after)
            worse = worsened_categories(diff)
            if handoff is not None and worse:
                after = self.analyze(
                    repo_url,
                    description,
                    deep=True,
                    ref=analyzed_commit(after) or head,
                    progress=step("head, deep"),
                    deep_categories=worse,
                    judgment=False,
                    reuse_recon=handoff,
                    **common,
                )
        finally:
            if handoff is not None:
                handoff.release()
        if handoff is not None and worse:
            diff = diff_reports(before, after)
            diff["deep_categories"] = sorted(
                n
                for n, cs in after["category_scores"].items()
                if cs.get("investigation_depth", "shallow") != "shallow"
            )
        diff["head_report"] = after
        return diff

    def _save_cache(self) -> None:
        """Persist new dependency lookups for the next process. A failed write only
        logs: the cache saves time, and losing it must never fail a run."""
        if self.cache is None or self.cache_file is None or not self.cache.changed:
            return
        with self._cache_save_lock:
            try:
                self.cache.save(self.cache_file)
            except (OSError, ValueError) as e:
                logger.warning(f"Could not save the dependency lookup cache: {e}")

    def daily_tokens_left(self, config: Config | None = None) -> int | None:
        """Tokens LLM_DAILY_TOKEN_LIMIT leaves for the next run (what the last 24 hours
        used and this process's runs in progress hold), or None without a limit.
        The limit needs budget tracking: without it no run's usage is known."""
        config = config or self.config
        if (
            not config.llm_daily_token_limit
            or not config.enable_llm_budget_tracking
            or self.llm_client is None
        ):
            return None
        used = self.ledger.used(config.model_provider)
        with self._lock:
            return max(0, config.llm_daily_token_limit - used - self._daily_reserved)

    def _reserve_daily_tokens(
        self, config: Config, context: RunContext
    ) -> tuple[dict[str, Any] | None, int]:
        """Fit the run's budget to what LLM_DAILY_TOKEN_LIMIT leaves and hold it until
        the run is recorded, so parallel runs (`drrepo org`, `watch`) can't together
        overshoot the limit. With less than one summary's worth left the run gets no
        LLM. The fallback provider's own limit is held the same way (`_reserve_fallback`).
        Returns the report's `llm_usage.daily` block (None without a limit) and the
        primary's tokens held."""
        budget = context.llm.budget
        if budget is None:
            return None, 0
        self._reserve_fallback(context, budget)
        limit = config.llm_daily_token_limit
        if self.daily_tokens_left(config) is None:
            return None, 0
        used = self.ledger.used(config.model_provider)
        with self._lock:
            left = max(0, limit - used - self._daily_reserved)
            reserved = min(budget.max_tokens, left)
            if left < config.estimated_tokens_per_summary:
                reserved = 0
            budget.max_tokens = reserved
            self._daily_reserved += reserved
        fallback = context.llm.fallback
        if not reserved and fallback is not None:
            # The limit counts the primary provider's tokens: the fallback serves the
            # run, within what its own daily limit leaves.
            budget.max_tokens = config.llm_token_budget_per_run
            if fallback.daily_cap is not None:
                budget.max_tokens = min(budget.max_tokens, fallback.daily_cap)
            context.llm = dataclasses.replace(context.llm, client=None, role_clients={})
            note = (
                f"Daily token limit reached ({limit - left:,} of {limit:,} used in the last "
                f"24 hours): this run uses the fallback provider ({config.fallback_provider})."
            )
        elif not reserved:
            context.llm = dataclasses.replace(context.llm, client=None)
            context.llm_off_reason = (
                f"the daily token limit (LLM_DAILY_TOKEN_LIMIT={limit:,}) is reached"
            )
            note = (
                f"Daily token limit reached ({limit - left:,} of {limit:,} used in the last "
                "24 hours): this run is deterministic. Older usage ages out of the window."
            )
        else:
            note = f"Daily token limit: {left:,} of {limit:,} tokens left in the last 24 hours."
        return {"limit": limit, "used_before_run": limit - left, "note": note}, reserved

    def _reserve_fallback(self, context: RunContext, budget: TokenBudget) -> None:
        """Hold what the fallback provider's own daily limit leaves for this run (at
        most one run's budget) and cap the run's fallback calls at it, whether the
        fallback serves the whole run or takes over halfway. With less than one
        summary's worth left the run gets no fallback."""
        fallback, fallback_config = context.llm.fallback, context.fallback_config
        if (
            fallback is None
            or fallback_config is None
            or not fallback_config.llm_daily_token_limit
            or not fallback_config.enable_llm_budget_tracking
        ):
            return
        used = self.ledger.used(self._fallback_ledger_key(fallback_config))
        with self._lock:
            left = max(0, fallback_config.llm_daily_token_limit - used - self._fallback_reserved)
            if left < fallback_config.estimated_tokens_per_summary:
                hold = 0
            else:
                hold = min(context.config.llm_token_budget_per_run, left)
                self._fallback_reserved += hold
        if not hold:
            logger.info(
                f"Fallback provider ({fallback_config.model_provider}) not used: "
                "its daily token limit is spent"
            )
            context.llm = dataclasses.replace(context.llm, fallback=None)
            context.fallback_config = None
            return
        context.fallback_hold = hold
        if context.llm.client is None:  # the fallback serves the whole run
            budget.max_tokens = min(budget.max_tokens, hold)
        context.llm = dataclasses.replace(
            context.llm, fallback=dataclasses.replace(fallback, daily_cap=hold)
        )

    def _record_daily_usage(self, config: Config, context: RunContext, reserved: int) -> None:
        """Add the run's tokens to the ledger, then release its hold. Never raises."""
        budget = context.llm.budget
        fallback_config = context.fallback_config
        fallback_limited = fallback_config is not None and bool(
            fallback_config.llm_daily_token_limit
        )
        if budget is not None and (config.llm_daily_token_limit or fallback_limited):
            try:
                usage = budget.usage()
                # Each provider's tokens count toward its own daily limit.
                fallback = sum(
                    tokens
                    for label, tokens in usage["by_label"].items()
                    if label.startswith(FALLBACK_LABEL)
                )
                if config.llm_daily_token_limit:
                    self.ledger.record(config.model_provider, usage["used_tokens"] - fallback)
                if fallback_config is not None and fallback_limited and fallback:
                    self.ledger.record(self._fallback_ledger_key(fallback_config), fallback)
            except Exception as e:  # filelock.Timeout is an OSError; the ledger is a convenience
                logger.warning(f"Token ledger not updated ({type(e).__name__}: {e})")
        with self._lock:
            self._daily_reserved -= reserved
            self._fallback_reserved -= context.fallback_hold
            context.fallback_hold = 0

    def _deep_estimate(self, repo: RepoRef, config: Config) -> int | None:
        """Measured cost of a deep investigation, kept within 4x of the configured
        estimate so one outlier run can't starve or flood the next budget."""
        try:
            runs = self.store.runs()
        except (OSError, sqlite3.Error) as e:  # history is a convenience
            logger.warning(f"Score history not read ({type(e).__name__}: {e})")
            runs = []
        measured = deep_investigation_estimate({"url": repo.html_url}, runs)
        if measured is None:
            return None
        default = config.estimated_tokens_per_deep_investigation
        return max(default // 4, min(default * 4, measured))

    def latest_report(self, repo: str) -> dict[str, Any] | None:
        """Most recent report for `repo` (URL or `owner/name`): from this process,
        else from the store, so a restart keeps it (see `ReportStore.latest_report`)."""
        ref = RepoRef.parse(repo)
        with self._lock:
            report = self._reports.get(_name_key(ref.full_name))
        if report is not None:
            return report
        try:
            return self.store.latest_report(ref.html_url)
        except (OSError, sqlite3.Error) as e:
            logger.warning(f"Stored report not read ({type(e).__name__}: {e})")
            return None

    def list_reports(self) -> list[dict[str, Any]]:
        """Reports to reopen, newest first: this process's, then the store's."""
        with self._lock:
            listed = [
                {
                    "repository": name,
                    "overall_score": r.get("overall_score"),
                    "generated_at": r.get("generated_at"),
                    "issue_counts": r.get("issue_counts"),
                }
                for name, r in reversed(self._reports.items())
            ]
        try:
            stored = self.store.recent_reports(MAX_REPORTS_IN_MEMORY)
        except (OSError, sqlite3.Error) as e:
            logger.warning(f"Stored reports not listed ({type(e).__name__}: {e})")
            stored = []
        seen = {_name_key(str(entry["repository"])) for entry in listed}
        for entry in stored:
            if _name_key(entry["repository"]) not in seen:
                seen.add(_name_key(entry["repository"]))
                listed.append({**entry, "issue_counts": None})
        return listed

    def breaker_state(self) -> dict[str, Any] | None:
        return self.breaker.get_state() if self.breaker else None


def clone_failure(report: dict[str, Any]) -> str | None:
    """Why the report's repository wasn't cloned, or None if it was.

    Without a clone most categories are unassessed, so a score gate or a diff
    over such a report would pass or fail for the wrong reason.
    """
    status = report.get("collector_status", {}).get("repo_clone")
    if not status or status.get("status") == "ok":
        return None  # cloned, or a report from elsewhere that doesn't record it
    return str(status.get("detail") or status.get("status"))


def unassessed_reason(report: dict[str, Any]) -> str:
    """Why a report assessed nothing: the clone's and GitHub's failures, as recorded."""
    status = report.get("collector_status", {})
    reasons = [
        str(entry.get("detail") or entry.get("status"))
        for name in ("repo_clone", "github_metadata")
        if (entry := status.get(name)) and entry.get("status") != "ok"
    ]
    return "; ".join(reasons) or "no category could be assessed"


def report_slug(repository: dict[str, Any]) -> str:
    """`owner__name` for report file names, with anything but `[A-Za-z0-9._-]`
    replaced: a report reopened from the store can't steer the write elsewhere."""
    name = str(repository.get("full_name") or repository.get("name") or "repository")
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", name.replace("/", "__")).strip(".")
    return slug[:120] or "repository"


def save_report(
    report: dict[str, Any], output_dir: Path, formats: tuple[str, ...] = ("json", "md", "sarif")
) -> list[Path]:
    """Write `report` in each requested format; returns the written paths."""
    output_dir.mkdir(parents=True, exist_ok=True)
    repo = report.get("repository", {})
    slug = report_slug(repo)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
    paths = []
    for fmt in formats:
        path = output_dir / f"{slug}_{stamp}.{EXTENSIONS[fmt]}"
        path.write_text(EXPORTERS[fmt](report), encoding="utf-8")
        paths.append(path)
    return paths


DIFF_FORMATS = ("json", "md")


def save_diff(
    diff: dict[str, Any], output_dir: Path, formats: tuple[str, ...] = DIFF_FORMATS
) -> list[Path]:
    """Write a `compare()` result as `<slug>_diff_<stamp>.json` / `.md` (the head
    report is left out; save it with `save_report`)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    repo = diff.get("repository", {})
    slug = report_slug(repo)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")
    document = {k: v for k, v in diff.items() if k != "head_report"}
    render = {
        "json": lambda: json.dumps(document, indent=2, ensure_ascii=False),
        "md": lambda: diff_to_markdown(document),
    }
    paths = []
    for fmt in formats:
        path = output_dir / f"{slug}_diff_{stamp}.{fmt}"
        path.write_text(render[fmt](), encoding="utf-8")
        paths.append(path)
    return paths
