"""Pure view helpers behind the Streamlit UI."""

import time

import pytest

from drrepo.interfaces import ui_data as ui


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("![x](https://evil.example/p.png)", r"\!\[x\]\(https://evil.example/p.png\)"),
        ("<img src=x onerror=alert(1)>", r"\<img src=x onerror=alert\(1\)\>"),
        ("costs $5 and $6", r"costs \$5 and \$6"),
        ("*bold* _it_ `code`", r"\*bold\* \_it\_ \`code\`"),
        ("# Heading", r"\# Heading"),
        ("- item\n1. first\n---", "\\- item\n1\\. first\n\\---"),
        ("README.md in a-b/c, v1.2", "README.md in a-b/c, v1.2"),  # ordinary text untouched
        (None, ""),
    ],
)
def test_escape_markdown(raw, escaped):
    assert ui.escape_markdown(raw) == escaped


def test_escape_markdown_keeps_indentation_and_is_linear_on_blank_lines():
    assert ui.escape_markdown("a\n\n  - b\n\t2) c") == "a\n\n  \\- b\n\t2\\) c"
    started = time.monotonic()
    ui.escape_markdown("\n" * 100_000 + "x")
    assert time.monotonic() - started < 1


def _issue(title, severity="high", category="security", source="bandit", file="a.py", rule="B1"):
    return {
        "title": title,
        "severity": severity,
        "category": category,
        "source": source,
        "rule_id": rule,
        "file": file,
        "line": 3,
        "occurrences": 1,
    }


ISSUES = [
    _issue("Shell injection"),
    _issue("Weak hash", severity="low", rule="B303"),
    _issue("[disputed] Token leak", source="investigator:security", rule="agent-finding"),
    _issue("No usage", category="documentation", source="readme_analyzer", file="README.md"),
]


def test_filter_issues():
    titles = lambda issues: [i["title"] for i in issues]  # noqa: E731
    assert titles(ui.filter_issues(ISSUES, severities=["low"])) == ["Weak hash"]
    assert titles(ui.filter_issues(ISSUES, origin="Agents")) == ["[disputed] Token leak"]
    assert len(ui.filter_issues(ISSUES, origin="Scanners and checks")) == 3
    assert "[disputed] Token leak" not in titles(ui.filter_issues(ISSUES, hide_marked=True))
    assert titles(ui.filter_issues(ISSUES, query="readme")) == ["No usage"]  # file match
    assert titles(ui.filter_issues(ISSUES, query="B303")) == ["Weak hash"]  # rule match
    assert titles(ui.filter_issues(ISSUES, sources=["readme_analyzer"])) == ["No usage"]
    assert ui.filter_issues(ISSUES, categories=[]) == []


def test_issue_heading_is_escaped_and_counts_once():
    heading = ui.issue_heading(dict(_issue("Use `eval`"), occurrences=3))
    assert heading == r"🟠 Use \`eval\` ×3 — a.py:3"
    counted = ui.issue_heading(dict(_issue("bandit B603 (8 occurrences)"), occurrences=8))
    assert "×8" not in counted


def test_page():
    assert ui.page(list(range(120)), 3, 50) == (list(range(100, 120)), 3)
    assert ui.page(list(range(10)), 9, 50) == (list(range(10)), 1)  # clamped
    assert ui.page([], 1, 50) == ([], 1)


REPORT = {
    "dependencies": [
        {
            "ecosystem": "PyPI",
            "name": "jinja2",
            "version": "3.1.2",
            "scope": "runtime",
            "license": "BSD-3-Clause",
            "vulnerabilities": ["GHSA-1", "GHSA-2"],
        },
        {
            "ecosystem": "PyPI",
            "name": "pytest",
            "version": "8.0",
            "scope": "dev",
            "license": None,
            "vulnerabilities": [],
        },
        {
            "ecosystem": "npm",
            "name": "left-pad",
            "version": "1.0.0",
            "scope": "runtime",
            "license": None,
            "vulnerabilities": [],
        },
    ],
    "llm_usage": {"by_label": {"planner": 100, "investigation:security": 300}},
    "suppressed": [
        {
            "issue": _issue("Shell"),
            "suppression": {
                "rule": "bandit/B1",
                "path": None,
                "reason": "by design",
                "expires": None,
                "origin": "local",
            },
        }
    ],
    "provenance": {
        "llm": {"provider": "groq", "model": "m", "roles": {"planner": "m", "critic": "c"}},
        "tools": {"ruff": "0.1", "semgrep": None},
        "instructions": {"planner": "abc"},
    },
}


