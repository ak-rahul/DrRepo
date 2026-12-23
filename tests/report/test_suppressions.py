"""Suppressions: parsing, matching, expiry, trust model, scoring, and exports."""

import json
import tomllib
from datetime import date

import pytest

from drrepo.agents.llm import LLMRuntime
from drrepo.config import Config
from drrepo.models import Category, Issue, Location, RepoRef, Severity
from drrepo.pipeline import RunContext, Workflow
from drrepo.report.exporters import to_markdown, to_sarif
from drrepo.report.suppressions import (
    Suppression,
    SuppressionError,
    apply,
    baseline_toml,
    parse,
)

TODAY = date(2026, 6, 1)


def _issue(source="bandit", rule="B605", file="src/pager.py", severity=Severity.HIGH):
    return Issue(
        severity,
        Category.SECURITY,
        f"{source} {rule}",
        "d",
        "r",
        source,
        rule_id=rule,
        locations=[Location(file, 3)] if file else [],
    )


def _parse(text):
    return parse(text, origin="local", source_name="test.toml")


def test_parse_valid_entries():
    [s] = _parse(
        '[[suppress]]\nrule = "bandit/B605"\npath = "src/*.py"\nreason = "by design"\nexpires = 2027-01-31\n'
    )
    assert (s.rule, s.path, s.reason, s.expires, s.origin) == (
        "bandit/B605",
        "src/*.py",
        "by design",
        date(2027, 1, 31),
        "local",
    )


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('[[suppress]]\nrule = "bandit/B605"\n', "needs a non-empty 'reason'"),
        ('[[suppress]]\nreason = "x"\n', "needs a 'rule'"),
        ('[[suppress]]\nrule = "a"\nreason = "x"\nexpires = "soon"\n', "YYYY-MM-DD"),
        ('[[suppress]]\nrule = "a"\nreason = "x"\ntypo = 1\n', "unknown keys"),
        ("not = [toml", "not valid TOML"),
    ],
)
def test_parse_rejects_malformed_entries_with_a_precise_message(text, message):
    with pytest.raises(SuppressionError, match=message):
        _parse(text)


def test_matching_by_rule_wildcard_and_path():
    issue = _issue()
    assert Suppression("bandit/B605", "r").matches(issue)
    assert Suppression("bandit/*", "r").matches(issue)
    assert not Suppression("bandit/B602", "r").matches(issue)
    assert Suppression("bandit/B605", "r", path="src/*.py").matches(issue)
    assert not Suppression("bandit/B605", "r", path="tests/*").matches(issue)
    assert not Suppression("bandit/B605", "r", path="src/*").matches(_issue(file=None))
    rule_less = Issue(Severity.LOW, Category.DOCUMENTATION, "t", "d", "r", "readme_analyzer")
    assert Suppression("readme_analyzer", "r").matches(rule_less)


def test_expired_suppressions_stop_applying_and_are_reported():
    active = Suppression("bandit/B605", "r", expires=date(2026, 12, 31))
    expired = Suppression("bandit/B605", "old", expires=date(2026, 1, 1))
    result = apply([_issue()], [expired], TODAY)
    assert result.kept == [_issue()] and result.expired == [expired]
    assert "expired on 2026-01-01" in result.notes()[0]
    assert apply([_issue()], [expired, active], TODAY).suppressed[0][1] is active


def test_baseline_round_trips_into_suppressions():
    issues = [
        _issue().to_dict(),
        _issue().to_dict(),  # duplicate rule+file: one entry
        Issue(
            Severity.LOW, Category.DOCUMENTATION, 'Say "hi"', "d", "r", "readme_analyzer"
        ).to_dict(),
    ]
    text = baseline_toml(issues, reason="baseline 2026-06-01", expires=date(2026, 9, 1))
    assert len(tomllib.loads(text)["suppress"]) == 2
    parsed = _parse(text)
    assert {s.rule for s in parsed} == {"bandit/B605", "readme_analyzer"}
    assert all(s.expires == date(2026, 9, 1) for s in parsed)


