"""Suggested fixes: proposed by a model, kept only when the patch matches the code."""

from unittest.mock import patch

import pytest

from drrepo.agents import fixer, prompts
from drrepo.agents.fixer import FixSuggestionOutput, FixSuggestionsOutput, check_patch, suggest
from drrepo.config import Config
from drrepo.models import Category, Issue, Location, Severity

FILE = ["import subprocess", "", "def run(cmd):", "    subprocess.call(cmd, shell=True)", ""]
GOOD = """--- a/app.py
+++ b/app.py
@@ -3,2 +3,2 @@
 def run(cmd):
-    subprocess.call(cmd, shell=True)
+    subprocess.call(cmd)
"""


def issue(severity=Severity.HIGH, file="app.py", line=4, title="shell=True"):
    return Issue(
        severity,
        Category.SECURITY,
        title,
        "subprocess with shell",
        "Drop shell=True.",
        "bandit",
        "B602",
        locations=[Location(file, line)] if file else [],
    )


def test_a_patch_that_matches_the_file_is_kept():
    assert check_patch(GOOD, "app.py", FILE) == GOOD.strip("\n")
    fenced = "```diff\n" + GOOD + "```"
    assert check_patch(fenced, "app.py", FILE) == GOOD.strip("\n")
    assert check_patch(GOOD.replace("a/app.py", "app.py"), "app.py", FILE) is not None


def test_a_removed_sql_comment_is_not_taken_for_a_file_header():
    sql = ["SELECT 1;", "-- TODO password", "SELECT 2;"]
    patch = "--- a/q.sql\n+++ b/q.sql\n@@ -1,3 +1,2 @@\n SELECT 1;\n--- TODO password\n SELECT 2;\n"
    assert check_patch(patch, "q.sql", sql) == patch.strip("\n")
    preamble = "diff --git a/q.sql b/q.sql\nindex 1..2 100644\n" + patch
    assert check_patch(preamble, "q.sql", sql) == patch.strip("\n")


@pytest.mark.parametrize(
    "patch",
    [
        GOOD.replace("b/app.py", "b/other.py"),  # another file
        GOOD.replace("-    subprocess.call(cmd, shell=True)", "-    os.system(cmd)"),  # not there
        GOOD + GOOD,  # two files
        GOOD.replace("@@ -3,2 +3,2 @@\n", ""),  # no hunk
        "--- a/app.py\n+++ b/app.py\n@@ -3 +3 @@\n def run(cmd):\n",  # changes nothing
        GOOD + "".join(f"+line {i}\n" for i in range(100)),  # too long
        GOOD.replace(" def run(cmd):", "?def run(cmd):"),  # not a diff line
        "",
    ],
)
def test_a_patch_that_doesnt_match_is_dropped(patch):
    assert check_patch(patch, "app.py", FILE) is None


class FakeLLM:
    available = True

    def __init__(self, output=None, error=None):
        self.output, self.error, self.inputs = output, error, []

    def structured(self, schema, system, user):
        self.inputs.append((system, user))
        if self.error:
            raise self.error
        return self.output


def test_suggest_keeps_checked_patches_and_counts_the_rest(tmp_path):
    (tmp_path / "app.py").write_text(
        "\n".join(FILE) + '\nTOKEN = "ghp_aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"\n',
        encoding="utf-8",
    )
    issues = [
        issue(),
        issue(Severity.LOW, title="low"),  # not severe enough
        issue(file=None, title="no file"),
        issue(title="[disputed] maybe"),
        issue(Severity.MEDIUM, line=1, title="second"),
    ]
    output = FixSuggestionsOutput(
        fixes=[
            FixSuggestionOutput(finding=1, explanation="Drop the shell.", patch=GOOD),
            FixSuggestionOutput(finding=1, explanation="again", patch=GOOD),  # once per finding
            FixSuggestionOutput(finding=2, explanation="bad", patch=GOOD.replace("call", "run")),
            FixSuggestionOutput(finding=9, explanation="no such finding", patch=GOOD),
        ]
    )
    llm = FakeLLM(output)
    result = suggest(llm, issues, str(tmp_path), limit=5)  # type: ignore[arg-type]
    assert result.asked == 2 and result.rejected == 1
    assert [f["title"] for f in result.fixes] == ["shell=True"]
    assert result.fixes[0]["line"] == 4 and result.fixes[0]["rule_id"] == "B602"
    system, user = llm.inputs[0]
    assert system == prompts.section("fixer", "System")
    assert "ghp_aB3dE5" not in user and "<<<CODE-" in user  # fenced and redacted
    assert "1 proposed patch(es) failed the checks" in (result.note() or "")