def test_tables():
    rows = ui.dependency_rows(REPORT)
    assert rows[0]["package"] == "jinja2" and rows[0]["advisories"] == 2  # vulnerable first
    assert [r["package"] for r in ui.dependency_rows(REPORT, vulnerable_only=True)] == ["jinja2"]
    assert ui.license_counts(REPORT) == {"unknown": 1, "BSD-3-Clause": 1}  # runtime only
    assert ui.usage_rows(REPORT)[0] == {
        "step": "investigation:security",
        "tokens": 300,
        "share": "75%",
    }
    assert ui.suppressed_rows(REPORT)[0]["reason"] == "by design"
    tables = ui.provenance_rows(REPORT)
    assert {r["role"] for r in tables["models"]} == {"planner", "critic"}
    assert {"tool": "semgrep", "version": "not installed"} in tables["tools"]
    assert ui.usage_rows({}) == [] and ui.provenance_rows({})["models"] == []


def test_history_and_diff_rows():
    runs = [
        {"timestamp": "2026-11-01T10:00:00+00:00", "overall_score": 70.0},
        {"timestamp": None, "overall_score": 1.0},
        {"timestamp": "2026-11-02T10:00:00+00:00", "overall_score": 72.5},
    ]
    assert ui.history_points(runs) == [
        {"run": "2026-11-01 10:00", "overall": 70.0},
        {"run": "2026-11-02 10:00", "overall": 72.5},
    ]
    per_category = [
        {**runs[0], "category_scores": {"security": 60.0}},
        {**runs[2], "category_scores": {"security": 65.0, "code_quality": 80.0}},
    ]
    assert ui.history_points(per_category) == [
        {"run": "2026-11-01 10:00", "overall": 70.0, "Security": 60.0, "Code Quality": None},
        {"run": "2026-11-02 10:00", "overall": 72.5, "Security": 65.0, "Code Quality": 80.0},
    ]
    diff = {"category_deltas": {"code_quality": {"base": 90.0, "head": 80.0, "delta": -10.0}}}
    assert ui.category_delta_rows(diff) == [
        {"category": "Code Quality", "base": 90.0, "head": 80.0, "change": -10.0}
    ]


def test_evidence_steps_are_the_calls_that_touched_the_cited_file():
    trace = [
        {"tool": "list_directory", "tool_input": {"path": "."}, "observation": "app.py\nlib.py"},
        {"tool": "read_file", "tool_input": {"path": "app.py"}, "observation": "DEBUG = True"},
        {"tool": "read_file", "tool_input": {"path": "lib.py"}, "observation": "x = 1"},
    ]
    report = {"category_scores": {"security": {"investigation_trace": trace}}}
    agent = {"source": "investigator:security", "category": "security", "file": "app.py"}
    assert [s["tool"] for s in ui.evidence_steps(agent, report)] == ["list_directory", "read_file"]
    assert ui.evidence_steps({**agent, "source": "bandit"}, report) == []  # scanners need no trace
    assert ui.evidence_steps({**agent, "file": None}, report) == []


def _repo(name, overall, categories, issues=(), deps=(), counts=None):
    return {
        "repository": {"full_name": name},
        "overall_score": overall,
        "issue_counts": counts or {},
        "category_scores": {
            c: {"score": score, "assessed": score is not None} for c, score in categories.items()
        },
        "issues": list(issues),
        "dependencies": list(deps),
    }


