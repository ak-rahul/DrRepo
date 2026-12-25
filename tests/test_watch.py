"""`drrepo watch`: a saved list of repositories, re-audited with score drops flagged."""

import json

import pytest

from drrepo import watch
from drrepo.batch import BatchResult
from drrepo.config import Config
from drrepo.interfaces import cli


def _report(score, delta=None, categories=None):
    report = {"overall_score": score, "repository": {"name": "r"}}
    if delta is not None:
        report["score_history"] = {
            "overall_score_delta": delta,
            "category_score_deltas": categories or {},
        }
    return report


def test_add_remove_and_list_keep_one_entry_per_repository(tmp_path):
    path = tmp_path / "watchlist.json"
    assert watch.add(path, ["https://github.com/Octo/Demo", "gitlab.com/g/r"]) == [
        "Octo/Demo",
        "gitlab.com/g/r",
    ]
    assert watch.add(path, ["octo/demo"]) == []  # same repository, other case
    assert watch.load(path) == ["Octo/Demo", "gitlab.com/g/r"]
    with pytest.raises(ValueError):
        watch.add(path, ["bitbucket.org/ws/r", "not a repo"])
    assert watch.load(path) == ["Octo/Demo", "gitlab.com/g/r"]  # nothing added
    assert watch.remove(path, ["OCTO/demo", "nope/nope"]) == ["Octo/Demo"]
    assert watch.load(path) == ["gitlab.com/g/r"]


def test_a_watched_folder_that_is_gone_can_still_be_removed(tmp_path):
    # `remove` can't parse a deleted folder; it must still match the stored path,
    # which keeps its case (local paths aren't lower-cased).
    folder = tmp_path / "Proj"
    (folder / ".git").mkdir(parents=True)
    path = tmp_path / "watchlist.json"
    [name] = watch.add(path, [str(folder)])
    (folder / ".git").rmdir()
    folder.rmdir()
    assert watch.remove(path, [str(folder)]) == [name]
    assert watch.load(path) == []


def test_an_unreadable_list_is_empty(tmp_path):
    path = tmp_path / "watchlist.json"
    path.write_text("{not json", encoding="utf-8")
    assert watch.load(path) == []
    path.write_text(json.dumps({"a": 1}), encoding="utf-8")
    assert watch.load(path) == []


def test_check_flags_an_overall_or_category_drop():
    names = ["a/a", "b/b", "c/c", "d/d"]
    results = [
        BatchResult("a", report=_report(80, -1.0, {"security": -6.0, "testing": 2.0})),
        BatchResult("b", report=_report(70, -5.0)),
        BatchResult("c", report=_report(90)),  # first run: nothing to compare
        BatchResult("d", error="CloneFailedError: gone"),
    ]
    rows = watch.check(names, results, max_drop=5.0)
    assert [r.dropped for r in rows] == [True, True, False, False]
    assert (rows[0].worst_category, rows[0].worst_delta) == ("security", -6.0)
    assert rows[2].delta is None and rows[3].error == "CloneFailedError: gone"


@pytest.fixture
def watched(tmp_path, monkeypatch):
    config = Config(store_path=str(tmp_path / "history.json"))
    monkeypatch.setattr(cli, "_load_config", lambda _env: config)
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr("drrepo.service.AnalysisService", lambda _config: object())
    calls = {}

    def fake_batch(service, urls, **kwargs):
        calls.update(kwargs, urls=urls)
        return [BatchResult(u, report=calls["reports"][u]) for u in urls]

    monkeypatch.setattr("drrepo.batch.run_batch", fake_batch)
    return calls


def test_watch_run_is_deterministic_by_default_and_exits_3_on_a_drop(watched, capsys):
    assert cli.main(["watch", "add", "octo/demo", "octo/other"]) == 0
    watched["reports"] = {"octo/demo": _report(60, -8.0), "octo/other": _report(90, 1.0)}
    assert cli.main(["watch", "run"]) == cli.EXIT_FAIL_UNDER
    out = capsys.readouterr().out
    assert "DROP" in out and "octo/demo" in out and "-8.0" in out
    assert watched["llm"] is False and watched["deep"] is False
    assert watched["urls"] == ["octo/demo", "octo/other"]

    watched["reports"] = {"octo/demo": _report(60, -2.0), "octo/other": _report(90, 1.0)}
    assert cli.main(["watch", "run", "--deep", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["dropped"] for r in rows] == [False, False]
    assert watched["llm"] is True and watched["deep"] is True


def test_watch_list_and_remove(watched, capsys):
    assert cli.main(["watch", "list"]) == 0
    assert "nothing watched" in capsys.readouterr().out
    assert cli.main(["watch", "add", "not a repo"]) == cli.EXIT_USAGE
    assert cli.main(["watch", "add", "octo/demo"]) == 0
    assert cli.main(["watch", "remove", "octo/demo"]) == 0
    assert "removed octo/demo" in capsys.readouterr().out
    assert cli.main(["watch", "run"]) == 0  # nothing watched: nothing to do
