from unittest.mock import MagicMock

import pytest

from drrepo.config import Config
from drrepo.errors import CloneFailedError
from drrepo.report.store import JsonFileStore
from drrepo.service import AnalysisService, save_report
from tests.interfaces.test_cli import REPORT


class TestService:
    def test_one_workflow_shared_collaborators_fresh_budget(self, tmp_path):
        workflow = MagicMock()
        workflow.run.side_effect = lambda repo, ctx, description, ref: dict(REPORT)
        client = MagicMock()
        service = AnalysisService(
            Config(groq_api_key="k"),
            llm_client=client,
            workflow=workflow,
            store=JsonFileStore(tmp_path / "h.json"),
        )
        service.analyze("https://github.com/octo/demo", deep=False)
        service.analyze("github.com/octo/demo.git")

        (repo1, ctx1, _, _), (repo2, ctx2, _, _) = (c.args for c in workflow.run.call_args_list)
        assert repo1 == repo2 and repo1.full_name == "octo/demo"
        assert ctx1.config.enable_deep_investigation is False  # per-run override...
        assert service.config.enable_deep_investigation is True  # ...doesn't leak
        assert ctx1.llm.client is ctx2.llm.client is client
        assert ctx1.llm.breaker is ctx2.llm.breaker is service.breaker
        assert ctx1.cache is ctx2.cache is service.cache
        assert ctx1.llm.budget is not ctx2.llm.budget  # fresh per run
        assert service.latest_report("OCTO/demo")["overall_score"] == 42.0
        assert service.latest_report("https://github.com/octo/demo") is not None
        assert [r["repository"] for r in service.list_reports()] == ["octo/demo"]
        assert (tmp_path / "h.json").exists()  # history recorded

    def test_llm_false_is_fully_deterministic(self, tmp_path):
        workflow = MagicMock()
        workflow.run.side_effect = lambda repo, ctx, description, ref: dict(REPORT)
        service = AnalysisService(
            Config(groq_api_key="k", llm_daily_token_limit=1000),
            llm_client=MagicMock(),
            workflow=workflow,
            store=JsonFileStore(tmp_path / "h.json"),
        )
        report = service.analyze("https://github.com/octo/demo", llm=False)
        ctx = workflow.run.call_args.args[1]
        assert not ctx.llm.available and not ctx.llm.for_role("narrative").available
        assert "daily" not in report.get("llm_usage", {})  # no daily tokens reserved
        assert service.llm_client is not None  # the next run may still use the LLM

    def test_recent_reports_survive_a_restart(self, tmp_path):
        workflow = MagicMock()
        workflow.run.side_effect = lambda repo, ctx, description, ref: dict(REPORT)
        store = JsonFileStore(tmp_path / "h.json")
        AnalysisService(Config(groq_api_key=""), workflow=workflow, store=store).analyze(
            "https://github.com/octo/demo"
        )
        restarted = AnalysisService(Config(groq_api_key=""), workflow=workflow, store=store)
        assert [r["repository"] for r in restarted.list_reports()] == ["octo/demo"]
        assert restarted.latest_report("octo/demo")["overall_score"] == 42.0
        assert restarted.latest_report("octo/other") is None

    def test_an_unreadable_store_lists_only_this_process(self, tmp_path):
        import sqlite3

        store = MagicMock()
        store.recent_reports.side_effect = sqlite3.OperationalError("locked")
        store.latest_report.side_effect = OSError("gone")
        service = AnalysisService(Config(groq_api_key=""), workflow=MagicMock(), store=store)
        assert service.list_reports() == []
        assert service.latest_report("octo/demo") is None

    def test_no_api_key_means_no_llm_client(self):
        assert AnalysisService(Config(groq_api_key=""), workflow=MagicMock()).llm_client is None

    def test_save_report(self, tmp_path):
        paths = save_report(REPORT, tmp_path / "out", ("json", "md"))
        assert [p.suffix for p in paths] == [".json", ".md"]
        assert paths[0].name.startswith("octo__demo_")


