import pytest

from drrepo.models import (
    Category,
    CategoryFinding,
    CollectorResult,
    CollectorStatus,
    InvestigationDepth,
    InvestigationPlan,
    Issue,
    Location,
    RepoRef,
    Report,
    Severity,
    ToolCallTrace,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HIGH", Severity.HIGH),
        ("Moderate", Severity.MEDIUM),
        ("ERROR", Severity.HIGH),
        ("info", Severity.LOW),
        ("urgent", Severity.MEDIUM),
        (None, Severity.MEDIUM),
    ],
)
def test_severity_parse(raw, expected):
    assert Severity.parse(raw) == expected


def test_severity_parse_custom_default_and_rank():
    assert Severity.parse("???", default=Severity.HIGH) == Severity.HIGH
    assert [s.rank for s in Severity] == [0, 1, 2, 3]


def test_issue_primary_location_and_dict():
    issue = Issue(
        severity=Severity.HIGH,
        category=Category.SECURITY,
        title="t",
        description="d",
        recommendation="r",
        source="bandit",
        rule_id="B602",
        locations=[Location("a.py", 3), Location("b.py", 9)],
        occurrences=2,
    )
    assert (issue.file, issue.line) == ("a.py", 3)
    d = issue.to_dict()
    assert d["file"] == "a.py" and d["locations"][1] == {"file": "b.py", "line": 9}
    assert d["severity"] == "high" and d["occurrences"] == 2
    assert Issue(Severity.LOW, Category.SECURITY, "x", "", "", "s").file is None


def test_category_finding_dict_rounds_score():
    finding = CategoryFinding(
        category=Category.CODE_QUALITY,
        score=81.26,
        summary="s",
        assessed=False,
        investigation_depth=InvestigationDepth.DEEP,
        investigation_trace=[ToolCallTrace("read_file", {"path": "a"}, "obs")],
        notes=["n"],
    )
    d = finding.to_dict()
    assert d["score"] == 81.3 and d["assessed"] is False and d["investigation_depth"] == "deep"
    assert d["investigation_trace"] == [
        {"tool": "read_file", "tool_input": {"path": "a"}, "observation": "obs"}
    ]


def test_plan_helpers():
    plan = InvestigationPlan.all_shallow("why")
    assert all(plan.depth_for(c) == InvestigationDepth.SHALLOW for c in Category)
    assert plan.to_dict()["security"] == {"depth": "shallow", "rationale": "why"}


def test_collector_result_helpers():
    assert CollectorResult("x", CollectorStatus.OK).ok
    skipped = CollectorResult.skipped("x", "no clone")
    assert not skipped.ok and skipped.to_dict() == {
        "status": "skipped",
        "data": {},
        "detail": "no clone",
    }


def test_report_issue_counts():
    report = Report(
        repository={},
        overall_score=50,
        category_scores={},
        issues=[Issue(Severity.LOW, Category.SECURITY, "a", "", "", "x")] * 2,
        quick_wins=[],
        collector_status={},
    )
    assert report.to_dict()["issue_counts"] == {"critical": 0, "high": 0, "medium": 0, "low": 2}


# ------------------------------------------------------------ RepoRef ---


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/octo/demo",
        "https://github.com/octo/demo/",
        "https://github.com/octo/demo.git",
        "https://github.com/octo/demo/tree/main/src",
        "http://www.github.com/octo/demo",
        "github.com/octo/demo",
        "  https://github.com/octo/demo  ",
        "octo/demo",
        "octo/demo.git",
    ],
)
def test_accepts_common_forms(url):
    assert RepoRef.parse(url) == RepoRef("octo", "demo")


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://example.com/octo/demo",
        "https://github.com/octo",
        "ftp://github.com/octo/demo",
        "https://user:pass@github.com/octo/demo",
        "https://github.com/-bad/demo",
        "https://github.com/octo/..",
        "https://github.com.evil.com/octo/demo",
        "evil.com/octo",  # a host, not an owner
        "octo/demo/extra",
        "-bad/demo",
        "octo",
    ],
)
def test_rejects_invalid(url):
    with pytest.raises(ValueError):
        RepoRef.parse(url)


def test_derived_urls():
    ref = RepoRef("octo", "demo")
    assert ref.full_name == "octo/demo"
    assert ref.html_url == "https://github.com/octo/demo"
    assert ref.clone_url == "https://github.com/octo/demo.git"


def test_severity_lowered_moves_one_level_and_stops_at_low():
    from drrepo.models import Severity

    assert [s.lowered() for s in Severity] == [
        Severity.HIGH,
        Severity.MEDIUM,
        Severity.LOW,
        Severity.LOW,
    ]


@pytest.mark.parametrize(
    ("url", "host", "owner", "name", "full_name"),
    [
        ("https://gitlab.com/group/demo", "gitlab.com", "group", "demo", "gitlab.com/group/demo"),
        ("gitlab.com/a/b/c/-/tree/main", "gitlab.com", "a/b", "c", "gitlab.com/a/b/c"),
        ("https://www.gitlab.com/a/b.git", "gitlab.com", "a", "b", "gitlab.com/a/b"),
        (
            "https://bitbucket.org/ws/repo/src/main/",
            "bitbucket.org",
            "ws",
            "repo",
            "bitbucket.org/ws/repo",
        ),
    ],
)
def test_other_hosts_round_trip_through_full_name(url, host, owner, name, full_name):
    ref = RepoRef.parse(url)
    assert (ref.host, ref.owner, ref.name, ref.full_name) == (host, owner, name, full_name)
    assert RepoRef.parse(ref.full_name) == ref
    assert ref.html_url == f"https://{full_name}" and ref.clone_url.endswith(".git")
    assert not ref.is_github


def test_a_local_git_folder_is_a_repository(tmp_path, monkeypatch):
    repo = tmp_path / "my project"
    (repo / ".git").mkdir(parents=True)
    ref = RepoRef.parse(str(repo))
    assert ref.host == "local" and ref.name == "my project"
    assert ref.full_name == str(repo.resolve()) and RepoRef.parse(ref.full_name) == ref
    assert ref.clone_url.startswith("file://") and ref.html_url == ref.clone_url
    monkeypatch.chdir(tmp_path)
    assert RepoRef.parse("./my project") == ref
    assert RepoRef.parse(repo.resolve().as_uri()) == ref


@pytest.mark.parametrize(
    "path",
    [
        "\\\\host\\share\\repo",
        "//host/share/repo",
        "file://host/share",
        "file:////host/share",
        "file:///\\\\host\\share",
        "file:///%5C%5Chost%5Cshare",
        "file:///%2F%2Fhost/share",
    ],
)
def test_network_paths_are_refused_before_any_lookup(path, monkeypatch):
    from pathlib import Path

    def touched(*_a, **_k):
        raise AssertionError("a network path reached the filesystem")

    monkeypatch.setattr(Path, "resolve", touched)
    with pytest.raises(ValueError, match="Network paths"):
        RepoRef.parse(path)


def test_a_folder_that_isnt_a_git_repository_is_refused(tmp_path):
    with pytest.raises(ValueError, match="not a git repository"):
        RepoRef.parse(str(tmp_path))
    with pytest.raises(ValueError, match="No such folder"):
        RepoRef.parse(str(tmp_path / "missing"))