# ---- pipeline: scoring, trust model ---------------------------------------


def _run(config, suppressions=()):
    ctx = RunContext(config=config, llm=LLMRuntime(client=None), suppressions=list(suppressions))
    return Workflow().run(RepoRef("octo", "demo"), ctx)


def test_suppressed_issues_leave_the_score_but_stay_in_the_report(pipeline):
    plain = _run(Config())
    suppressed = _run(Config(), [Suppression("bandit/B605", "launches $PAGER by design")])
    before, after = plain["category_scores"]["security"], suppressed["category_scores"]["security"]
    assert before["score"] < 100 and after["score"] == 100.0
    assert after["issues"] == []
    [entry] = suppressed["suppressed"]
    assert entry["issue"]["rule_id"] == "B605"
    assert entry["suppression"]["reason"] == "launches $PAGER by design"
    assert any("suppressed" in n for n in after["notes"])
    assert suppressed["issue_counts"]["high"] == 0


def test_repository_suppressions_need_explicit_trust(pipeline):
    (pipeline / ".drrepo.toml").write_text(
        '[[suppress]]\nrule = "bandit/*"\nreason = "trust me"\n', encoding="utf-8"
    )
    untrusted = _run(Config())
    assert untrusted["suppressed"] == []
    assert (
        "ignored (TRUST_REPO_SUPPRESSIONS is off)"
        in untrusted["collector_status"]["suppressions"]["detail"]
    )
    trusted = _run(Config(trust_repo_suppressions=True))
    assert trusted["suppressed"][0]["suppression"]["origin"] == "repository"


def test_malformed_repository_file_is_reported_not_fatal(pipeline):
    (pipeline / ".drrepo.toml").write_text("[[suppress]]\nrule = 'x'\n", encoding="utf-8")
    report = _run(Config(trust_repo_suppressions=True))
    status = report["collector_status"]["suppressions"]
    assert status["status"] == "error" and "reason" in status["detail"]
    assert report["category_scores"]["security"]["issues"]  # analysis carried on


# ---- exports ----------------------------------------------------------------


def test_exports_mark_suppressed_issues(report_dict):
    entry = {
        "issue": _issue().to_dict(),
        "suppression": Suppression("bandit/B605", "by design", origin="local").to_dict(),
    }
    report = dict(report_dict, suppressed=[entry])
    sarif = json.loads(to_sarif(report))["runs"][0]
    marked = [r for r in sarif["results"] if r.get("suppressions")]
    assert marked[0]["suppressions"][0] == {
        "kind": "external",
        "status": "accepted",
        "justification": "by design (local)",
    }
    assert "## Suppressed (1)" in to_markdown(report)


def test_append_suppression_round_trips_and_refuses_an_empty_reason(tmp_path):
    from datetime import date

    from drrepo.report.suppressions import append_suppression, load_file

    path = tmp_path / ".drrepo.toml"
    issue = {"source": "bandit", "category": "security", "rule_id": "B602", "file": "a.py"}
    append_suppression(path, issue, reason='Uses "shell" on purpose', expires=date(2027, 1, 1))
    append_suppression(path, {**issue, "file": None}, reason="all of them", expires=None)
    first, second = load_file(path)
    assert (first.rule, first.path, first.expires) == ("bandit/B602", "a.py", date(2027, 1, 1))
    assert first.reason == 'Uses "shell" on purpose' and second.path is None
    with pytest.raises(SuppressionError, match="reason"):
        append_suppression(path, issue, reason="  ", expires=None)


def _grouped(files, occurrences=None):
    locations = [Location(f, n) for n, f in enumerate(files, start=1)]
    count = occurrences or len(locations)
    return Issue(
        Severity.HIGH,
        Category.SECURITY,
        "bandit B605",
        f"shell ({count} occurrences across {len(set(files))} file(s))",
        "r",
        "bandit",
        rule_id="B605",
        locations=locations,
        occurrences=count,
    )


