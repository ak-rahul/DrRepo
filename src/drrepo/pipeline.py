"""The analysis pipeline: clone -> recon -> plan -> investigate -> synthesize.

    clone ─► collectors (thread pool, each once its `after` are done) ─► planner
          ─► 5 categories (in parallel) ─► synthesizer

    repo_layout ─────┐
    github_metadata ─┴─► readme, claims        security ─► secret_history

Design:
- **Built once, run many times.** `Workflow` holds no per-run state. Every
  run-specific collaborator (config, LLM runtime with a fresh token budget,
  dependency cache, progress callback) travels in a `RunContext`, so one
  `Workflow` serves concurrent runs.
- **Recon is declarative.** `COLLECTORS` lists `CollectorSpec`s; a spec starts
  as soon as the collectors in its `after` have finished, and gets a snapshot of
  their results. A spec that needs a clone is skipped uniformly when there is none.
- **Typed state.** Stages exchange `CollectorResult`/`CategoryFinding` objects;
  only the final `Report` is converted to a dict.
- **Cloning happens first**, in `Workflow.run`, and is cleaned up in `finally`.
"""

from __future__ import annotations

import contextlib
import dataclasses
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict

from drrepo import cancellation
from drrepo.agents.analysts import default_analysts
from drrepo.agents.analysts.base import (
    MAX_AGENT_PENALTY,
    Analyst,
    Assessment,
    Recon,
    collector_data,
    merge_issues,
)
from drrepo.agents.critic import review as critic_review
from drrepo.agents.fixer import FixResult
from drrepo.agents.fixer import suggest as suggest_fixes
from drrepo.agents.grounding import ground_issues
from drrepo.agents.investigator import investigate
from drrepo.agents.llm import LLMOutcomes, LLMRuntime
from drrepo.agents.planner import LeadInvestigator
from drrepo.agents.symbols import SymbolIndex
from drrepo.agents.tools import build_tools
from drrepo.config import Config
from drrepo.errors import InvestigationError, RunCancelled
from drrepo.log import logger
from drrepo.models import (
    Category,
    CategoryFinding,
    CollectorResult,
    CollectorStatus,
    InvestigationDepth,
    InvestigationPlan,
    RepoRef,
    Report,
)
from drrepo.recon.claims import collect_claims
from drrepo.recon.clone import ClonedRepo, clone_repo, remove_scanner_ignore_files
from drrepo.recon.complexity import collect_complexity
from drrepo.recon.dependencies import DependencyLookupCache, collect_dependency_audit
from drrepo.recon.doc_checks import collect_doc_checks
from drrepo.recon.files import collect_repo_layout
from drrepo.recon.github import collect_github_metadata
from drrepo.recon.infrastructure import collect_infrastructure
from drrepo.recon.injection import collect_injection_scan
from drrepo.recon.readme import analyze_readme
from drrepo.recon.scanners import collect_security, collect_static_analysis
from drrepo.recon.scorecard import collect_scorecard
from drrepo.recon.secret_history import collect_secret_history
from drrepo.report.provenance import build_provenance
from drrepo.report.suppressions import (
    REPOSITORY_FILE,
    Suppression,
    SuppressionError,
    SuppressionResult,
)
from drrepo.report.suppressions import apply as apply_suppressions
from drrepo.report.suppressions import load_file as load_suppression_file
from drrepo.report.synthesis import dependency_inventory, synthesize_report
from drrepo.usage import estimated_cost
from drrepo.version import __version__

ProgressCallback = Callable[[str], None]
# How far past its planned cost (`RunContext.deep_estimate`, halved for lite) one
# investigation may run before it must submit what it found.
INVESTIGATION_TOKEN_SLACK = 1.5


def _no_progress(_message: str) -> None:
    return None


# ------------------------------------------------------------- context ---


@dataclass
class RunTimings:
    """Wall-clock seconds of one run's stages, recorded from the pipeline's threads.
    In the report as `timings`."""

    started: float = field(default_factory=time.monotonic)
    stages: dict[str, float] = field(default_factory=dict)
    collectors: dict[str, float] = field(default_factory=dict)
    categories: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @contextlib.contextmanager
    def measure(self, group: dict[str, float], name: str) -> Any:
        """Record the time the `with` block takes as `group[name]` (also on error)."""
        start = time.monotonic()
        try:
            yield
        finally:
            with self._lock:
                group[name] = time.monotonic() - start

    def to_dict(self) -> dict[str, Any]:
        def rounded(group: dict[str, float]) -> dict[str, float]:
            return {name: round(seconds, 1) for name, seconds in sorted(group.items())}

        with self._lock:
            return {
                "total_seconds": round(time.monotonic() - self.started, 1),
                **{f"{name}_seconds": round(s, 1) for name, s in sorted(self.stages.items())},
                "collectors": rounded(self.collectors),
                "categories": rounded(self.categories),
            }


