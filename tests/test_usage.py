from unittest.mock import MagicMock

from drrepo.config import Config
from drrepo.report.store import JsonFileStore
from drrepo.service import AnalysisService
from drrepo.usage import WINDOW_SECONDS, DailyLedger, ledger_path
from tests.interfaces.test_cli import REPORT

NOW = 1_800_000_000.0


def test_usage_counts_the_last_24_hours_per_provider(tmp_path):
    ledger = DailyLedger(tmp_path / "llm_usage.json")
    ledger.record("groq", 500, now=NOW - WINDOW_SECONDS - 1)  # aged out
    ledger.record("groq", 300, now=NOW - 60)
    ledger.record("openai", 1000, now=NOW - 60)
    ledger.record("groq", 0, now=NOW)  # nothing to record
    assert ledger.used("groq", now=NOW) == 300
    assert ledger.used("openai", now=NOW) == 1000
    ledger.record("groq", 1, now=NOW)
    assert len(ledger._read()) == 3  # the aged-out entry was dropped on write


def test_an_unreadable_ledger_counts_nothing_and_is_replaced(tmp_path):
    path = tmp_path / "llm_usage.json"
    path.write_text("{not json", encoding="utf-8")
    ledger = DailyLedger(path)
    assert ledger.used("groq") == 0
    ledger.record("groq", 42)
    assert ledger.used("groq") == 42


def test_the_ledger_sits_next_to_the_store(tmp_path, monkeypatch):
    from drrepo import paths

    # Pinned, not taken from wherever pytest runs: a checkout with a .env is a
    # project folder, CI's clean one is not.
    monkeypatch.chdir(tmp_path)
    assert ledger_path(Config()) == paths.user_data_dir() / "llm_usage.json"
    (tmp_path / ".env").write_text("", encoding="utf-8")
    assert ledger_path(Config()).as_posix() == "reports/llm_usage.json"
    store = tmp_path / "db" / "drrepo.db"
    assert ledger_path(Config(store_path=str(store))) == store.parent / "llm_usage.json"


def _service(tmp_path, limit):
    seen = {}

    def run(repo, ctx, description, ref):
        seen["ctx"] = ctx
        if ctx.llm.budget is not None:
            ctx.llm.budget.record(100, "planner")
        return {**REPORT, "llm_usage": dict(ctx.llm.budget.usage()) if ctx.llm.budget else None}

    workflow = MagicMock()
    workflow.run.side_effect = run
    config = Config(
        groq_api_key="k",
        llm_daily_token_limit=limit,
        store_path=str(tmp_path / "h.json"),
    )
    service = AnalysisService(
        config, llm_client=MagicMock(), workflow=workflow, store=JsonFileStore(tmp_path / "h.json")
    )
    service.role_clients = {"narrative": MagicMock()}
    return service, seen


def test_a_daily_limit_shrinks_the_run_budget_and_records_the_run(tmp_path):
    service, seen = _service(tmp_path, limit=5000)
    service.ledger.record("groq", 3000)
    report = service.analyze("https://github.com/octo/demo", record_history=False)
    assert seen["ctx"].llm.budget.max_tokens == 2000  # min(60,000 per run, 2,000 left)
    assert seen["ctx"].llm.available
    assert report["llm_usage"]["daily"] == {
        "limit": 5000,
        "used_before_run": 3000,
        "note": "Daily token limit: 2,000 of 5,000 tokens left in the last 24 hours.",
    }
    assert service.ledger.used("groq") == 3100


def test_a_spent_daily_limit_makes_the_run_deterministic(tmp_path):
    service, seen = _service(tmp_path, limit=5000)
    service.ledger.record("groq", 4900)  # less than one summary (1,500) left
    report = service.analyze("https://github.com/octo/demo", record_history=False)
    assert not seen["ctx"].llm.available
    # Per-role clients are withheld too, so no summary or investigation calls a model.
    assert not seen["ctx"].llm.for_role("narrative").available
    assert report["llm_usage"]["daily"]["note"].startswith("Daily token limit reached")


def test_no_daily_limit_writes_no_ledger(tmp_path):
    service, seen = _service(tmp_path, limit=0)
    report = service.analyze("https://github.com/octo/demo", record_history=False)
    assert seen["ctx"].llm.budget.max_tokens == 60_000
    assert "daily" not in report["llm_usage"]
    assert not (tmp_path / "llm_usage.json").exists()


def test_parallel_runs_share_the_daily_limit_instead_of_each_seeing_all_of_it(tmp_path):
    service, _ = _service(tmp_path, limit=5000)
    config = service.config
    first, second = service.new_context(), service.new_context()
    _, held = service._reserve_daily_tokens(config, first)
    assert held == first.llm.budget.max_tokens == 5000
    # While the first run is in progress, nothing is left for a second one.
    daily, nothing = service._reserve_daily_tokens(config, second)
    assert nothing == 0 and not second.llm.available
    assert daily["note"].startswith("Daily token limit reached")
    first.llm.budget.record(1200, "planner")
    service._record_daily_usage(config, first, held)
    # The hold is released and what the run really used is in the ledger.
    assert service.daily_tokens_left() == 3800


def test_a_run_cancelled_at_the_daily_note_releases_its_hold(tmp_path):
    import threading

    import pytest

    from drrepo.errors import RunCancelled

    service, _ = _service(tmp_path, limit=5000)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(RunCancelled):
        service.analyze("https://github.com/octo/demo", record_history=False, cancel=cancel)
    assert service._daily_reserved == 0 and service.daily_tokens_left() == 5000


def test_token_meter_and_cost_estimate():
    from drrepo.usage import estimated_cost, token_meter

    assert estimated_cost(1000, 0.0) is None
    assert estimated_cost(250_000, 2.0) == 0.5
    assert token_meter(1234, 60000) == "1,234 / 60,000 tokens"
    assert token_meter(250_000, 0, 2.0) == "250,000 tokens · ~$0.5000"


def test_on_tokens_hears_every_recorded_call_and_a_failing_listener_is_ignored(tmp_path):
    service, _ = _service(tmp_path, limit=0)
    heard = []
    service.analyze(
        "https://github.com/octo/demo", record_history=False, on_tokens=lambda *a: heard.append(a)
    )
    assert heard == [(100, 60000)]

    def broken(_used, _limit):
        raise RuntimeError("display gone")

    service.analyze("https://github.com/octo/demo", record_history=False, on_tokens=broken)


def test_the_summary_shows_tokens_cost_and_fallback_share(capsys):
    from drrepo.interfaces.cli import print_summary

    usage = {
        "used_tokens": 1500,
        "max_tokens": 60000,
        "remaining_tokens": 58500,
        "estimated_cost_usd": 0.0015,
        "by_label": {"planner": 1000, "fallback:narrative": 500},
    }
    print_summary({**REPORT, "llm_usage": usage})
    assert "LLM:      1,500 of 60,000 tokens (~$0.0015), 500 by the fallback provider" in (
        capsys.readouterr().out
    )