def test_ref_is_validated_and_forwarded(tmp_path):
    workflow = MagicMock()
    workflow.run.return_value = dict(REPORT)
    service = AnalysisService(Config(), workflow=workflow, store=JsonFileStore(tmp_path / "h.json"))
    service.analyze("https://github.com/octo/demo", ref="v1.0", record_history=False)
    assert workflow.run.call_args.args[3] == "v1.0"
    with pytest.raises(ValueError, match="not a valid"):
        service.analyze("https://github.com/octo/demo", ref="--upload-pack=x")


def test_deep_estimate_comes_from_history_within_bounds(tmp_path):
    import json

    path = tmp_path / "h.json"
    workflow = MagicMock()
    workflow.run.return_value = dict(REPORT)
    service = AnalysisService(
        Config(estimated_tokens_per_deep_investigation=10_000),
        workflow=workflow,
        store=JsonFileStore(path),
    )

    def estimate_after(tokens: list[int]) -> int | None:
        runs = [
            {
                "repo_key": "https://github.com/octo/demo",
                "timestamp": "2026-11-01T00:00:00+00:00",
                "overall_score": 40.0,
                "deep_tokens": tokens,
            }
        ]
        path.write_text(json.dumps(runs), encoding="utf-8")
        service.analyze("https://github.com/octo/demo")
        return workflow.run.call_args.args[1].deep_investigation_tokens

    assert estimate_after([]) is None  # nothing measured: the configured estimate applies
    assert estimate_after([6_000, 8_000]) == 7_000
    assert estimate_after([400]) == 2_500  # at least a quarter of the configured value
    assert estimate_after([900_000]) == 40_000  # at most four times
    service.analyze("https://github.com/octo/demo", record_history=False)
    assert workflow.run.call_args.args[1].deep_investigation_tokens is None


def _scored(security, issues=(), depth="shallow"):
    report = dict(REPORT)
    report["category_scores"] = {
        "security": {"score": security, "assessed": True, "investigation_depth": depth}
    }
    report["issues"] = list(issues)
    report["overall_score"] = security
    return report


def test_compare_runs_both_commits_and_goes_deep_only_where_worse(tmp_path):
    new_issue = dict(REPORT["issues"][0], title="New", rule_id="B999")

    def run(repo, ctx, description, ref):
        if ref == "main":
            return _scored(80)
        if ctx.config.enable_deep_investigation:
            return _scored(55, [new_issue], depth="deep")
        return _scored(60, [new_issue])

    workflow = MagicMock()
    workflow.run.side_effect = run
    service = AnalysisService(
        Config(),
        llm_client=MagicMock(),
        workflow=workflow,
        store=JsonFileStore(tmp_path / "h.json"),
    )
    diff = service.compare("https://github.com/octo/demo", "main", "b" * 40, deep=True)

    first, second, (_, deep_ctx, _, deep_ref) = (c.args for c in workflow.run.call_args_list)
    # The base and head passes run side by side, so either may be recorded first.
    (_, base_ctx, _, base_ref), (_, head_ctx, _, head_ref) = sorted(
        (first, second), key=lambda args: args[3] != "main"
    )
    assert (base_ref, head_ref, deep_ref) == ("main", "b" * 40, "b" * 40)
    assert not base_ctx.config.enable_deep_investigation
    assert not head_ctx.config.enable_deep_investigation
    # Both sides are deterministic, so no score moves because a model graded them differently.
    assert not base_ctx.llm.available and not head_ctx.llm.available
    assert deep_ctx.config.enable_deep_investigation and deep_ctx.deep_allowed == {"security"}
    assert deep_ctx.llm.available and not deep_ctx.config.enable_llm_judgment
    # The deep pass takes the head pass's clone and recon instead of scanning again.
    assert head_ctx.keep_recon is not None and deep_ctx.reuse_recon is head_ctx.keep_recon
    assert base_ctx.keep_recon is None and base_ctx.reuse_recon is None
    assert diff["category_deltas"]["security"]["delta"] == -25.0
    assert [i["title"] for i in diff["new_issues"]] == ["New"]
    assert diff["deep_categories"] == ["security"]
    assert diff["head_report"]["overall_score"] == 55
    assert not (tmp_path / "h.json").exists()  # a diff never writes score history


