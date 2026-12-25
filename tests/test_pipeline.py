"""Full graph runs with collectors, clone, and LLM mocked: no network, no git."""

import threading
import time
from collections import Counter
from unittest.mock import MagicMock, patch

import pytest

from drrepo import cancellation
from drrepo.agents.investigator import InvestigationResult
from drrepo.agents.llm import LLMRuntime, TokenBudget
from drrepo.config import Config
from drrepo.errors import InvestigationError, RunCancelled
from drrepo.models import (
    Category,
    CategoryPlan,
    CollectorResult,
    CollectorStatus,
    InvestigationDepth,
    InvestigationPlan,
    Issue,
    Location,
    RepoRef,
    Severity,
    ToolCallTrace,
)
from drrepo.pipeline import (
    COLLECTORS,
    CollectorSpec,
    ReconHandoff,
    RunContext,
    Workflow,
    check_order,
    recon_summary,
)
from drrepo.resilience import CircuitBreaker
from tests.conftest import failed, ok

P = "drrepo.pipeline"
REPO = RepoRef("octo", "demo")


@pytest.fixture
def collectors(github_data, tmp_path):
    """Patch clone + every collector; yields call counts and the fake clone."""
    calls: Counter[str] = Counter()
    clone_dir = tmp_path / "clone"
    clone_dir.mkdir()
    cloned = MagicMock(path=clone_dir)

    def track(name, result):
        def fn(*_a, **_k):
            calls[name] += 1
            return result

        return fn

    results = {
        "clone_repo": (cloned, ok(name="repo_clone")),
        "collect_github_metadata": ok(github_data),
        "collect_repo_layout": ok(
            {
                "file_structure": {"has_tests": True, "has_ci": True, "has_license": True},
                "python_lines": 2000,
            }
        ),
        "collect_static_analysis": ok(
            {
                "findings": [
                    {
                        "tool": "ruff",
                        "rule": "F821",
                        "message": "undefined",
                        "file": "a.py",
                        "line": 1,
                    }
                ]
            }
        ),
        "collect_security": ok({"findings": [], "tool_status": {"bandit": "ok"}}),
        "collect_dependency_audit": ok(
            {"packages_checked": 3, "vulnerabilities": [], "manifests": ["uv.lock"], "unpinned": []}
        ),
    }
    patches = [
        patch(f"{P}.{name}", side_effect=track(name, result)) for name, result in results.items()
    ]
    for p in patches:
        p.start()
    yield {"calls": calls, "cloned": cloned}
    for p in patches:
        p.stop()


def _client():
    client = MagicMock()
    client.invoke.return_value = MagicMock(content="narrative", usage_metadata={"total_tokens": 10})
    return client


def _ctx(config=None, client="default", budget=None, breaker=None, progress=None):
    ctx = RunContext(
        config=config or Config(groq_api_key="k"),
        llm=LLMRuntime(
            client=_client() if client == "default" else client, breaker=breaker, budget=budget
        ),
    )
    if progress:
        ctx.progress = progress
    return ctx


SHALLOW = Config(groq_api_key="k", enable_deep_investigation=False)


def _plan(*deep):
    return InvestigationPlan(
        plans={
            c.value: CategoryPlan(
                c, InvestigationDepth.DEEP if c in deep else InvestigationDepth.SHALLOW, "r"
            )
            for c in Category
        }
    )


def test_end_to_end_shallow(collectors):
    progress: list[str] = []
    report = Workflow().run(REPO, _ctx(SHALLOW, budget=TokenBudget(1000), progress=progress.append))

    assert report["repository"]["full_name"] == "octo/demo"
    assert set(report["category_scores"]) == {c.value for c in Category}
    assert report["category_scores"]["code_quality"]["issues"][0]["severity"] == "high"
    assert all(cs["investigation_depth"] == "shallow" for cs in report["category_scores"].values())
    assert (
        report["investigation_plan"]["security"]["rationale"]
        == "deep investigation disabled by config"
    )
    assert report["collector_status"]["readme"]["status"] == "ok"
    assert "llm_usage" in report and report["drrepo_version"]
    assert progress[0] == "Cloning octo/demo" and progress[-1] == "Analysis complete"
    collectors["cloned"].cleanup.assert_called_once()
    assert "estimated_cost_usd" not in report["llm_usage"]  # no price set