@dataclass
class ReconHandoff:
    """One run's clone and recon, kept for a later run of the same commit.

    `AnalysisService.compare(deep=True)` passes one to the head commit's first
    pass (`RunContext.keep_recon`), which then leaves its clone in place, and to
    the deep pass (`RunContext.reuse_recon`), which takes the clone and the
    collector results instead of cloning and scanning the same commit again. The
    taker owns the clone and removes it; `release` removes one nobody took.
    """

    clone: ClonedRepo | None = None
    clone_result: CollectorResult | None = None
    removed_ignore_files: list[str] = field(default_factory=list)
    results: dict[str, CollectorResult] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def keep(
        self,
        clone: ClonedRepo,
        clone_result: CollectorResult,
        removed: list[str],
        results: dict[str, CollectorResult],
    ) -> None:
        with self._lock:
            self.release_locked()
            self.clone, self.clone_result = clone, clone_result
            self.removed_ignore_files, self.results = list(removed), dict(results)

    def take(self) -> ClonedRepo | None:
        """The kept clone, now the caller's to remove (None if there is none)."""
        with self._lock:
            clone, self.clone = self.clone, None
            return clone

    def release(self) -> None:
        """Remove a kept clone nobody took."""
        with self._lock:
            self.release_locked()

    def release_locked(self) -> None:
        if self.clone is not None:
            self.clone.cleanup()
            self.clone = None


@dataclass
class RunContext:
    """Everything one run needs besides its state. Built by `AnalysisService`."""

    config: Config
    llm: LLMRuntime
    cache: DependencyLookupCache | None = None
    progress: ProgressCallback = field(default=_no_progress)
    # Suppressions you passed (always applied); the repo's own are added in `Workflow.run`.
    suppressions: list[Suppression] = field(default_factory=list)
    # Measured cost of one deep investigation (from score history); None means
    # use `config.estimated_tokens_per_deep_investigation`.
    deep_investigation_tokens: int | None = None
    # Categories the plan may investigate with tools; None means all (diff mode
    # passes only the categories that got worse).
    deep_allowed: frozenset[str] | None = None
    # The clone's symbol index, shared by every investigation of this run (built
    # lazily on the first symbol tool call). Set by `Workflow.run`.
    symbol_index: SymbolIndex | None = None
    # Stage durations for the report's `timings`. Restarted by `Workflow.run`.
    timings: RunTimings = field(default_factory=RunTimings)
    # Set from another thread to stop the run within about a second (see
    # `drrepo.cancellation`); None means the run can't be cancelled.
    cancel: threading.Event | None = None
    # Leave this run's clone and recon here for a later run of the same commit,
    # or take them from here instead of cloning and scanning (see ReconHandoff).
    keep_recon: ReconHandoff | None = None
    reuse_recon: ReconHandoff | None = None
    # FALLBACK_PROVIDER's configuration (`Config.fallback_config`): its own provider
    # limits apply to work on the fallback runtime. None without a fallback.
    fallback_config: Config | None = None
    # Tokens `AnalysisService` holds against the fallback's own daily limit for this
    # run (released when the run is recorded); 0 means none.
    fallback_hold: int = 0
    # Why this run has no LLM at all ("GROQ_API_KEY not set", the daily limit), for
    # the report's `llm_status`; `llm_requested_off` when you asked for that (--no-llm).
    llm_off_reason: str = ""
    llm_requested_off: bool = False
    # Built from `llm_max_parallel_investigations` (the primary's, the fallback's);
    # None means unlimited.
    _slots: threading.BoundedSemaphore | None = field(init=False, default=None, repr=False)
    _fallback_slots: threading.BoundedSemaphore | None = field(init=False, default=None, repr=False)

    def __post_init__(self) -> None:
        def slots(config: Config) -> threading.BoundedSemaphore | None:
            limit = config.llm_max_parallel_investigations
            return threading.BoundedSemaphore(limit) if limit > 0 else None

        self._slots = slots(self.config)
        if self.fallback_config is not None:
            self._fallback_slots = slots(self.fallback_config)

    def limits_for(self, llm: LLMRuntime) -> Config:
        """The configuration whose provider limits (context size, timeout, completion
        size) apply to calls on `llm`: the fallback's own on the fallback runtime,
        so Groq's free-tier limits follow Groq whichever role it plays."""
        if llm.is_fallback and self.fallback_config is not None:
            return self.fallback_config
        return self.config

    def investigation_slot(self, llm: LLMRuntime | None = None) -> AbstractContextManager[Any]:
        """Hold one of the run's investigation slots for `llm`'s provider (a no-op
        when unlimited). The fallback has its own: its limits are its provider's."""
        on_fallback = llm is not None and llm.is_fallback and self.fallback_config is not None
        slots = self._fallback_slots if on_fallback else self._slots
        return slots if slots is not None else contextlib.nullcontext()

    def deep_estimate(self) -> tuple[int, str]:
        """Tokens one deep investigation is expected to cost, and where that came from."""
        if self.deep_investigation_tokens:
            return self.deep_investigation_tokens, "history"
        return self.config.estimated_tokens_per_deep_investigation, "config"

    def track_llm_outcomes(self) -> LLMOutcomes:
        """Give this run's runtimes (the fallback's included) a fresh `LLMOutcomes`
        that reports each new problem as a progress line."""
        outcomes = LLMOutcomes()
        outcomes.listener = self._llm_problem

        def attach(llm: LLMRuntime) -> LLMRuntime:
            fallback = attach(llm.fallback) if llm.fallback is not None else None
            return dataclasses.replace(llm, outcomes=outcomes, fallback=fallback)

        self.llm = attach(self.llm)
        return outcomes

    def _llm_problem(self, problem: str) -> None:
        message = f"LLM problem: {problem}"
        logger.info(message)  # the failed call itself is already logged as a warning
        try:
            self.progress(message)
        except Exception as e:  # on a model-call thread: never let a UI callback break it
            logger.debug(f"progress callback failed: {e}")

    def llm_status(self) -> dict[str, Any]:
        """The report's `llm_status`: whether the LLM took part, and if not, why.

        `mode` is `llm` (every call worked, perhaps on the fallback provider: see
        `reasons`), `partial` (some failed: those steps show deterministic
        results), `deterministic` (every call failed) or `off` (no LLM for this run)."""
        outcomes = self.llm.outcomes
        succeeded = outcomes.succeeded if outcomes is not None else 0
        failed = outcomes.failed if outcomes is not None else 0
        reasons = list(outcomes.reasons) if outcomes is not None else []
        if not self.llm.available:
            mode = "off"
            reasons = [self.llm_off_reason or "no LLM is configured"]
        elif not failed:
            mode = "llm"
        elif not succeeded:
            mode = "deterministic"
        else:
            mode = "partial"
        status: dict[str, Any] = {
            "mode": mode,
            "reasons": reasons,
            "calls": {"succeeded": succeeded, "failed": failed},
        }
        if mode == "off" and self.llm_requested_off:
            status["requested"] = True
        return status

    def emit(self, message: str) -> None:
        """Log and report one progress step; raise `RunCancelled` if the run was cancelled."""
        if self.cancel is not None and self.cancel.is_set():
            raise RunCancelled
        logger.info(message)
        try:
            self.progress(message)
        except Exception as e:  # a broken UI callback must never break an analysis
            logger.debug(f"progress callback failed: {e}")