def test_compare_skips_the_deep_run_when_nothing_got_worse(tmp_path):
    workflow = MagicMock()
    workflow.run.side_effect = lambda *_a: _scored(80)
    service = AnalysisService(
        Config(),
        llm_client=MagicMock(),
        workflow=workflow,
        store=JsonFileStore(tmp_path / "h.json"),
    )
    diff = service.compare("https://github.com/octo/demo", "main", deep=True)
    assert workflow.run.call_count == 2 and diff["deep_categories"] == []
    with pytest.raises(ValueError, match="not a valid"):
        service.compare("https://github.com/octo/demo", "--upload-pack=x")


def test_compare_goes_deep_on_the_commit_the_first_pass_saw(tmp_path):
    """Without a head ref, the branch can move between the passes: the deep pass
    must analyze the commit the head report describes, not the branch's new tip."""
    sha = "c" * 40

    def run(repo, ctx, description, ref):
        if ref == "main":
            return _scored(80)
        report = _scored(60, depth="deep" if ctx.config.enable_deep_investigation else "shallow")
        report["repository"] = {**REPORT["repository"], "commit_sha": sha}
        return report

    workflow = MagicMock()
    workflow.run.side_effect = run
    service = AnalysisService(
        Config(),
        llm_client=MagicMock(),
        workflow=workflow,
        store=JsonFileStore(tmp_path / "h.json"),
    )
    service.compare("https://github.com/octo/demo", "main", deep=True)
    refs = [c.args[3] for c in workflow.run.call_args_list]
    assert sorted(refs[:2], key=str) == sorted(["main", None], key=str) and refs[2] == sha


@pytest.mark.parametrize("failed_side", ["base", "head"])
def test_compare_refuses_to_diff_a_commit_that_was_not_cloned(tmp_path, failed_side):
    """Otherwise every finding of the other side reads as fixed or new, and gates lie."""
    failed = dict(
        _scored(30),
        collector_status={"repo_clone": {"status": "error", "detail": "clone timed out"}},
    )
    workflow = MagicMock()
    workflow.run.side_effect = lambda _r, _c, _d, ref: (
        failed if (ref == "main") == (failed_side == "base") else _scored(80)
    )
    service = AnalysisService(Config(), workflow=workflow, store=JsonFileStore(tmp_path / "h.json"))
    with pytest.raises(CloneFailedError, match=f"{failed_side} commit .*clone timed out"):
        service.compare("https://github.com/octo/demo", "main", "b" * 40)


def _head_waits_for_cancel(stopped: list[bool]):
    """A workflow whose base pass fails at once and whose head pass runs until
    its run's cancel event is set (as a real clone and scan would)."""
    from drrepo.errors import RunCancelled

    def run(_repo, ctx, _description, ref):
        if ref == "mian":
            raise CloneFailedError("no such branch")
        stopped.append(ctx.cancel.wait(10))
        raise RunCancelled

    workflow = MagicMock()
    workflow.run.side_effect = run
    return workflow


def test_compare_stops_the_head_pass_when_the_base_pass_fails(tmp_path):
    """A mistyped base must fail in seconds, not after a whole head audit."""
    stopped: list[bool] = []
    service = AnalysisService(
        Config(), workflow=_head_waits_for_cancel(stopped), store=JsonFileStore(tmp_path / "h.json")
    )
    with pytest.raises(CloneFailedError, match="base commit could not be analyzed"):
        service.compare("https://github.com/octo/demo", "mian", "main")
    assert stopped == [True]


def test_compare_passes_the_callers_cancel_to_both_passes(tmp_path):
    import threading

    from drrepo.errors import RunCancelled

    cancel = threading.Event()
    stopped: list[bool] = []

    def run(_repo, ctx, _description, _ref):
        cancel.set()  # the user cancels while both passes are running
        stopped.append(ctx.cancel.wait(10))
        raise RunCancelled

    workflow = MagicMock()
    workflow.run.side_effect = run
    service = AnalysisService(Config(), workflow=workflow, store=JsonFileStore(tmp_path / "h.json"))
    with pytest.raises(RunCancelled):
        service.compare("https://github.com/octo/demo", "main", "b" * 40, cancel=cancel)
    assert stopped == [True, True]