def test_a_price_adds_the_estimated_cost(collectors):
    budget = TokenBudget(1000)
    budget.record(500_000, "planner")
    priced = Config(
        groq_api_key="k", enable_deep_investigation=False, llm_cost_per_million_tokens=2
    )
    report = Workflow().run(REPO, _ctx(priced, budget=budget))
    assert report["llm_usage"]["estimated_cost_usd"] >= 1.0


def test_every_node_runs_exactly_once(collectors):
    workflow = Workflow()
    with patch.object(workflow, "analyze_category", wraps=workflow.analyze_category) as analyze:
        workflow.run(REPO, _ctx(SHALLOW))
    assert Counter(call.args[0] for call in analyze.call_args_list) == Counter(set(Category))
    assert all(n == 1 for n in collectors["calls"].values())


def test_a_run_reports_its_stage_timings(collectors):
    from drrepo.report.schema import validate

    report = Workflow().run(REPO, _ctx(SHALLOW))
    timings = report["timings"]
    assert set(timings["categories"]) == {c.value for c in Category}
    assert set(timings["collectors"]) >= {"security", "repo_layout"}
    assert timings["total_seconds"] >= max(timings["collectors"].values())
    assert "clone_seconds" in timings
    validate(report)


def test_collector_order_is_checked_when_the_workflow_is_built():
    check_order(COLLECTORS)

    def spec(name, *after):
        return CollectorSpec(name, lambda _s, _c: None, after=after)

    with pytest.raises(ValueError, match="unknown collectors \\['nope'\\]"):
        Workflow(collectors=(spec("a", "nope"),))
    with pytest.raises(ValueError, match="a cycle"):
        Workflow(collectors=(spec("a", "b"), spec("b", "a")))
    with pytest.raises(ValueError, match="duplicate"):
        Workflow(collectors=(spec("a"), spec("a")))


def test_a_collector_starts_after_its_predecessors_and_sees_their_results(collectors):
    order: list[str] = []
    seen: dict[str, set[str]] = {}

    def spec(name, *after, delay=0.0):
        def run(state, _ctx):
            time.sleep(delay)
            seen[name] = set(state["collector_results"])
            order.append(name)
            return CollectorResult(name, CollectorStatus.OK, {})

        return CollectorSpec(name, run, after=after)

    workflow = Workflow(
        collectors=(spec("slow", delay=0.2), spec("fast"), spec("join", "slow", "fast"))
    )
    workflow.run(REPO, _ctx(SHALLOW))
    assert order == ["fast", "slow", "join"]  # the first two ran at the same time
    assert {"slow", "fast", "repo_clone"} <= seen["join"]
    assert "slow" not in seen["fast"]


def test_one_workflow_serves_concurrent_runs(collectors):
    workflow = Workflow()
    seen: dict[str, list[str]] = {"a": [], "b": []}
    errors: list[BaseException] = []

    def run(tag):
        try:
            workflow.run(REPO, _ctx(SHALLOW, progress=seen[tag].append))
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=run, args=(t,)) for t in seen]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors
    # Each run's progress went only to its own callback.
    assert seen["a"].count("Analysis complete") == 1 and seen["b"].count("Analysis complete") == 1


def test_cleanup_even_when_a_stage_fails(collectors):
    workflow = Workflow()
    with (
        patch(f"{P}.synthesize_report", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError),
    ):
        workflow.run(REPO, _ctx(SHALLOW))
    collectors["cloned"].cleanup.assert_called_once()


