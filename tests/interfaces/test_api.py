"""The REST API: background jobs over a store, authentication, limits, history, badges."""

import copy
import threading
import time

import pytest
from fastapi.testclient import TestClient

from drrepo.config import Config
from drrepo.interfaces.api import create_app
from drrepo.jobs import DONE, FAILED, JobQueue, new_job
from drrepo.report.store import JsonFileStore, SQLiteStore, attach_history
from tests.report.conftest import report_dict  # noqa: F401 - fixture

LOCAL = ("127.0.0.1", 50000)
REMOTE = ("203.0.113.7", 50000)
URL = "https://github.com/octo/demo"


class FakeService:
    """Records each run in the store like AnalysisService does; can block or fail."""

    def __init__(self, store, report, *, fail=None, gate=None):
        self.store, self.report, self.fail, self.gate = store, report, fail, gate
        self.calls = []

    def analyze(self, repo_url, description="", *, deep=None, ref=None, progress=None):
        self.calls.append({"repo_url": repo_url, "ref": ref, "deep": deep})
        if progress:
            progress("Cloning octo/demo")
        if self.gate is not None:
            self.gate.wait(5)
        if self.fail:
            raise self.fail
        report = copy.deepcopy(self.report)
        report["repository"] = {**report["repository"], "url": repo_url, "name": "octo/demo"}
        return attach_history(report, self.store)


def _client(tmp_path, report, *, client=LOCAL, store=None, service=None, **config):
    store = store or SQLiteStore(tmp_path / "drrepo.db")
    service = service or FakeService(store, report)
    cfg = Config(**{"api_workers": 1, **config})
    queue = JobQueue(service, store, workers=cfg.api_workers, max_queued=cfg.api_max_queued)
    app = create_app(cfg, service=service, queue=queue)  # type: ignore[arg-type]
    return TestClient(app, client=client, base_url="http://127.0.0.1:8000"), service, store


def _wait(api, job_id, headers=None, status=(DONE, FAILED)):
    for _ in range(200):
        job = api.get(f"/analyses/{job_id}", headers=headers or {}).json()
        if job["status"] in status:
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} stuck at {job['status']}")


def test_an_analysis_runs_as_a_job_and_lands_in_history(tmp_path, report_dict):  # noqa: F811
    api, service, _store = _client(tmp_path, report_dict)
    with api:
        accepted = api.post("/analyses", json={"repo_url": URL, "ref": "v1.0", "deep": False})
        assert accepted.status_code == 202
        job_id = accepted.json()["id"]
        assert accepted.headers["location"] == f"/analyses/{job_id}"
        job = _wait(api, job_id)
        assert job["status"] == DONE and job["summary"]["grade"]
        assert job["progress"] == "Analysis complete" and "report" not in job
        assert service.calls == [{"repo_url": URL, "ref": "v1.0", "deep": False}]

        assert (
            api.get(f"/analyses/{job_id}/report").json()["overall_score"]
            == job["summary"]["overall_score"]
        )
        markdown = api.get(f"/analyses/{job_id}/report", params={"format": "md"})
        assert markdown.headers["content-type"].startswith("text/markdown")
        assert api.get(f"/analyses/{job_id}/report", params={"format": "pdf"}).status_code == 422
        assert [j["id"] for j in api.get("/analyses").json()] == [job_id]

        [run] = api.get("/repos/octo/demo/history").json()
        assert run["repo_key"] == URL
        assert api.get("/repos/octo/demo/report").json()["overall_score"] == run["overall_score"]
        html = api.get(f"/analyses/{job_id}/report", params={"format": "html"})
        assert html.headers["content-security-policy"].startswith("default-src 'none'")
        assert api.get("/health/live").text == "alive"


def test_only_local_callers_are_served(tmp_path, report_dict):  # noqa: F811
    remote, _, _ = _client(tmp_path, report_dict, client=REMOTE)
    with remote:
        assert remote.post("/analyses", json={"repo_url": URL}).status_code == 403
        assert remote.get("/analyses").status_code == 403
        assert remote.get("/health/live").status_code == 403
    local, _, _ = _client(tmp_path, report_dict)
    with local:
        # A reverse proxy on this host forwards remote callers: never treated as local.
        proxied = local.post(
            "/analyses", json={"repo_url": URL}, headers={"X-Forwarded-For": "198.51.100.1"}
        )
        assert proxied.status_code == 403
        # DNS rebinding: a page on another domain resolved to 127.0.0.1.
        rebound = local.get("/analyses", headers={"Host": "evil.example:8000"})
        assert rebound.status_code == 403
        for host in ("localhost:8000", "[::1]:8000", "127.0.0.1"):
            assert local.get("/analyses", headers={"Host": host}).status_code == 200