class State(TypedDict):
    repo: RepoRef
    description: str
    clone_path: str | None
    # Scanner ignore files deleted from the clone before recon (still reported).
    removed_ignore_files: list[str]
    suppressions: list[Suppression]
    collector_results: dict[str, CollectorResult]
    investigation_plan: InvestigationPlan
    category_findings: dict[str, CategoryFinding]


# ---------------------------------------------------------- collectors ---


@dataclass(frozen=True)
class CollectorSpec:
    name: str
    run: Callable[[State, RunContext], CollectorResult]
    progress: str | None = None
    needs_clone: bool = False
    after: tuple[str, ...] = ()


def _tree_secrets(state: State) -> set[tuple[str, str]]:
    """`(file, rule)` of every secret the tree scanner found: history reports only the rest."""
    security = collector_data(state["collector_results"], "security") or {}
    return {
        (str(f.get("file")), str(f.get("rule")))
        for f in security.get("findings", [])
        if f.get("tool") == "secret_scan"
    }


def _readme(state: State, ctx: RunContext) -> CollectorResult:
    """README from the clone (the exact commit analyzed), falling back to the GitHub
    API, which always serves the default branch's HEAD. SKIPPED (never an analysis
    of "") when neither source is available -- otherwise an upstream failure would
    be reported as "every section missing"."""
    github = collector_data(state["collector_results"], "github_metadata")
    layout = collector_data(state["collector_results"], "repo_layout")
    sources = [data for data in (layout, github) if data is not None]
    if not sources:
        return CollectorResult.skipped("readme", "no README source available")
    # A source that loaded but has no README means the repository has none.
    content = next((d["readme_content"] for d in sources if d.get("readme_content")), "")
    return analyze_readme(content)