def test_no_clone_skips_clone_collectors_uniformly(collectors):
    with patch(f"{P}.clone_repo", return_value=(None, failed("private", name="repo_clone"))):
        report = Workflow().run(REPO, _ctx(SHALLOW))
    status = report["collector_status"]
    assert {
        status[n]["detail"]
        for n in ("repo_layout", "static_analysis", "security", "dependency_audit")
    } == {"no clone"}
    assert collectors["calls"]["collect_static_analysis"] == 0
    assert report["category_scores"]["code_quality"]["assessed"] is False


def test_no_llm_is_fully_deterministic(collectors):
    report = Workflow().run(REPO, _ctx(Config(), client=None))
    assert report["investigation_plan"]["security"]["rationale"] == "no LLM provider configured"
    assert report["overall_score"] > 0


def test_deep_merges_investigator_issues_and_rescores(collectors):
    (collectors["cloned"].path / "b.py").write_text("x = 1\n" * 20, encoding="utf-8")
    workflow = Workflow()
    extra = Issue(
        Severity.HIGH,
        Category.CODE_QUALITY,
        "Swallowed exception",
        "d",
        "r",
        "investigator:code_quality",
        locations=[Location("b.py", 9)],
    )
    result = InvestigationResult(
        summary="deep summary",
        issues=[extra],
        trace=[ToolCallTrace("read_file", {"path": "b.py"}, "obs")],
    )
    with (
        patch(f"{P}.LeadInvestigator") as lead,
        patch(f"{P}.investigate", return_value=result) as inv,
    ):
        lead.return_value.plan.return_value = _plan(Category.CODE_QUALITY)
        report = workflow.run(REPO, _ctx(budget=TokenBudget(100_000)))

    cq = report["category_scores"]["code_quality"]
    assert cq["investigation_depth"] == "deep" and cq["summary"] == "deep summary"
    assert {i["source"] for i in cq["issues"]} == {
        "ruff",
        "investigator:code_quality",
    }  # recon kept
    assert cq["investigation_trace"][0]["tool"] == "read_file"
    kwargs = inv.call_args.kwargs
    assert {"read_file", "run_scanner_on_path"} <= {t.name for t in kwargs["tools"]}
    assert kwargs["known_issues"]  # recon issues passed so they aren't repeated

    shallow = Workflow().run(REPO, _ctx(SHALLOW))
    assert cq["score"] < shallow["category_scores"]["code_quality"]["score"]


def test_deep_failure_falls_back_to_shallow_with_note(collectors):
    with (
        patch(f"{P}.LeadInvestigator") as lead,
        patch(
            f"{P}.investigate",
            side_effect=InvestigationError("reached its 8-tool-call budget before concluding"),
        ),
    ):
        lead.return_value.plan.return_value = _plan(Category.SECURITY)
        report = Workflow().run(REPO, _ctx())
    security = report["category_scores"]["security"]
    assert security["investigation_depth"] == "shallow"
    assert "tool-call budget" in security["notes"][-1]


BUDGETED = {
    "groq_api_key": "k",
    "estimated_tokens_per_deep_investigation": 12_000,
    "estimated_tokens_per_summary": 1_000,
    "enable_llm_judgment": True,
    "enable_agent_critic": True,
}


def test_budget_caps_deep_count(collectors):
    with patch(f"{P}.LeadInvestigator") as lead:
        lead.return_value.plan.return_value = InvestigationPlan.all_shallow("x")
        Workflow().run(REPO, _ctx(Config(**BUDGETED), budget=TokenBudget(25_000)))
    # 7k set aside (planner, five summaries, rubric); a unit is half of a deep run
    # plus its critic call: (25k - 7k) // ((12k + 1k) / 2) = 2.
    assert lead.return_value.plan.call_args.args[1] == 2


