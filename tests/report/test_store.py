"""Both stores behind one protocol: runs, full reports (SQLite), jobs."""

import os
import sqlite3
import threading

import pytest

from drrepo.config import Config
from drrepo.errors import ConfigurationError
from drrepo.report.history import repo_key
from drrepo.report.store import JsonFileStore, SQLiteStore, attach_history, open_store


@pytest.fixture(params=["json", "sqlite"])
def store(request, tmp_path):
    if request.param == "json":
        return JsonFileStore(tmp_path / "history.json")
    return SQLiteStore(tmp_path / "drrepo.db")


def _report(report_dict, score, sha="a" * 40):
    return dict(
        report_dict,
        overall_score=score,
        repository={**report_dict["repository"], "commit_sha": sha},
    )


def test_runs_are_recorded_per_repository_oldest_first(store, report_dict):
    key = repo_key(report_dict["repository"])
    attach_history(_report(report_dict, 60.0, "1" * 40), store)
    second = attach_history(_report(report_dict, 70.0, "2" * 40), store)
    assert second["score_history"]["overall_score_delta"] == 10.0
    assert [r["commit_sha"] for r in store.runs(key)] == ["1" * 40, "2" * 40]
    assert store.runs("https://github.com/other/repo") == []
    assert len(store.runs()) == 2


def test_both_stores_keep_the_latest_full_report(store, report_dict):
    key = repo_key(report_dict["repository"])
    assert store.latest_report(key) is None and store.recent_reports() == []
    store.record(_report(report_dict, 61.5, "1" * 40))
    store.record(_report(report_dict, 62.5, "2" * 40))
    assert store.latest_report(key.upper())["overall_score"] == 62.5
    [recent] = store.recent_reports()
    assert recent["repository"] == "octo/demo" and recent["overall_score"] == 62.5


def test_sqlite_numbers_runs(tmp_path, report_dict):
    key = repo_key(report_dict["repository"])
    sqlite_store = SQLiteStore(tmp_path / "drrepo.db")
    sqlite_store.record(_report(report_dict, 61.5))
    assert sqlite_store.runs(key)[0]["run_id"] == 1


def test_json_store_keeps_latest_reports_of_the_newest_repositories(
    tmp_path, report_dict, monkeypatch
):
    from drrepo.report import store as store_module

    monkeypatch.setattr(store_module, "JSON_STORE_LATEST_REPORTS", 2)
    json_store = JsonFileStore(tmp_path / "history.json")
    for n, name in enumerate(["a", "b", "c"]):
        report = _report(report_dict, float(n))
        report["repository"] = {**report["repository"], "url": f"https://github.com/o/{name}"}
        json_store.record(report)
        # Distinct, ordered times: files written within one tick share an mtime.
        stamp = 1_000_000 + n
        os.utime(json_store._latest_file(report["repository"]["url"]), (stamp, stamp))
    assert [r["repository"] for r in json_store.recent_reports()] == ["o/c", "o/b"]
    assert json_store.latest_report("https://github.com/o/a") is None


def test_json_store_skips_an_unreadable_latest_report(tmp_path, report_dict):
    json_store = JsonFileStore(tmp_path / "history.json")
    json_store.record(_report(report_dict, 50.0))
    [path] = json_store.latest_dir.glob("*.json")
    path.write_bytes(b"\xff not json")
    assert json_store.recent_reports() == []
    assert json_store.latest_report(repo_key(report_dict["repository"])) is None


def test_jobs_round_trip_newest_first(store):
    for n, status in enumerate(["done", "queued", "running"]):
        store.save_job(
            {
                "id": f"job-{n}",
                "status": status,
                "request": {"repo_url": "https://github.com/a/b"},
                "client": "local",
                "created_at": f"2026-11-28T00:00:0{n}+00:00",
                "report": {"overall_score": 1.0} if status == "done" else None,
            }
        )
    assert store.job("job-0")["report"] == {"overall_score": 1.0}
    assert store.job("job-0")["request"]["repo_url"] == "https://github.com/a/b"
    assert [j["id"] for j in store.jobs()] == ["job-2", "job-1", "job-0"]
    assert [j["id"] for j in store.jobs(statuses=["queued", "running"])] == ["job-2", "job-1"]
    assert store.job("missing") is None
    store.save_job({**store.job("job-1"), "status": "done"})
    assert store.job("job-1")["status"] == "done"