COLLECTORS: tuple[CollectorSpec, ...] = (
    CollectorSpec(
        "repo_layout",
        lambda s, c: collect_repo_layout(s["clone_path"] or ""),
        "Mapping repository layout",
        needs_clone=True,
    ),
    CollectorSpec(
        "github_metadata",
        lambda s, c: collect_github_metadata(s["repo"].html_url, c.config),
        "Fetching GitHub metadata",
    ),
    CollectorSpec(
        "static_analysis",
        lambda s, c: collect_static_analysis(s["clone_path"] or "", c.config),
        "Running ruff",
        needs_clone=True,
    ),
    CollectorSpec(
        "security",
        lambda s, c: collect_security(s["clone_path"] or "", c.config),
        "Running bandit, semgrep and the secret scanner",
        needs_clone=True,
    ),
    CollectorSpec(
        "dependency_audit",
        lambda s, c: collect_dependency_audit(s["clone_path"] or "", c.config, cache=c.cache),
        "Auditing dependencies against OSV.dev",
        needs_clone=True,
    ),
    CollectorSpec(
        "infrastructure",
        lambda s, c: collect_infrastructure(s["clone_path"] or "", c.config),
        "Auditing CI workflows and Dockerfiles",
        needs_clone=True,
    ),
    CollectorSpec(
        "scorecard",
        lambda s, c: collect_scorecard(s["repo"].html_url, c.config),
        "Fetching OpenSSF Scorecard",
    ),
    CollectorSpec(
        "doc_checks",
        lambda s, c: collect_doc_checks(s["clone_path"] or ""),
        "Checking documentation links, docstrings and commands",
        needs_clone=True,
    ),
    CollectorSpec(
        "injection_scan",
        lambda s, c: collect_injection_scan(
            s["clone_path"] or "", removed=s.get("removed_ignore_files", [])
        ),
        "Looking for hidden Unicode and text aimed at AI reviewers",
        needs_clone=True,
    ),
    CollectorSpec(
        "complexity",
        lambda s, c: collect_complexity(s["clone_path"] or "", c.config),
        "Measuring complexity and duplication",
        needs_clone=True,
    ),
    CollectorSpec(
        "secret_history",
        lambda s, c: collect_secret_history(
            s["clone_path"] or "", c.config, present=_tree_secrets(s)
        ),
        "Scanning git history for secrets",
        needs_clone=True,
        after=("security",),
    ),
    CollectorSpec("readme", _readme, after=("github_metadata", "repo_layout")),
    CollectorSpec(
        "claims",
        lambda s, c: collect_claims(
            s["clone_path"] or "",
            collector_data(s["collector_results"], "repo_layout"),
            collector_data(s["collector_results"], "github_metadata"),
            s["repo"],
        ),
        "Checking the repository's claims about itself",
        needs_clone=True,
        after=("github_metadata", "repo_layout"),
    ),
)


def check_order(specs: tuple[CollectorSpec, ...]) -> None:
    """Raise ValueError unless every `after` names an earlier-runnable collector:
    no unknown name, no duplicate, no cycle (each would otherwise hang a run)."""
    names = [s.name for s in specs]
    if len(set(names)) != len(names):
        raise ValueError(
            f"duplicate collector names: {sorted(n for n in set(names) if names.count(n) > 1)}"
        )
    known = set(names) | set(_INITIAL_RESULTS)
    done = set(_INITIAL_RESULTS)
    waiting = list(specs)
    while waiting:
        ready = [s for s in waiting if set(s.after) <= done]
        if not ready:
            unknown = sorted({p for s in waiting for p in s.after} - known)
            raise ValueError(
                f"collectors {sorted(s.name for s in waiting)} wait on "
                + (f"unknown collectors {unknown}" if unknown else "each other (a cycle)")
            )
        done |= {s.name for s in ready}
        waiting = [s for s in waiting if s not in ready]


# Results `Workflow.run` records before any collector starts.
_INITIAL_RESULTS = ("repo_clone", "suppressions")


# ------------------------------------------------------------ workflow ---