def test_a_tight_budget_keeps_room_for_the_summaries(collectors):
    with patch(f"{P}.LeadInvestigator") as lead:
        lead.return_value.plan.return_value = InvestigationPlan.all_shallow("x")
        Workflow().run(REPO, _ctx(Config(**BUDGETED), budget=TokenBudget(10_000)))
    assert lead.return_value.plan.call_args.args[1] == 0  # 3k left after the reserve


def test_measured_cost_sizes_the_budget(collectors):
    ctx = _ctx(Config(**BUDGETED), budget=TokenBudget(25_000))
    ctx.deep_investigation_tokens = 5_000  # history says deep runs are cheap here
    with patch(f"{P}.LeadInvestigator") as lead:
        lead.return_value.plan.return_value = InvestigationPlan.all_shallow("x")
        report = Workflow().run(REPO, ctx)
    assert lead.return_value.plan.call_args.args[1] == 6  # 18k // ((5k + 1k) / 2)
    assert report["llm_usage"]["deep_estimate"] == {"tokens": 5_000, "source": "history"}


def test_open_breaker_short_circuits_later_runs(collectors):
    """In-flight parallel calls may each fail once, but once the shared breaker is
    open, every later LLM call -- including the whole next run -- short-circuits."""
    breaker = CircuitBreaker(failure_threshold=1, timeout=600)
    client = MagicMock()
    client.invoke.side_effect = ConnectionError("quota exhausted")
    workflow = Workflow()
    with patch("drrepo.resilience.time.sleep"):
        first = workflow.run(REPO, _ctx(SHALLOW, client=client, breaker=breaker))
        assert breaker.get_state()["state"] == "open"
        assert first["overall_score"] > 0
        calls = client.invoke.call_count
        second = workflow.run(REPO, _ctx(SHALLOW, client=client, breaker=breaker))
    assert client.invoke.call_count == calls
    assert any(
        "CircuitOpenError" in n for cs in second["category_scores"].values() for n in cs["notes"]
    )


def test_readme_falls_back_to_clone(collectors):
    layout = ok({"file_structure": {}, "readme_content": "# From clone\n\n## Usage\n"})
    with (
        patch(f"{P}.collect_github_metadata", return_value=failed("rate limited")),
        patch(f"{P}.collect_repo_layout", return_value=layout),
    ):
        report = Workflow().run(REPO, _ctx(SHALLOW))
    assert report["category_scores"]["documentation"]["assessed"] is True
    assert report["repository"]["name"] == "demo"  # from the RepoRef


def test_readme_comes_from_the_analyzed_commit_not_the_api(github_data):
    """The GitHub API serves HEAD's README; a pinned analysis must read the clone's."""
    from drrepo.pipeline import _readme

    def state(layout_readme):
        return {
            "collector_results": {
                "github_metadata": ok({**github_data, "readme_content": "# HEAD\n"}),
                "repo_layout": ok({"readme_content": layout_readme}),
            }
        }

    pinned = _readme(state("# Pinned\n\n## Installation\n\n## Usage\n"), None)  # type: ignore[arg-type]
    assert pinned.data["section_count"] == 3
    api_fallback = _readme(state(""), None)  # type: ignore[arg-type]
    assert api_fallback.data["section_count"] == 1  # the clone had no README


def test_recon_summary_counts():
    results = {
        "security": ok(
            {
                "findings": [
                    {"tool": "secret_scan", "severity": "CRITICAL"},
                    {"tool": "bandit", "severity": "LOW"},
                ]
            }
        ),
        "static_analysis": CollectorResult.skipped("static_analysis", "no clone"),
    }
    summary = recon_summary(results)
    assert summary["possible_secrets"] == 1 and summary["high_severity_security_findings"] == 1
    assert summary["static_analysis_findings"] == "unavailable"


def test_report_records_the_analyzed_commit(collectors):
    with patch(
        f"{P}.clone_repo",
        return_value=(
            collectors["cloned"],
            ok({"commit_sha": "d" * 40, "ref": "v2"}, name="repo_clone"),
        ),
    ):
        report = Workflow().run(REPO, _ctx(SHALLOW), ref="v2")
    assert report["repository"]["commit_sha"] == "d" * 40
    assert report["repository"]["ref"] == "v2"