def _rule_issue(source, rule, severity, occurrences=1):
    return {"source": source, "rule_id": rule, "severity": severity, "occurrences": occurrences}


def _dep(name, version, advisories=0):
    return {
        "ecosystem": "PyPI",
        "name": name,
        "version": version,
        "vulnerabilities": [f"GHSA-{n}" for n in range(advisories)],
    }


def test_repo_compare_rows_line_up_categories_and_skip_unassessed():
    a = _repo("o/a", 70.0, {"security": 60.0, "documentation": None})
    b = _repo("o/b", 80.5, {"security": 75.0, "code_quality": 90.0})
    rows = {r["category"]: r for r in ui.repo_compare_rows(a, b)}
    assert rows["Overall"] == {
        "category": "Overall",
        "o/a": 70.0,
        "o/b": 80.5,
        "difference (B − A)": 10.5,
    }
    assert rows["Security"]["difference (B − A)"] == 15.0
    assert (
        rows["Documentation"]["o/a"] is None and rows["Documentation"]["difference (B − A)"] is None
    )
    assert rows["Code Quality"]["o/a"] is None


def test_same_named_repositories_get_distinct_columns():
    a, b = _repo("o/x", 1.0, {}), _repo("o/x", 2.0, {})
    assert ui.repo_names(a, b) == ("o/x (A)", "o/x (B)")


def test_issue_counts_side_by_side():
    a = _repo("o/a", 1.0, {}, counts={"high": 2})
    b = _repo("o/b", 1.0, {}, counts={"high": 1, "low": 4})
    assert ui.issue_count_rows(a, b)[1] == {"severity": "high", "o/a": 2, "o/b": 1}
    assert ui.issue_count_rows(a, b)[3] == {"severity": "low", "o/a": 0, "o/b": 4}


def test_dependency_overlap():
    a = _repo("o/a", 1.0, {}, deps=[_dep("requests", "2.0", 1), _dep("rich", "13")])
    b = _repo(
        "o/b", 1.0, {}, deps=[_dep("requests", "2.31"), _dep("httpx", "0.27"), _dep("x", "1")]
    )
    overlap = ui.dependency_overlap(a, b)
    assert overlap["only_a"] == 1 and overlap["only_b"] == 2
    assert overlap["shared"] == [
        {
            "ecosystem": "PyPI",
            "package": "requests",
            "o/a version": "2.0",
            "o/b version": "2.31",
            "advisories": 1,
        }
    ]


def test_rule_overlap_lists_shared_rules_worst_first():
    a = _repo(
        "o/a",
        1.0,
        {},
        issues=[
            _rule_issue("bandit", "B602", "high", 2),
            _rule_issue("ruff", "F401", "low"),
            _rule_issue("layout", None, "low"),
        ],
    )
    b = _repo(
        "o/b",
        1.0,
        {},
        issues=[
            _rule_issue("ruff", "F401", "low", 5),
            _rule_issue("bandit", "B602", "medium"),
            _rule_issue("bandit", "B602", "medium"),
        ],
    )
    assert ui.rule_overlap(a, b) == [
        {"rule": "bandit/B602", "severity": "high", "o/a": 2, "o/b": 2},
        {"rule": "ruff/F401", "severity": "low", "o/a": 1, "o/b": 5},
    ]


def test_history_overlay_puts_both_on_one_axis():
    runs_a = [{"timestamp": "2026-11-01T10:00:00", "overall_score": 70.0}]
    runs_b = [
        {"timestamp": "2026-11-01T10:00:00", "overall_score": 50.0},
        {"timestamp": "2026-11-03T10:00:00", "overall_score": 55.0},
    ]
    assert ui.history_overlay(runs_a, runs_b, ("A", "B")) == [
        {"run": "2026-11-01 10:00", "A": 70.0, "B": 50.0},
        {"run": "2026-11-03 10:00", "A": None, "B": 55.0},
    ]