def test_bad_input_and_a_full_queue(tmp_path, report_dict):  # noqa: F811
    gate = threading.Event()
    store = SQLiteStore(tmp_path / "drrepo.db")
    service = FakeService(store, report_dict, gate=gate)
    api, _, _ = _client(
        tmp_path,
        report_dict,
        store=store,
        service=service,
        api_max_queued=1,
    )
    with api:
        assert api.post("/analyses", json={"repo_url": "https://gitlab.com/a/b"}).status_code == 422
        bad_ref = api.post("/analyses", json={"repo_url": URL, "ref": "--upload-pack=x"})
        assert bad_ref.status_code == 422
        first = api.post("/analyses", json={"repo_url": URL}).json()["id"]  # running (blocked)
        _wait(api, first, status=("running",))
        assert api.post("/analyses", json={"repo_url": URL}).status_code == 202  # queued
        full = api.post("/analyses", json={"repo_url": URL})
        assert full.status_code == 503 and full.headers["retry-after"] == "60"
        gate.set()


def test_a_failed_analysis_is_a_failed_job(tmp_path, report_dict):  # noqa: F811
    store = SQLiteStore(tmp_path / "drrepo.db")
    service = FakeService(store, report_dict, fail=ValueError("clone failed"))
    api, _, _ = _client(tmp_path, report_dict, store=store, service=service)
    with api:
        job_id = api.post("/analyses", json={"repo_url": URL}).json()["id"]
        job = _wait(api, job_id)
        assert job["status"] == FAILED and job["error"] == "ValueError: clone failed"
        report = api.get(f"/analyses/{job_id}/report")
        assert report.status_code == 409 and "clone failed" in report.json()["detail"]
        assert api.get("/analyses/does-not-exist").status_code == 404


def test_unfinished_jobs_resume_after_a_restart(tmp_path, report_dict):  # noqa: F811
    store = SQLiteStore(tmp_path / "drrepo.db")
    stale = new_job({"repo_url": URL, "ref": None, "deep": None, "description": ""}, "local")
    store.save_job({**stale, "status": "running"})  # the process died mid-run
    queue = JobQueue(FakeService(store, report_dict), store, workers=1)
    assert queue.start() == 1
    for _ in range(200):
        if store.job(stale["id"])["status"] == DONE:
            break
        time.sleep(0.02)
    queue.shutdown()
    assert store.job(stale["id"])["status"] == DONE


def test_json_store_keeps_jobs_in_memory_and_the_latest_report(tmp_path, report_dict):  # noqa: F811
    store = JsonFileStore(tmp_path / "history.json")
    api, _, _ = _client(tmp_path, report_dict, store=store)
    with api:
        job_id = api.post("/analyses", json={"repo_url": URL}).json()["id"]
        assert _wait(api, job_id)["status"] == DONE
        assert api.get("/repos/octo/demo/report").status_code == 200
        assert api.get("/repos/octo/other/report").status_code == 404
        assert len(api.get("/repos/octo/demo/history").json()) == 1


def test_queue_requires_start(tmp_path, report_dict):  # noqa: F811
    store = JsonFileStore(tmp_path / "h.json")
    with pytest.raises(RuntimeError, match="start"):
        JobQueue(FakeService(store, report_dict), store).submit({"repo_url": URL}, "local")


def test_a_report_no_longer_kept_is_gone_not_pending(tmp_path, report_dict):  # noqa: F811
    store = JsonFileStore(tmp_path / "history.json")
    job = {**new_job({"repo_url": URL}, "local"), "status": DONE, "finished_at": "t"}
    store.save_job(job)
    api, _, _ = _client(tmp_path, report_dict, store=store)
    with api:
        response = api.get(f"/analyses/{job['id']}/report")
        assert response.status_code == 410 and "no longer kept" in response.json()["detail"]


def test_health_reports_on_the_apps_config_not_a_fresh_one(tmp_path, report_dict, monkeypatch):  # noqa: F811
    from drrepo.interfaces import health

    monkeypatch.setattr(health, "get_config", lambda: Config(groq_api_key=""))
    api, _, _ = _client(tmp_path, report_dict, groq_api_key="from-env-file")
    with api:
        assert api.get("/health/ready").json() == {"ready": True}