def test_fabricated_agent_findings_are_dropped_and_noted(collectors):
    """End to end: a finding that cites a file the clone doesn't have never reaches the report."""
    (collectors["cloned"].path / "real.py").write_text("print(1)\n", encoding="utf-8")
    fabricated = Issue(
        Severity.CRITICAL,
        Category.SECURITY,
        "Hardcoded key",
        "d",
        "r",
        "investigator:security",
        locations=[Location("does/not/exist.py", 3)],
    )
    unread = Issue(
        Severity.HIGH,
        Category.SECURITY,
        "Weak hash",
        "d",
        "r",
        "investigator:security",
        locations=[Location("real.py", 1)],
    )
    result = InvestigationResult(summary="s", issues=[fabricated, unread], trace=[])
    with (
        patch(f"{P}.LeadInvestigator") as lead,
        patch(f"{P}.investigate", return_value=result),
    ):
        lead.return_value.plan.return_value = _plan(Category.SECURITY)
        report = Workflow().run(REPO, _ctx(budget=TokenBudget(100_000)))

    security = report["category_scores"]["security"]
    titles = {i["title"]: i["severity"] for i in security["issues"]}
    assert "Hardcoded key" not in titles
    assert titles["[unverified] Weak hash"] == "low"
    assert any(n.startswith("Grounding check:") for n in security["notes"])


def test_a_crashing_collector_degrades_instead_of_failing_the_run(collectors):
    with patch(f"{P}.collect_security", side_effect=KeyError("boom")):
        report = Workflow().run(REPO, _ctx(SHALLOW))
    status = report["collector_status"]["security"]
    assert status["status"] == "error" and "KeyError" in status["detail"]
    assert report["category_scores"]["security"]["assessed"] is False
    assert report["category_scores"]["code_quality"]["assessed"] is True  # the rest carried on


def test_lite_investigation_gets_half_the_tool_calls(collectors):
    plan = _plan()
    plan.plans["security"] = CategoryPlan(Category.SECURITY, InvestigationDepth.LITE, "borderline")
    result = InvestigationResult(summary="lite summary", issues=[], trace=[])
    config = Config(groq_api_key="k", max_tool_calls_per_investigator=8)
    with (
        patch(f"{P}.LeadInvestigator") as lead,
        patch(f"{P}.investigate", return_value=result) as inv,
    ):
        lead.return_value.plan.return_value = plan
        report = Workflow().run(REPO, _ctx(config, budget=TokenBudget(100_000)))
    assert inv.call_args.kwargs["max_tool_calls"] == 4
    assert inv.call_args.kwargs["llm"].label == "investigation:security"
    assert report["category_scores"]["security"]["investigation_depth"] == "lite"


def test_critic_can_be_turned_off(collectors):
    (collectors["cloned"].path / "b.py").write_text("x = 1\n" * 20, encoding="utf-8")
    severe = Issue(
        Severity.CRITICAL,
        Category.SECURITY,
        "Remote code execution",
        "d",
        "r",
        "investigator:security",
        locations=[Location("b.py", 3)],
    )
    result = InvestigationResult(
        summary="s",
        issues=[severe],
        trace=[ToolCallTrace("read_file", {"path": "b.py"}, "obs")],
        evidence={0: "x = 1"},
    )
    config = Config(groq_api_key="k", enable_agent_critic=False)
    with (
        patch(f"{P}.LeadInvestigator") as lead,
        patch(f"{P}.investigate", return_value=result),
        patch(f"{P}.critic_review") as critic,
    ):
        lead.return_value.plan.return_value = _plan(Category.SECURITY)
        report = Workflow().run(REPO, _ctx(config, budget=TokenBudget(100_000)))
    critic.assert_not_called()
    titles = {i["title"]: i["severity"] for i in report["category_scores"]["security"]["issues"]}
    assert titles["Remote code execution"] == "critical"


