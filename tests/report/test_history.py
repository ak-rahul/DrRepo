import pytest

from drrepo.report import history as history
from drrepo.report.store import JsonFileStore, attach_history


def test_repo_key_folds_hosted_case_but_keeps_local_path_case():
    assert history.normalize_repo_key("https://github.com/Octo/Demo.git/") == (
        "https://github.com/octo/demo"
    )
    assert history.normalize_repo_key("file:///src/App") == "file:///src/App"
    assert history.normalize_repo_key("file:///src/App") != history.normalize_repo_key(
        "file:///src/app"
    )


class TestHistory:
    def test_attach_and_record(self, tmp_path, report_dict):
        path = tmp_path / "history.json"
        first = attach_history(dict(report_dict), JsonFileStore(path))
        assert "score_history" not in first
        second = dict(report_dict, overall_score=report_dict["overall_score"] + 5)
        second = attach_history(second, JsonFileStore(path))
        assert second["score_history"]["overall_score_delta"] == 5
        assert "code_quality" not in second["score_history"]["category_score_deltas"]  # unassessed
        assert not list(tmp_path.glob("*.tmp"))  # temp files are renamed or removed

    def test_concurrent_writers_lose_no_updates(self, tmp_path, report_dict):
        """Threads in one process and separate processes (the lock file) both serialize."""
        import threading

        path = tmp_path / "h.json"
        threads = [
            threading.Thread(target=history.record_run, args=(dict(report_dict), path))
            for _ in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(history.load_history(path)) == 8

    def test_unwritable_history_does_not_fail_the_run(self, tmp_path, report_dict, monkeypatch):
        def fail(*_args, **_kwargs):
            raise PermissionError("history.json is locked by another program")

        monkeypatch.setattr("drrepo.report.store.record_run", fail)
        report = attach_history(dict(report_dict), JsonFileStore(tmp_path / "h.json"))
        assert report["overall_score"] == report_dict["overall_score"]

    def test_failed_write_leaves_no_temp_file(self, tmp_path, report_dict, monkeypatch):
        path = tmp_path / "h.json"

        def broken_dump(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(history.json, "dump", broken_dump)
        with pytest.raises(OSError, match="disk full"):
            history.record_run(report_dict, path)
        assert not list(tmp_path.glob("*.tmp")) and not path.exists()

    def test_cap_per_repo(self, tmp_path, report_dict, monkeypatch):
        monkeypatch.setattr(history, "_MAX_RUNS_PER_REPO", 3)
        path = tmp_path / "h.json"
        for _ in range(5):
            history.record_run(report_dict, path)
        assert len(history.load_history(path)) == 3

    def test_corrupt_file_is_empty(self, tmp_path):
        path = tmp_path / "h.json"
        path.write_text("{not json", encoding="utf-8")
        assert history.load_history(path) == []

    def test_corrupt_file_is_kept_aside_not_overwritten(self, tmp_path, report_dict):
        path = tmp_path / "h.json"
        path.write_text("{not json", encoding="utf-8")
        history.record_run(report_dict, path)
        [backup] = tmp_path.glob("h.json.corrupt-*")
        assert backup.read_text(encoding="utf-8") == "{not json"
        assert len(history.load_history(path)) == 1


def test_history_records_and_compares_commits(tmp_path, report_dict):
    path = tmp_path / "h.json"
    first = dict(report_dict, repository={**report_dict["repository"], "commit_sha": "1" * 40})
    attach_history(first, JsonFileStore(path))
    second = dict(report_dict, repository={**report_dict["repository"], "commit_sha": "2" * 40})
    second = attach_history(second, JsonFileStore(path))
    assert second["score_history"]["previous_commit_sha"] == "1" * 40
    assert [r["commit_sha"] for r in history.load_history(path)] == ["1" * 40, "2" * 40]


def _deep_report(url, tokens, depth="deep"):
    return {
        "repository": {"url": url},
        "category_scores": {
            "security": {"investigation_depth": depth},
            "documentation": {"investigation_depth": "shallow"},
        },
        "llm_usage": {"by_label": {"investigation:security": tokens, "planner": 999}},
    }


def test_deep_tokens_scale_lite_runs_to_a_full_investigation():
    assert history.deep_tokens(_deep_report("u", 6000)) == [6000]
    assert history.deep_tokens(_deep_report("u", 3000, depth="lite")) == [6000]
    assert history.deep_tokens(_deep_report("u", 3000, depth="shallow")) == []
    assert history.deep_tokens({"category_scores": {}}) == []


def test_estimate_prefers_this_repository_then_any():
    runs = [
        {"repo_key": "https://github.com/a/big", "deep_tokens": [30_000, 20_000]},
        {"repo_key": "https://github.com/b/small", "deep_tokens": [4_000]},
        {"repo_key": "https://github.com/b/small", "deep_tokens": []},  # shallow run
    ]
    small = {"url": "https://github.com/b/small"}
    assert history.deep_investigation_estimate(small, runs) == 4_000
    new = {"url": "https://github.com/c/new"}
    assert history.deep_investigation_estimate(new, runs) == 18_000
    assert history.deep_investigation_estimate(new, []) is None


def test_recorded_runs_carry_their_measured_cost(tmp_path, report_dict):
    path = tmp_path / "h.json"
    report = dict(report_dict)
    report["category_scores"] = {
        **report["category_scores"],
        "security": {**report["category_scores"]["security"], "investigation_depth": "deep"},
    }
    report["llm_usage"] = {"by_label": {"investigation:security": 7_000}}
    history.record_run(report, path)
    assert history.load_history(path)[-1]["deep_tokens"] == [7_000]


def _with_mode(report, mode):
    report = dict(report)
    if mode == "llm":
        report["llm_usage"] = {"used_tokens": 1200, "max_tokens": 10_000, "remaining_tokens": 8800}
    return report


def test_runs_are_compared_only_with_runs_of_the_same_mode(tmp_path, report_dict):
    # An LLM-judged audit, then a deterministic run of the same commit: the
    # documentation judgment moved the first score, so they aren't compared.
    store = JsonFileStore(tmp_path / "history.json")
    judged = _with_mode(dict(report_dict, overall_score=report_dict["overall_score"] + 10), "llm")
    attach_history(judged, store)
    assert history.run_mode(judged) == "llm"
    plain = attach_history(dict(report_dict), store)
    assert history.run_mode(plain) == "deterministic"
    assert "score_history" not in plain  # no deterministic run before it
    again = attach_history(dict(report_dict, overall_score=report_dict["overall_score"] - 3), store)
    assert again["score_history"]["overall_score_delta"] == -3  # vs. the deterministic run
    assert [r["mode"] for r in store.runs()] == ["llm", "deterministic", "deterministic"]


def test_a_record_from_before_modes_is_not_compared(tmp_path, report_dict):
    import json

    path = tmp_path / "history.json"
    record = history.run_record(report_dict)
    del record["mode"]
    path.write_text(json.dumps([record]), encoding="utf-8")
    second = attach_history(dict(report_dict), JsonFileStore(path))
    assert "score_history" not in second  # unknown mode: maybe LLM-judged
    third = attach_history(dict(report_dict), JsonFileStore(path))
    assert third["score_history"]["overall_score_delta"] == 0


def test_mode_comes_from_llm_status_without_budget_tracking(report_dict):
    judged = dict(report_dict, llm_status={"mode": "llm", "calls": {"succeeded": 3, "failed": 0}})
    judged.pop("llm_usage", None)
    assert history.run_mode(judged) == "llm"
    failed = dict(
        judged, llm_status={"mode": "deterministic", "calls": {"succeeded": 0, "failed": 2}}
    )
    assert history.run_mode(failed) == "deterministic"
    off = dict(judged, llm_status={"mode": "off", "calls": {"succeeded": 0, "failed": 0}})
    assert history.run_mode(off) == "deterministic"
