"""Pure report views behind the terminal UI and the CLI."""

from drrepo.interfaces import ui_data as ui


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


def test_matches_searches_title_file_category_source_and_rule():
    titles = lambda query: [i["title"] for i in ISSUES if ui.matches(i, query)]  # noqa: E731
    assert titles("readme") == ["No usage"]  # file
    assert titles("B303") == ["Weak hash"]  # rule
    assert titles("INVESTIGATOR") == ["[disputed] Token leak"]  # source, any case
    assert titles("documentation") == ["No usage"]  # category
    assert len(titles("  ")) == len(ISSUES)


def test_matches_searches_every_location_of_a_grouped_issue():
    grouped = {
        "title": "Weak hash",
        "file": "a.py",
        "locations": [{"file": "a.py", "line": 1}, {"file": "pkg/later.py", "line": 9}],
    }
    assert ui.matches(grouped, "later.py")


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


def test_trace_rows_list_every_tool_call_or_one_categorys():
    report = {
        "category_scores": {
            "security": {
                "investigation_trace": [
                    {"tool": "read_file", "tool_input": {"path": "a.py"}, "observation": "x"}
                ]
            },
            "documentation": {
                "investigation_trace": [{"tool": "search_code", "tool_input": {}, "observation": 3}]
            },
        }
    }
    rows = ui.trace_rows(report)
    assert [r["tool"] for r in rows] == ["read_file", "search_code"]
    assert rows[0]["input"] == '{"path": "a.py"}' and rows[1]["observation"] == "3"
    assert [r["category"] for r in ui.trace_rows(report, "documentation")] == ["documentation"]
    assert ui.trace_rows({}) == []