def test_an_empty_deep_allowance_skips_planning(collectors):
    ctx = _ctx(budget=TokenBudget(100_000))
    ctx.deep_allowed = frozenset()
    with patch(f"{P}.LeadInvestigator") as lead:
        report = Workflow().run(REPO, ctx)
    lead.assert_not_called()
    assert report["investigation_plan"]["security"]["rationale"] == (
        "no category changed since the base commit"
    )


def test_investigators_get_working_tools(collectors):

    seen = {}

    def fake_investigate(**kwargs):
        tool = {t.name: t for t in kwargs["tools"]}["list_directory"]
        seen["listing"] = tool.invoke({"path": "."})
        seen["type"] = type(tool).__name__
        return InvestigationResult(summary="s", issues=[], trace=[])

    with (
        patch(f"{P}.LeadInvestigator") as lead,
        patch(f"{P}.investigate", side_effect=fake_investigate),
    ):
        lead.return_value.plan.return_value = _plan(Category.SECURITY)
        Workflow().run(REPO, _ctx(budget=TokenBudget(100_000)))
    assert seen["type"] == "StructuredTool" and "ERROR" not in seen["listing"]


def test_investigators_see_only_their_own_recon(collectors):
    seen = {}

    def fake_investigate(**kwargs):
        seen[kwargs["category"]] = set(kwargs["recon_data"])
        return InvestigationResult(summary="s", issues=[], trace=[])

    with (
        patch(f"{P}.LeadInvestigator") as lead,
        patch(f"{P}.investigate", side_effect=fake_investigate),
    ):
        lead.return_value.plan.return_value = _plan(Category.SECURITY)
        Workflow().run(REPO, _ctx(budget=TokenBudget(100_000)))
    assert seen[Category.SECURITY] <= {
        "security",
        "infrastructure",
        "scorecard",
        "secret_history",
        "injection_scan",
    }
    assert "security" in seen[Category.SECURITY]


def test_parallel_investigations_can_be_capped():
    unlimited = RunContext(config=Config(), llm=LLMRuntime(client=None))
    with unlimited.investigation_slot():
        pass
    capped = RunContext(
        config=Config(llm_max_parallel_investigations=1), llm=LLMRuntime(client=None)
    )
    acquired: list[bool] = []
    with capped.investigation_slot():
        other = threading.Thread(
            target=lambda: acquired.append(capped._slots.acquire(timeout=0.05))
        )
        other.start()
        other.join()
    assert acquired == [False]  # the one slot was held


@pytest.mark.parametrize("stop_at", ["Synthesizing report", "automated pass complete"])
def test_a_progress_callback_can_cancel_a_run(collectors, stop_at):
    """The terminal UI cancels by raising a BaseException from the progress callback:
    `emit` must let it through (it swallows only Exception), from the run thread and
    from a category thread, and the clone must still be removed."""
    from drrepo.interfaces.tui import RunCancelled

    def progress(message: str) -> None:
        if stop_at in message:
            raise RunCancelled

    with pytest.raises(RunCancelled):
        Workflow().run(REPO, _ctx(SHALLOW, progress=progress))
    collectors["cloned"].cleanup.assert_called_once()


def test_a_set_cancel_event_stops_every_thread_of_the_run(collectors):
    """Setting `ctx.cancel` reaches the collector threads: a collector waiting in a
    cancellable sleep wakes at once, the run raises RunCancelled, and the clone is
    still removed."""
    ctx = _ctx(SHALLOW)
    ctx.cancel = threading.Event()

    def stop(_state, _ctx):
        ctx.cancel.set()
        return ok(name="stopper")

    def waits(_state, _ctx):
        cancellation.sleep(30)  # raises RunCancelled when the event is set
        return ok(name="waiter")

    specs = (CollectorSpec("stopper", stop), CollectorSpec("waiter", waits))
    started = time.monotonic()
    with pytest.raises(RunCancelled):
        Workflow(collectors=specs).run(REPO, ctx)
    assert time.monotonic() - started < 5
    collectors["cloned"].cleanup.assert_called_once()


