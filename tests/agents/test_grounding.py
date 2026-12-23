"""Agent findings are verified against the clone and the agent's own tool trace."""

import pytest

from drrepo.agents.grounding import UNVERIFIED_MARK, examined_paths, ground_issues
from drrepo.models import Category, Issue, Location, Severity, ToolCallTrace

SOURCE = "import os\n\n\ndef run(cmd):\n    os.system(cmd)  # shell injection\n    return True\n"


@pytest.fixture
def root(make_repo):
    return make_repo({"app/run.py": SOURCE, "docs/guide.md": "# Guide\n"})


def _issue(file=None, line=None, severity=Severity.HIGH, title="Shell injection"):
    locations = [Location(file, line)] if file else []
    return Issue(
        severity,
        Category.SECURITY,
        title,
        "desc",
        "fix",
        "investigator:security",
        locations=locations,
    )


def _read(path):
    return ToolCallTrace("read_file", {"path": path}, "    1| import os")


def test_verified_finding_passes_unchanged(root):
    issue = _issue("app/run.py", 5)
    result = ground_issues(
        [issue], clone_root=str(root), trace=[_read("app/run.py")], evidence={0: "os.system(cmd)"}
    )
    assert result.kept == [issue] and not result.downgraded and not result.dropped
    assert result.note() is None


@pytest.mark.parametrize("severity", [Severity.CRITICAL, Severity.HIGH])
def test_severe_finding_without_evidence_is_capped_at_medium(root, severity):
    issue = _issue("app/run.py", 5, severity=severity)
    [kept] = ground_issues([issue], clone_root=str(root), trace=[_read("app/run.py")]).kept
    assert kept.severity is Severity.MEDIUM
    assert kept.title.startswith(UNVERIFIED_MARK)
    assert "quoted no code" in kept.description


def test_medium_finding_needs_no_evidence(root):
    issue = _issue("app/run.py", 5, severity=Severity.MEDIUM)
    assert ground_issues([issue], clone_root=str(root), trace=[_read("app/run.py")]).kept == [issue]


@pytest.mark.parametrize(
    ("file", "line", "reason"),
    [
        ("app/missing.py", 1, "does not exist"),
        ("app/run.py", 99, "outside app/run.py"),
        ("../etc/passwd", 1, "outside the repository"),
        ("app", None, "does not exist"),  # a directory, not a file
    ],
)
def test_fabricated_citations_are_dropped(root, file, line, reason):
    result = ground_issues([_issue(file, line)], clone_root=str(root), trace=[_read(file)])
    assert result.kept == []
    assert reason in result.dropped[0][1]
    assert "dropped 1" in (result.note() or "")


def test_unread_file_is_capped_at_low_and_marked(root):
    result = ground_issues([_issue("app/run.py", 5)], clone_root=str(root), trace=[])
    [kept] = result.kept
    assert kept.severity is Severity.LOW
    assert kept.title.startswith(UNVERIFIED_MARK)
    assert "never opened or searched app/run.py" in kept.description


def test_no_file_cited_is_capped_at_low(root):
    [kept] = ground_issues([_issue()], clone_root=str(root), trace=[]).kept
    assert kept.severity is Severity.LOW and "cites no file" in kept.description


def test_low_findings_keep_their_severity_when_downgraded(root):
    [kept] = ground_issues([_issue(severity=Severity.LOW)], clone_root=str(root), trace=[]).kept
    assert kept.severity is Severity.LOW


def test_quoted_evidence_must_be_in_the_file_near_the_line(root):
    trace = [_read("app/run.py")]
    good = ground_issues(
        [_issue("app/run.py", 5)], clone_root=str(root), trace=trace, evidence={0: "os.system(cmd)"}
    )
    assert good.kept[0].severity is Severity.HIGH
    bad = ground_issues(
        [_issue("app/run.py", 5)],
        clone_root=str(root),
        trace=trace,
        evidence={0: "eval(user_input)"},
    )
    assert (
        bad.kept[0].severity is Severity.LOW and "evidence was not found" in bad.kept[0].description
    )


def test_search_results_and_scanner_reports_count_as_examined(root):
    search = ToolCallTrace("search_code", {"pattern": "os.system"}, "app/run.py:5: os.system(cmd)")
    scan_hit = ToolCallTrace(
        "run_scanner_on_path",
        {"scanner": "bandit", "path": "."},
        "app/run.py:5: [HIGH] B605: Starting a process with a shell",
    )
    scan_file = ToolCallTrace(
        "run_scanner_on_path", {"scanner": "bandit", "path": "app/run.py"}, "bandit found no issues"
    )
    assert "app/run.py" in examined_paths([search]).files
    assert "app/run.py" in examined_paths([scan_hit]).files
    assert "app/run.py" in examined_paths([scan_file], str(root)).files


@pytest.mark.parametrize(
    "step",
    [
        # Listing a directory shows names, not contents: not enough to verify a claim.
        ToolCallTrace("list_directory", {"path": "app"}, "file  app/run.py  (80 bytes)"),
        ToolCallTrace("find_files", {"glob": "**"}, "app/run.py\ndocs/guide.md"),
        # A scan of the whole repository examines only the files it reported on.
        ToolCallTrace("run_scanner_on_path", {"scanner": "bandit", "path": "."}, ""),
        ToolCallTrace("run_scanner_on_path", {"scanner": "bandit", "path": "app"}, "no issues"),
    ],
)
def test_names_and_directory_scans_do_not_count_as_examined(root, step):
    issue = _issue("app/run.py", 5)
    result = ground_issues([issue], clone_root=str(root), trace=[step], evidence={0: "os.system"})
    [kept] = result.kept
    assert kept.severity is Severity.LOW
    assert "never opened or searched" in kept.description


def test_fenced_and_hostile_observations_are_parsed_safely():
    out = "<<<TOOL_OUTPUT-0123abcd\napp/run.py:5: os.system(cmd)\nTOOL_OUTPUT-0123abcd>>>"
    assert examined_paths([ToolCallTrace("search_code", {}, out)]).files == {"app/run.py"}
    hostile = "\x1b[2Japp/x.py:1: hit\nERROR: nope\n... and 3 more\nnot a location"
    assert examined_paths([ToolCallTrace("search_code", {}, hostile)]).files == {"app/x.py"}


def test_evidence_quoted_from_the_redacted_file_still_counts(make_repo):
    """Agents read files through `fence`, with secrets redacted, and may quote that."""
    key = "ghp_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"
    root = make_repo({"app/config.py": f'GITHUB_TOKEN = "{key}"\n'})
    issue = _issue("app/config.py", 1, title="Hardcoded token")
    result = ground_issues(
        [issue],
        clone_root=str(root),
        trace=[_read("app/config.py")],
        evidence={0: 'GITHUB_TOKEN = "[REDACTED GitHub Token]"'},
    )
    assert result.kept == [issue]