def test_save_diff_leaves_out_the_head_report(tmp_path):
    import json

    from drrepo.report.diff import diff_reports
    from drrepo.service import save_diff

    diff = diff_reports(_scored(80), _scored(70))
    diff["head_report"] = _scored(70)
    json_path, md_path = save_diff(diff, tmp_path)
    assert json_path.name.startswith("octo__demo_diff_") and md_path.suffix == ".md"
    assert "head_report" not in json.loads(json_path.read_text(encoding="utf-8"))
    assert md_path.read_text(encoding="utf-8").startswith("### DrRepo diff: octo/demo: -10.0")


def test_a_run_that_assessed_nothing_is_an_error_not_a_zero_score(tmp_path):
    """A private or misspelled repository must not read as grade F, or enter history."""
    nothing = dict(
        REPORT,
        overall_score=0.0,
        category_scores={"security": {"score": 0.0, "assessed": False}},
        collector_status={
            "repo_clone": {"status": "error", "detail": "repository does not exist"},
            "github_metadata": {"status": "error", "detail": "Repository not found"},
            "doc_checks": {"status": "skipped", "detail": "no clone"},
        },
    )
    workflow = MagicMock()
    workflow.run.return_value = nothing
    store = JsonFileStore(tmp_path / "h.json")
    service = AnalysisService(Config(), workflow=workflow, store=store)
    with pytest.raises(
        CloneFailedError,
        match="octo/demo could not be analyzed: repository does not exist; Repository not found",
    ):
        service.analyze("https://github.com/octo/demo", record_history=True)
    assert not (tmp_path / "h.json").exists() and service.latest_report("octo/demo") is None
    with pytest.raises(CloneFailedError, match=r"^base commit could not be analyzed: octo/demo"):
        service.compare("https://github.com/octo/demo", "main")


def test_report_slug_keeps_writes_in_the_output_directory():
    from drrepo.service import report_slug

    assert report_slug({"full_name": "octo/demo"}) == "octo__demo"
    assert "/" not in report_slug({"full_name": "../../etc/passwd"})
    assert "\\" not in report_slug({"full_name": "..\\..\\x"})
    assert report_slug({"name": ".."}) == "repository"


def test_dependency_lookups_are_saved_for_the_next_process(tmp_path, monkeypatch):
    import drrepo.service

    path = tmp_path / "dependency_cache.json"
    monkeypatch.setattr(drrepo.service, "dependency_cache_path", lambda _config: path)

    def run(repo, ctx, description, ref):
        ctx.cache.set_vuln("GHSA-1", {"id": "GHSA-1"})  # a lookup made during the run
        return dict(REPORT)

    workflow = MagicMock()
    workflow.run.side_effect = run
    store = JsonFileStore(tmp_path / "h.json")
    AnalysisService(Config(), workflow=workflow, store=store).analyze("octo/demo", deep=False)
    assert path.exists()

    later = AnalysisService(Config(), workflow=MagicMock(), store=store)
    assert later.cache is not None and later.cache.get_vuln("GHSA-1") == {"id": "GHSA-1"}
    off = AnalysisService(Config(persist_dependency_cache=False), workflow=MagicMock(), store=store)
    assert off.cache is not None and off.cache.get_vuln("GHSA-1") is None


def test_service_import_leaves_langchain_and_pygithub_unloaded():
    """They take seconds to import: the CLI and terminal UI start without them, and
    a run loads them only when it builds an LLM tool or calls the GitHub API."""
    import subprocess
    import sys

    code = (
        "import sys, drrepo.service, drrepo.interfaces.cli;"
        "heavy = [m for m in ('langchain', 'langchain_core', 'langgraph', 'github') if m in sys.modules];"
        "print(','.join(heavy))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""


def test_compare_releases_a_kept_clone_when_the_deep_pass_is_not_needed(tmp_path):
    kept = []

    def run(repo, ctx, description, ref):
        if ctx.keep_recon is not None:
            clone = MagicMock()
            ctx.keep_recon.keep(clone, MagicMock(), [], {})
            kept.append(clone)
        return _scored(80)

    workflow = MagicMock()
    workflow.run.side_effect = run
    service = AnalysisService(
        Config(),
        llm_client=MagicMock(),
        workflow=workflow,
        store=JsonFileStore(tmp_path / "h.json"),
    )
    service.compare("https://github.com/octo/demo", "main", deep=True)
    assert len(kept) == 1
    kept[0].cleanup.assert_called_once()  # nothing got worse: no deep pass took it