def test_a_crashing_category_is_reported_unassessed_instead_of_failing_the_run(collectors):
    workflow = Workflow()
    analyst = workflow.analysts[Category.SECURITY]
    with patch.object(analyst, "assess", side_effect=RuntimeError("analyst bug")):
        report = workflow.run(REPO, _ctx(SHALLOW))
    security = report["category_scores"]["security"]
    assert security["assessed"] is False
    assert "RuntimeError" in security["notes"][0]
    assert report["category_scores"]["code_quality"]["assessed"] is True


def test_a_crash_after_the_investigation_keeps_the_shallow_finding(collectors):
    result = InvestigationResult(summary="deep", issues=[])
    with (
        patch(f"{P}.LeadInvestigator") as lead,
        patch(f"{P}.investigate", return_value=result),
        patch(f"{P}.ground_issues", side_effect=RuntimeError("grounding bug")),
    ):
        lead.return_value.plan.return_value = _plan(Category.SECURITY)
        report = Workflow().run(REPO, _ctx())
    security = report["category_scores"]["security"]
    assert security["investigation_depth"] == "shallow"
    assert "internal error (RuntimeError)" in security["notes"][-1]


def test_a_kept_clone_and_recon_are_reused_by_the_next_run(collectors):
    handoff = ReconHandoff()
    first = _ctx(SHALLOW)
    first.keep_recon = handoff
    Workflow().run(REPO, first)
    collectors["cloned"].cleanup.assert_not_called()  # kept for the next run
    assert handoff.clone is collectors["cloned"]
    assert collectors["calls"]["clone_repo"] == 1

    second = _ctx(SHALLOW)
    second.reuse_recon = handoff
    report = Workflow().run(REPO, second)
    assert collectors["calls"]["clone_repo"] == 1  # not cloned again
    assert collectors["calls"]["collect_static_analysis"] == 1  # nor scanned again
    assert report["category_scores"]["code_quality"]["issues"]  # the first pass's findings
    collectors["cloned"].cleanup.assert_called_once()  # the taker removed it
    handoff.release()  # nothing left to remove
    collectors["cloned"].cleanup.assert_called_once()


def test_a_kept_clone_nobody_takes_is_released(collectors):
    handoff = ReconHandoff()
    ctx = _ctx(SHALLOW)
    ctx.keep_recon = handoff
    Workflow().run(REPO, ctx)
    handoff.release()
    collectors["cloned"].cleanup.assert_called_once()


def test_a_failed_run_keeps_nothing(collectors):
    handoff = ReconHandoff()
    ctx = _ctx(SHALLOW)
    ctx.keep_recon = handoff
    with (
        patch(f"{P}.synthesize_report", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError),
    ):
        Workflow().run(REPO, ctx)
    assert handoff.clone is None
    collectors["cloned"].cleanup.assert_called_once()


def test_an_investigation_the_primary_refuses_is_retried_on_the_fallback(collectors):
    # A daily-quota 429 mid-run: the investigation starts again on FALLBACK_PROVIDER
    # instead of dropping to the shallow pass, and the primary's breaker trips.
    quota = Exception("Rate limit reached on tokens per day (TPD)")
    quota.status_code = 429  # type: ignore[attr-defined]
    refused = InvestigationError("failed: daily quota")
    refused.__cause__ = quota
    result = InvestigationResult(summary="from the fallback", issues=[], trace=[])
    budget = TokenBudget(100_000)
    ctx = _ctx(budget=budget, breaker=CircuitBreaker(name="primary"))
    ctx.llm.fallback = LLMRuntime(
        client=_client(), breaker=CircuitBreaker(name="backup"), budget=budget, provider="b"
    )
    with (
        patch(f"{P}.LeadInvestigator") as lead,
        patch(f"{P}.investigate", side_effect=[refused, result]) as inv,
    ):
        lead.return_value.plan.return_value = _plan(Category.SECURITY)
        report = Workflow().run(REPO, ctx)
    first, second = (call.kwargs["llm"] for call in inv.call_args_list)
    assert first.label == "investigation:security"
    assert second.label == "fallback:investigation:security" and second.provider == "b"
    assert ctx.llm.breaker is not None and ctx.llm.breaker.is_rejecting()
    assert report["category_scores"]["security"]["investigation_depth"] == "deep"