def test_path_suppression_covers_only_matching_locations_of_a_grouped_issue():
    issue = _grouped(["src/a.py", "src/b.py", "tests/t.py"])
    result = apply([issue], [Suppression("bandit/B605", "r", path="tests/*")], TODAY)
    [kept] = result.kept
    [(covered, _)] = result.suppressed
    assert [loc.file for loc in kept.locations] == ["src/a.py", "src/b.py"]
    assert kept.occurrences == 2
    assert kept.description == "shell (2 occurrences across 2 file(s))"
    assert [loc.file for loc in covered.locations] == ["tests/t.py"]
    assert covered.occurrences == 1 and covered.description == "shell"


def test_path_suppression_matching_every_location_suppresses_the_whole_issue():
    issue = _grouped(["tests/a.py", "tests/b.py"])
    result = apply([issue], [Suppression("bandit/B605", "r", path="tests/*")], TODAY)
    assert result.kept == [] and result.suppressed[0][0] is issue


def test_occurrences_beyond_the_location_sample_are_kept():
    issue = _grouped(["tests/a.py"], occurrences=5)
    result = apply([issue], [Suppression("bandit/B605", "r", path="tests/*")], TODAY)
    [kept] = result.kept
    assert kept.occurrences == 4 and kept.locations == []


def test_a_rest_can_be_covered_by_a_second_suppression():
    issue = _grouped(["src/a.py", "tests/t.py"])
    first = Suppression("bandit/B605", "tests", path="tests/*")
    second = Suppression("bandit/B605", "src", path="src/*")
    result = apply([issue], [first, second], TODAY)
    assert result.kept == []
    assert [s.reason for _, s in result.suppressed] == ["tests", "src"]


def test_baseline_writes_one_literal_entry_per_file():
    issue = _grouped(["src/a[1].py", "src/b.py"]).to_dict()
    parsed = _parse(baseline_toml([issue], reason="b", expires=None))
    assert [s.path for s in parsed] == ["src/a[[]1].py", "src/b.py"]
    assert apply([_grouped(["src/a[1].py", "src/b.py"])], parsed, TODAY).kept == []
    truncated = _grouped(["src/a.py"], occurrences=3).to_dict()
    [rule_wide] = _parse(baseline_toml([truncated], reason="b", expires=None))
    assert rule_wide.path is None


def test_undecodable_repository_file_is_reported_not_fatal(pipeline):
    (pipeline / ".drrepo.toml").write_bytes(b"\xff\xfe\x00bad")
    report = _run(Config(trust_repo_suppressions=True))
    status = report["collector_status"]["suppressions"]
    assert status["status"] == "error" and "cannot read" in status["detail"]


def test_clone_is_cleaned_up_when_loading_suppressions_fails(tmp_path):
    from unittest.mock import MagicMock, patch

    from drrepo.models import CollectorResult, CollectorStatus

    cloned = MagicMock(path=tmp_path)
    clone_ok = CollectorResult("repo_clone", CollectorStatus.OK, {})
    with (
        patch("drrepo.pipeline.clone_repo", return_value=(cloned, clone_ok)),
        patch.object(Workflow, "_load_suppressions", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError),
    ):
        _run(Config())
    cloned.cleanup.assert_called_once()


def test_control_characters_in_a_hostile_path_are_escaped(tmp_path):
    from drrepo.report.suppressions import append_suppression

    path = tmp_path / ".drrepo.toml"
    issue = {
        "category": "security",
        "source": "bandit",
        "rule_id": "B602",
        "file": "src/a\rb\x1b.py",
        "title": "t",
    }
    append_suppression(path, issue, reason="fp", expires=None)
    assert "\\u000d" in path.read_text(encoding="utf-8")