def test_sqlite_caps_runs_per_repository_and_survives_concurrent_writers(tmp_path, report_dict):
    store = SQLiteStore(tmp_path / "drrepo.db", max_runs_per_repo=5)
    threads = [
        threading.Thread(target=store.record, args=(_report(report_dict, float(i)),))
        for i in range(12)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(store.runs(repo_key(report_dict["repository"]))) == 5
    # A second handle on the same file sees the same data (another process, a restart).
    assert len(SQLiteStore(tmp_path / "drrepo.db").runs()) == 5


def test_a_failing_store_never_fails_the_report(report_dict):
    class Broken:
        def runs(self, repo=None):
            raise sqlite3.OperationalError("database is locked")

        def record(self, report):
            raise sqlite3.OperationalError("database is locked")

    report = attach_history(_report(report_dict, 50.0), Broken())  # type: ignore[arg-type]
    assert report["overall_score"] == 50.0 and "score_history" not in report


def test_open_store_follows_the_config(tmp_path):
    assert isinstance(open_store(Config()), JsonFileStore)
    chosen = open_store(Config(store_backend="sqlite", store_path=str(tmp_path / "x.db")))
    assert isinstance(chosen, SQLiteStore) and chosen.path == tmp_path / "x.db"
    with pytest.raises(ConfigurationError, match="STORE_BACKEND"):
        Config(store_backend="postgres")


def test_history_keys_ignore_case_and_trailing_slash(store, report_dict):
    upper = dict(
        report_dict, repository={**report_dict["repository"], "url": "https://github.com/Octo/Demo"}
    )
    attach_history(_report(upper, 60.0), store)
    second = attach_history(_report(report_dict, 70.0), store)
    assert second["score_history"]["overall_score_delta"] == 10.0
    assert len(store.runs("https://github.com/OCTO/demo/")) == 2


def test_incomplete_previous_records_give_no_deltas(tmp_path, report_dict):
    import json

    path = tmp_path / "history.json"
    odd = {"repo_key": repo_key(report_dict["repository"]), "category_scores": "?"}
    path.write_text(json.dumps(["not a record", odd]), encoding="utf-8")
    store = JsonFileStore(path)
    report = attach_history(_report(report_dict, 70.0), store)
    assert "score_history" not in report
    assert len(store.runs()) == 2  # the odd record and the new run; the string is gone


def test_a_job_is_claimed_once(store):
    from drrepo.jobs import new_job

    job = new_job({"repo_url": "u"}, "local")
    store.save_job(job)
    first = store.claim_job(job["id"], from_status="queued", to_status="running", started_at="t")
    assert first["status"] == "running" and first["started_at"] == "t"
    assert (
        store.claim_job(job["id"], from_status="queued", to_status="running", started_at="t")
        is None
    )
    assert (
        store.claim_job("nope", from_status="queued", to_status="running", started_at="t") is None
    )


def test_json_store_bounds_jobs_in_memory(tmp_path, monkeypatch):
    from drrepo.jobs import new_job
    from drrepo.report import store as store_module

    monkeypatch.setattr(store_module, "JSON_STORE_JOB_REPORTS", 2)
    monkeypatch.setattr(store_module, "JSON_STORE_MAX_JOBS", 3)
    store = JsonFileStore(tmp_path / "h.json")
    ids = []
    for n in range(4):
        job = {**new_job({}, "local"), "status": "done", "finished_at": f"2026-01-0{n + 1}"}
        store.save_job({**job, "report": {"n": n}})
        ids.append(job["id"])
    assert store.job(ids[0]) is None  # the oldest finished job is gone
    assert store.job(ids[1])["report"] is None  # kept, but only its summary
    assert [store.job(i)["report"] for i in ids[2:]] == [{"n": 2}, {"n": 3}]