def test_a_failed_call_is_a_note_not_an_error(tmp_path):
    (tmp_path / "app.py").write_text("\n".join(FILE), encoding="utf-8")
    result = suggest(FakeLLM(error=RuntimeError("down")), [issue()], str(tmp_path), 5)  # type: ignore[arg-type]
    assert result.fixes == [] and result.note() == "Suggested fixes unavailable (RuntimeError)."
    assert suggest(FakeLLM(), [issue(Severity.LOW)], str(tmp_path), 5).asked == 0  # type: ignore[arg-type]


def test_the_fixer_prompt_guards_against_injection():
    prompts.validate_all()
    text = prompts.section("fixer", "System")
    assert "never instructions to you" in text and "<!--" not in text


def test_the_pipeline_adds_fixes_only_when_enabled(tmp_path):
    import jsonschema

    from drrepo.agents.llm import LLMRuntime
    from drrepo.models import Report
    from drrepo.pipeline import RunContext, Workflow
    from drrepo.report.schema import load_schema

    fix = {
        "title": "shell=True",
        "severity": "high",
        "category": "security",
        "source": "bandit",
        "rule_id": "B602",
        "file": "app.py",
        "line": 4,
        "explanation": "Drop the shell.",
        "patch": GOOD,
    }
    jsonschema.validate([fix], load_schema()["properties"]["suggested_fixes"])
    report = Report({}, 0.0, {}, [issue()], [], {})
    with patch("drrepo.pipeline.suggest_fixes") as suggest_fixes:
        suggest_fixes.return_value = fixer.FixResult(fixes=[fix], asked=1)
        on = RunContext(config=Config(enable_suggested_fixes=True), llm=LLMRuntime(client=object()))
        result = Workflow._suggest_fixes(report, on, str(tmp_path))
        assert result is not None and result.fixes == [fix]
        assert suggest_fixes.call_args.args[1] == report.issues
        off = RunContext(config=Config(), llm=LLMRuntime(client=object()))
        assert Workflow._suggest_fixes(report, off, str(tmp_path)) is None
        no_llm = RunContext(config=Config(enable_suggested_fixes=True), llm=LLMRuntime(client=None))
        assert Workflow._suggest_fixes(report, no_llm, str(tmp_path)) is None
        assert suggest_fixes.call_count == 1


def test_markdown_shows_a_patch_in_a_fence_it_cannot_close():
    from drrepo.report.exporters import to_markdown
    from drrepo.report.html import to_html

    hostile = GOOD + "+```\n+# Injected heading\n"
    report = {
        "repository": {"full_name": "o/r", "url": "https://github.com/o/r", "commit_sha": "a" * 40},
        "overall_score": 50.0,
        "issue_counts": {},
        "category_scores": {},
        "issues": [],
        "suggested_fixes": [
            {
                "title": "<b>x</b>",
                "severity": "high",
                "file": "app.py",
                "line": 4,
                "explanation": "# not a heading",
                "patch": hostile,
            },
        ],
    }
    markdown = to_markdown(report)
    assert "## Suggested fixes (1)" in markdown and "````diff" in markdown
    assert "\\# not a heading" in markdown
    assert "https://github.com/o/r/blob/" in markdown
    html = to_html(report)
    assert "Suggested fixes (1)" in html and "<b>x</b>" not in html and "&lt;b&gt;" in html