class Workflow:
    """The analysis pipeline. Stateless between runs; safe to share."""

    def __init__(
        self,
        analysts: dict[Category, Analyst] | None = None,
        collectors: tuple[CollectorSpec, ...] = COLLECTORS,
    ):
        check_order(collectors)
        self.analysts = analysts or default_analysts()
        self.collectors = collectors

    # ---- stages ------------------------------------------------------------

    @staticmethod
    def _run_collector(spec: CollectorSpec, state: State, ctx: RunContext) -> CollectorResult:
        if spec.needs_clone and not state["clone_path"]:
            return CollectorResult.skipped(spec.name, "no clone")
        if spec.progress:
            ctx.emit(spec.progress)
        try:
            with ctx.timings.measure(ctx.timings.collectors, spec.name):
                return spec.run(state, ctx)
        except Exception as e:
            # Collectors report expected failures as skipped/error results; this
            # is the safety net for unexpected ones, so one bad signal can never
            # take the whole analysis down.
            logger.exception(f"collector {spec.name} crashed")
            return CollectorResult(
                spec.name,
                CollectorStatus.ERROR,
                detail=f"unexpected error: {type(e).__name__}: {str(e)[:200]}",
            )

    def _recon(self, state: State, ctx: RunContext) -> None:
        """Run every collector once, each as soon as its `after` have finished."""
        results = state["collector_results"]
        waiting = list(self.collectors)
        running: dict[Future[CollectorResult], CollectorSpec] = {}
        with ThreadPoolExecutor(
            max_workers=max(1, len(self.collectors)), thread_name_prefix="drrepo-collector"
        ) as pool:
            while waiting or running:
                for spec in [s for s in waiting if all(p in results for p in s.after)]:
                    waiting.remove(spec)
                    # A snapshot: the collector sees its predecessors' results, and
                    # nothing another thread is writing.
                    snapshot: State = {**state, "collector_results": dict(results)}
                    future = cancellation.submit(pool, self._run_collector, spec, snapshot, ctx)
                    running[future] = spec
                finished, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in finished:
                    results[running.pop(future).name] = future.result()

    def _plan(self, state: State, ctx: RunContext) -> InvestigationPlan:
        reason = None
        if not ctx.config.enable_deep_investigation:
            reason = "deep investigation disabled by config"
        elif not state["clone_path"]:
            reason = "no clone available to investigate"
        elif not ctx.llm.available:
            reason = "no LLM provider configured"
        elif ctx.deep_allowed is not None and not ctx.deep_allowed:
            reason = "no category changed since the base commit"
        if reason:
            return InvestigationPlan.all_shallow(reason)

        # Reserve budget before the categories run in parallel: checking it inside each
        # category would let all five see a full budget at the same
        # instant and all go deep. One unit is half a deep investigation
        # (a lite one), priced from measured history where available.
        candidates = len(ctx.deep_allowed) if ctx.deep_allowed is not None else len(Category)
        max_units = candidates * InvestigationDepth.DEEP.budget_units
        if ctx.llm.budget is not None:
            estimate, _source = ctx.deep_estimate()
            summary = ctx.config.estimated_tokens_per_summary
            # Set aside what the run spends anyway: the planner call, every
            # category's summary and the documentation rubric. Each deep
            # investigation also pays for one critic call.
            reserve = summary * (1 + len(Category) + int(ctx.config.enable_llm_judgment))
            deep_cost = estimate + (summary if ctx.config.enable_agent_critic else 0)
            unit_cost = max(1, deep_cost // InvestigationDepth.DEEP.budget_units)
            max_units = min(max_units, ctx.llm.budget.affordable_count(unit_cost, reserve))

        ctx.emit("Lead Investigator is planning the investigation")
        with ctx.timings.measure(ctx.timings.stages, "planner"):
            plan = LeadInvestigator(ctx.llm.for_role("planner")).plan(
                recon_summary(state["collector_results"]),
                max_units,
                state["description"],
                allowed=ctx.deep_allowed,
            )
        for name, p in plan.plans.items():
            logger.info(f"Plan for {name}: {p.depth.value} ({p.rationale})")
        return plan

    def _categories(self, state: State, ctx: RunContext) -> None:
        """Every category in parallel. A category that crashes is reported as not
        assessed (excluded from the overall score) instead of failing the run."""

        def run(category: Category) -> CategoryFinding:
            # Wall time, so a wait for an investigation slot counts too.
            with ctx.timings.measure(ctx.timings.categories, category.value):
                try:
                    return self.analyze_category(category, state, ctx)
                except Exception as e:  # a bug in one analyst never costs the report
                    logger.exception(f"category {category.value} crashed")
                    return CategoryFinding(
                        category=category,
                        score=0.0,
                        summary=f"{category.label} could not be assessed: DrRepo hit an internal error.",
                        assessed=False,
                        notes=[
                            f"Internal error while assessing this category ({type(e).__name__})."
                        ],
                    )

        with ThreadPoolExecutor(
            max_workers=max(1, len(self.analysts)), thread_name_prefix="drrepo-category"
        ) as pool:
            futures = {
                category: cancellation.submit(pool, run, category) for category in self.analysts
            }
            state["category_findings"] = {c.value: f.result() for c, f in futures.items()}

    def analyze_category(
        self, category: Category, state: State, ctx: RunContext
    ) -> CategoryFinding:
        """Deterministic assessment, then (if planned) a deep investigation on top of it."""
        analyst = self.analysts[category]
        recon = state["collector_results"]
        today = datetime.now(UTC).date()
        assessment = analyst.assess(recon)
        if ctx.config.enable_llm_judgment and ctx.llm.available:
            # Structured judgment shares the planner's model (both are structured outputs).
            assessment = analyst.judge(
                recon,
                assessment,
                ctx.llm.for_role("planner", label="judgment"),
                state["clone_path"],
            )
        recon_supp = apply_suppressions(assessment.issues, state["suppressions"], today)
        if recon_supp.suppressed or recon_supp.expired:
            rescored = (
                analyst.score_issues(recon, recon_supp.kept)
                if recon_supp.suppressed and assessment.assessed
                else None
            )
            assessment = dataclasses.replace(
                assessment,
                issues=recon_supp.kept,
                score=assessment.score if rescored is None else rescored,
                notes=[*assessment.notes, *recon_supp.notes()],
            )
        shallow = analyst.narrate(assessment, ctx.llm.for_role("narrative"))
        shallow.suppressed = _suppressed_entries(recon_supp)

        depth = state["investigation_plan"].depth_for(category)
        clone_root = state["clone_path"]
        if not depth.investigates or not clone_root:
            ctx.emit(f"{category.label}: automated pass complete")
            return shallow
        try:
            return self._deep_finding(category, depth, assessment, shallow, state, ctx, clone_root)
        except Exception as e:
            # InvestigationError is handled inside; this is the net for a bug in the
            # tools, grounding or critic: the shallow finding stands.
            logger.exception(f"{category.value}: {depth.value} investigation crashed")
            ctx.emit(f"{category.label}: {depth.value} investigation crashed; using automated pass")
            shallow.notes.append(
                f"{depth.value.capitalize()} investigation failed with an internal error "
                f"({type(e).__name__}); showing the automated pass instead."
            )
            return shallow

    def _deep_finding(
        self,
        category: Category,
        depth: InvestigationDepth,
        assessment: Assessment,
        shallow: CategoryFinding,
        state: State,
        ctx: RunContext,
        clone_root: str,
    ) -> CategoryFinding:
        """A tool-calling investigation on top of the shallow finding, grounded,
        critiqued and suppressed; the shallow finding (plus a note) if it fails."""
        analyst = self.analysts[category]
        recon = state["collector_results"]
        today = datetime.now(UTC).date()
        max_tool_calls = ctx.config.max_tool_calls_per_investigator
        if depth is InvestigationDepth.LITE:
            max_tool_calls = max(1, max_tool_calls // 2)
        # The investigation's share of the budget the planner priced it at, with room
        # to run over (so measured costs can grow the next run's estimate). Without
        # it one long investigation spent a whole run's budget and starved the rest.
        estimate, _source = ctx.deep_estimate()
        token_cap = int(
            estimate
            * INVESTIGATION_TOKEN_SLACK
            * depth.budget_units
            / InvestigationDepth.DEEP.budget_units
        )

        tool_args: dict[str, Any] = {
            "clone_root": clone_root,
            "config": ctx.config,
            "cache": ctx.cache,
            # Git history tools read the GitHub API.
            "repo_full_name": state["repo"].full_name if state["repo"].is_github else None,
            "symbol_index": ctx.symbol_index,
            "commit_sha": (collector_data(recon, "repo_clone") or {}).get("commit_sha"),
        }
        tools = build_tools(analyst.tool_families, **tool_args)

        def run_investigation() -> Any:
            # The fallback provider's runtime when the primary can't serve this run.
            llm = ctx.llm.for_role("investigation", label=f"investigation:{category.value}")
            llm = llm.active()
            started = False
            while True:
                try:
                    # Optional cap on concurrent investigations per provider
                    # (LLM_MAX_PARALLEL_INVESTIGATIONS), so small per-minute token
                    # limits aren't hit by every category at once.
                    with ctx.investigation_slot(llm):
                        if not started:
                            started = True
                            ctx.emit(
                                f"{category.label}: {depth.value} investigation started "
                                f"({len(tools)} tools)"
                            )
                        return investigate_with(llm)
                except InvestigationError as e:
                    # The primary refused the account (daily quota, no credits) or its
                    # breaker opened mid-investigation: start again on the fallback.
                    fallback = llm.fallback_for(e.__cause__)
                    if fallback is None:
                        raise
                    ctx.emit(
                        f"{category.label}: retrying the investigation on the fallback provider"
                    )
                    llm = fallback

        def investigate_with(llm: LLMRuntime) -> Any:
            limits = ctx.limits_for(llm)  # the provider serving it: its own limits
            return investigate(
                category=category,
                system_prompt=analyst.investigation_prompt,
                tools=tools,
                llm=llm,
                recon_data={
                    name: r.data
                    for name, r in recon.items()
                    if not analyst.recon_inputs or name in analyst.recon_inputs
                },
                known_issues=shallow.issues,
                max_tool_calls=max_tool_calls,
                timeout_seconds=limits.investigator_timeout_seconds,
                user_context=state["description"],
                context_tokens=limits.investigation_context_tokens,
                reserve_tokens=limits.max_tokens,
                max_issues=ctx.config.max_agent_issues_per_category,
                provider=llm.provider or ctx.config.model_provider,
                token_cap=token_cap,
            )

        try:
            result = run_investigation()
        except InvestigationError as e:
            ctx.emit(
                f"{category.label}: {depth.value} investigation {e.reason}; using automated pass"
            )
            shallow.notes.append(
                f"{depth.value.capitalize()} investigation {e.reason}; showing the automated pass instead."
            )
            return shallow

        grounding = ground_issues(
            result.issues,
            clone_root=clone_root,
            trace=result.trace,
            evidence=result.evidence,
        )
        for issue, reason in grounding.dropped:
            logger.info(f"{category.value}: dropped agent finding {issue.title!r}: {reason}")
        agent_issues = grounding.kept
        critic_note = None
        if ctx.config.enable_agent_critic:
            critique = critic_review(ctx.llm.for_role("critic"), agent_issues, clone_root)
            agent_issues, critic_note = critique.issues, critique.note()
        agent_supp = apply_suppressions(agent_issues, state["suppressions"], today)
        known = {i.dedupe_key() for i in shallow.issues}
        new_issues = [i for i in agent_supp.kept if i.dedupe_key() not in known]
        ctx.emit(
            f"{category.label}: {depth.value} investigation finished "
            f"({len(result.trace)} tool calls, {len(new_issues)} new issues)"
        )
        notes = list(shallow.notes)
        if note := grounding.note():
            notes.append(note)
        if critic_note:
            notes.append(critic_note)
        if result.over_cap:
            notes.append(
                f"The investigation reported {result.over_cap} more finding(s) than the limit "
                f"of {ctx.config.max_agent_issues_per_category}; the least severe were dropped."
            )
        score = shallow.score
        if assessment.assessed:
            score, bounded = analyst.rescore(assessment, new_issues)
            if bounded:
                notes.append(
                    f"Agent findings lowered the score by the maximum of {MAX_AGENT_PENALTY:.0f} "
                    "points; deterministic findings are not bounded."
                )
        return CategoryFinding(
            category=category,
            score=score,
            summary=result.summary or shallow.summary,
            issues=merge_issues(shallow.issues, new_issues),
            assessed=shallow.assessed,
            investigation_depth=depth,
            investigation_trace=result.trace,
            notes=notes,
            suppressed=shallow.suppressed + _suppressed_entries(agent_supp),
        )

    @staticmethod
    def _load_suppressions(
        ctx: RunContext, clone: Path | None
    ) -> tuple[list[Suppression], CollectorResult]:
        """Your suppressions, plus the repository's own `.drrepo.toml` when trusted.

        The outcome is recorded as a `suppressions` entry in collector status, so a
        report always says which suppressions applied, and why a repo file didn't.
        """
        suppressions = list(ctx.suppressions)
        data = {"local": len(suppressions), "repository": 0}
        detail = None
        repo_file = clone / REPOSITORY_FILE if clone else None
        if repo_file is not None and repo_file.is_file():
            if not ctx.config.trust_repo_suppressions:
                detail = f"repository {REPOSITORY_FILE} ignored (TRUST_REPO_SUPPRESSIONS is off)"
            else:
                try:
                    from_repo = load_suppression_file(repo_file, origin="repository")
                except SuppressionError as e:
                    return suppressions, CollectorResult(
                        "suppressions", CollectorStatus.ERROR, data, f"{e}; repository file ignored"
                    )
                suppressions += from_repo
                data["repository"] = len(from_repo)
        return suppressions, CollectorResult("suppressions", CollectorStatus.OK, data, detail)

    @staticmethod
    def _suggest_fixes(report: Report, ctx: RunContext, clone_root: str | None) -> FixResult | None:
        """ENABLE_SUGGESTED_FIXES: patches for the top findings (None when off)."""
        if not ctx.config.enable_suggested_fixes or clone_root is None or not ctx.llm.available:
            return None
        ctx.emit("Suggesting fixes")
        with ctx.timings.measure(ctx.timings.stages, "fixes"):
            result = suggest_fixes(
                ctx.llm.for_role("investigation", label="fixes"),
                report.issues,
                clone_root,
                ctx.config.max_suggested_fixes,
            )
        if note := result.note():
            ctx.emit(note)
        return result

    @staticmethod
    def _synthesize(state: State, ctx: RunContext) -> Report:
        ctx.emit("Synthesizing report")
        results = state["collector_results"]
        github = collector_data(results, "github_metadata") or {}
        layout = collector_data(results, "repo_layout") or {}
        languages = list((layout.get("lines_by_language") or {}).keys())
        repo = state["repo"]
        clone = collector_data(results, "repo_clone") or {}
        repository = {
            "name": github.get("name", repo.name),
            "full_name": github.get("full_name", repo.full_name),
            "url": github.get("url", repo.html_url),
            "description": github.get("description", ""),
            "language": github.get("language") or (languages[0] if languages else "Unknown"),
            "stars": github.get("stars", 0),
            "forks": github.get("forks", 0),
            "license": github.get("license_spdx_id"),
            # The exact code this report describes. `ref` is what was requested,
            # else the default branch (None if neither is known).
            "commit_sha": clone.get("commit_sha"),
            "ref": clone.get("ref") or github.get("default_branch"),
        }
        return synthesize_report(
            repository=repository,
            category_findings=state["category_findings"],
            collector_status={
                n: {"status": r.status.value, "detail": r.detail} for n, r in results.items()
            },
            investigation_plan=state["investigation_plan"],
            generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
            drrepo_version=__version__,
            dependencies=dependency_inventory(collector_data(results, "dependency_audit")),
        )

    # ---- entrypoint --------------------------------------------------------

    def run(
        self, repo: RepoRef, ctx: RunContext, description: str = "", ref: str | None = None
    ) -> dict[str, Any]:
        """Clone (at `ref`, or the default branch), run every stage, clean up.

        Returns `Report.to_dict()` (+ `llm_usage`, `timings`). Raises `RunCancelled`
        once `ctx.cancel` is set (the clone is still removed).
        """
        with cancellation.scope(ctx.cancel):
            return self._run(repo, ctx, description, ref)

    def _run(
        self, repo: RepoRef, ctx: RunContext, description: str, ref: str | None
    ) -> dict[str, Any]:
        ctx.timings = RunTimings()
        ctx.track_llm_outcomes()
        reused = ctx.reuse_recon
        cloned = reused.take() if reused is not None else None
        kept = False
        # From here this run owns `cloned`: anything raised (a cancel during the
        # first emit included) must still remove it.
        try:
            if cloned is not None and reused is not None and reused.clone_result is not None:
                ctx.emit(f"Reusing the clone and recon of {repo.full_name} from the first pass")
                clone_result = reused.clone_result
            else:
                reused = None
                if cloned is not None:  # a kept clone without its recon: not usable
                    stale, cloned = cloned, None
                    stale.cleanup()
                ctx.emit(f"Cloning {repo.full_name}" + (f" at {ref}" if ref else ""))
                with ctx.timings.measure(ctx.timings.stages, "clone"):
                    cloned, clone_result = clone_repo(repo.html_url, ctx.config, ref)
            removed: list[str] = list(reused.removed_ignore_files) if reused else []
            if cloned:
                ctx.symbol_index = SymbolIndex(Path(cloned.path))
                if reused is None and not ctx.config.trust_repo_suppressions:
                    # The repository doesn't configure its scanners (see recon/clone.py).
                    removed = remove_scanner_ignore_files(Path(cloned.path))
                    if removed:
                        logger.info(f"Removed the repository's scanner ignore files: {removed}")
            suppressions, suppression_status = self._load_suppressions(
                ctx, cloned.path if cloned else None
            )
            state: State = {
                "repo": repo,
                "description": description,
                "clone_path": str(cloned.path) if cloned else None,
                "removed_ignore_files": removed,
                "suppressions": suppressions,
                "collector_results": {
                    "repo_clone": clone_result,
                    "suppressions": suppression_status,
                },
                "investigation_plan": InvestigationPlan.all_shallow("not planned yet"),
                "category_findings": {},
            }
            if reused is not None:
                # Collectors are deterministic: the same commit gives the same results.
                state["collector_results"] = {
                    **{n: r for n, r in reused.results.items() if n not in _INITIAL_RESULTS},
                    **state["collector_results"],
                }
            else:
                self._recon(state, ctx)
            state["investigation_plan"] = self._plan(state, ctx)
            self._categories(state, ctx)
            synthesized = self._synthesize(state, ctx)
            # Patches are checked against the clone, so this runs before its cleanup.
            fixes = self._suggest_fixes(synthesized, ctx, str(cloned.path) if cloned else None)
            if cloned and ctx.keep_recon is not None:
                ctx.keep_recon.keep(cloned, clone_result, removed, state["collector_results"])
                kept = True
        finally:
            if cloned and not kept:
                cloned.cleanup()
        report: dict[str, Any] = synthesized.to_dict()
        if fixes is not None:
            report["suggested_fixes"] = fixes.fixes
        report["provenance"] = build_provenance(ctx.config, llm_used=ctx.llm.available)
        report["llm_status"] = ctx.llm_status()
        if ctx.llm.budget is not None:
            estimate, source = ctx.deep_estimate()
            report["llm_usage"] = {
                **ctx.llm.budget.usage(),
                "deep_estimate": {"tokens": estimate, "source": source},
            }
            cost = estimated_cost(
                report["llm_usage"]["used_tokens"], ctx.config.llm_cost_per_million_tokens
            )
            if cost is not None:
                report["llm_usage"]["estimated_cost_usd"] = cost
        report["timings"] = ctx.timings.to_dict()
        ctx.emit("Analysis complete")
        return report


def _suppressed_entries(result: SuppressionResult) -> list[dict[str, Any]]:
    return [{"issue": i.to_dict(), "suppression": s.to_dict()} for i, s in result.suppressed]


def recon_summary(results: Recon) -> dict[str, Any]:
    """Compact recon signals for the planner prompt (counts, not dumps)."""
    github = collector_data(results, "github_metadata") or {}
    layout = collector_data(results, "repo_layout") or {}
    readme = collector_data(results, "readme") or {}
    doc_checks = collector_data(results, "doc_checks")
    claims = collector_data(results, "claims")
    static = collector_data(results, "static_analysis")
    security = collector_data(results, "security")
    deps = collector_data(results, "dependency_audit")
    injection = (collector_data(results, "injection_scan") or {}).get("counts", {})
    findings = (security or {}).get("findings", [])
    return {
        "language": github.get("language"),
        "lines_by_language": layout.get("lines_by_language"),
        "stars": github.get("stars"),
        "archived": github.get("archived"),
        "file_structure": layout.get("file_structure") or github.get("file_structure"),
        "readme_quality_score": readme.get("quality_score"),
        "readme_missing_sections": readme.get("missing_sections"),
        "broken_doc_links": len(doc_checks.get("broken_links", []))
        if doc_checks
        else "unavailable",
        # README or manifest claims the repository contradicts (license, Python, CI...).
        "false_claims": len(claims.get("mismatches", [])) if claims else "unavailable",
        "static_analysis_findings": len(static["findings"]) if static else "unavailable",
        "security_findings": len(findings) if security is not None else "unavailable",
        "possible_secrets": sum(1 for f in findings if f.get("tool") == "secret_scan"),
        "high_severity_security_findings": sum(
            1
            for f in findings
            if str(f.get("severity", "")).upper() in ("HIGH", "ERROR", "CRITICAL")
        ),
        "dependencies_checked": deps.get("packages_checked") if deps else "unavailable",
        "dependency_vulnerabilities": len(deps.get("vulnerabilities", []))
        if deps
        else "unavailable",
        "unpinned_dependencies": len(deps.get("unpinned", [])) if deps else "unavailable",
        # Text aimed at AI reviewers: investigators of this repository should be wary.
        "llm_directives_in_repository": injection.get("llm-directive", 0),
        "hidden_unicode_lines": injection.get("hidden-unicode", 0),
        "collector_status": {n: r.status.value for n, r in results.items()},
    }