def test_an_investigation_on_the_fallback_runs_under_the_fallbacks_own_limits(collectors):
    # OpenAI primary (large context, no parallel cap), Groq fallback (free-tier limits):
    # the retried investigation must fit Groq's, not OpenAI's.
    quota = Exception("Rate limit reached on tokens per day (TPD)")
    quota.status_code = 429  # type: ignore[attr-defined]
    refused = InvestigationError("failed: quota")
    refused.__cause__ = quota
    result = InvestigationResult(summary="ok", issues=[], trace=[])
    budget = TokenBudget(100_000)
    primary = Config(model_provider="openai", openai_api_key="o", groq_api_key="g")
    fallback = primary.with_provider("groq")  # as fallback_config() builds it
    assert primary.investigation_context_tokens != fallback.investigation_context_tokens
    ctx = RunContext(
        config=primary,
        llm=LLMRuntime(client=_client(), breaker=CircuitBreaker(name="p"), budget=budget),
        fallback_config=fallback,
    )
    ctx.llm.fallback = LLMRuntime(
        client=_client(), budget=budget, label="fallback:other", provider="groq"
    )
    held: list[bool] = []

    def run(**kwargs):
        if kwargs["llm"].is_fallback:  # its own provider's slot is the one held
            assert ctx._fallback_slots is not None
            held.append(not ctx._fallback_slots.acquire(blocking=False))
        if len(held) == 0:
            raise refused
        return result

    with (
        patch(f"{P}.LeadInvestigator") as lead,
        patch(f"{P}.investigate", side_effect=run) as inv,
    ):
        lead.return_value.plan.return_value = _plan(Category.SECURITY)
        Workflow().run(REPO, ctx)
    first, second = (call.kwargs for call in inv.call_args_list)
    assert first["context_tokens"] == primary.investigation_context_tokens
    assert second["context_tokens"] == fallback.investigation_context_tokens
    assert second["timeout_seconds"] == fallback.investigator_timeout_seconds
    assert second["reserve_tokens"] == fallback.max_tokens
    assert held == [True]  # Groq's one slot


def test_an_investigation_failure_without_a_fallback_keeps_the_shallow_pass(collectors):
    refused = InvestigationError("failed: boom")
    refused.__cause__ = RuntimeError("boom")
    with (
        patch(f"{P}.LeadInvestigator") as lead,
        patch(f"{P}.investigate", side_effect=refused) as inv,
    ):
        lead.return_value.plan.return_value = _plan(Category.SECURITY)
        report = Workflow().run(REPO, _ctx(budget=TokenBudget(100_000)))
    assert inv.call_count == 1
    assert report["category_scores"]["security"]["investigation_depth"] == "shallow"


def test_a_cancel_as_a_reused_clone_is_taken_still_removes_it(collectors):
    handoff = ReconHandoff()
    first = _ctx(SHALLOW)
    first.keep_recon = handoff
    Workflow().run(REPO, first)

    def cancel_on_reuse(message):
        if message.startswith("Reusing the clone"):
            raise RunCancelled

    second = _ctx(SHALLOW, progress=cancel_on_reuse)
    second.reuse_recon = handoff
    with pytest.raises(RunCancelled):
        Workflow().run(REPO, second)
    collectors["cloned"].cleanup.assert_called_once()  # taken, so this run removed it
