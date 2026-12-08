"""CI workflow and Dockerfile audits (zizmor, hadolint, root-user check)."""

import json

import pytest

from drrepo.agents.analysts.maintainability import MaintainabilityAnalyst
from drrepo.agents.analysts.security import SecurityAnalyst
from drrepo.config import Config
from drrepo.recon import infrastructure
from drrepo.recon.infrastructure import check_dockerfile_user, collect_infrastructure, is_dockerfile
from drrepo.recon.scanners import find_executable
from tests.conftest import ok

DANGEROUS_WORKFLOW = """name: pr
on: pull_request_target
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.head.sha }}
      - run: echo "${{ github.event.pull_request.title }}"
"""
ROOT_DOCKERFILE = (
    "FROM python:latest\nARG API_TOKEN=abc123\nRUN pip install flask\nCMD python app.py\n"
)
SAFE_DOCKERFILE = 'FROM python:3.12-slim\nUSER 1000:1000\nCMD ["python", "app.py"]\n'

needs_tools = pytest.mark.skipif(
    not (find_executable("zizmor") and find_executable("hadolint")),
    reason="zizmor/hadolint not installed",
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Dockerfile", True),
        ("dockerfile", True),
        ("Dockerfile.prod", True),
        ("api.Dockerfile", True),
        ("docker-compose.yml", False),
        ("Dockerfiles.md", False),
    ],
)
def test_dockerfile_detection(name, expected):
    assert is_dockerfile(name) is expected


@pytest.mark.parametrize(
    ("text", "flagged"),
    [
        (ROOT_DOCKERFILE, True),
        (SAFE_DOCKERFILE, False),
        ("FROM a AS build\nUSER app\nFROM b\nCMD x\n", True),  # only the final stage counts
        ("FROM a\nUSER app\nUSER root\n", True),
        ("FROM a\nUSER 0:0\n", True),
        ("# no instructions\n", False),
    ],
)
def test_root_user_check_looks_at_the_final_stage(make_repo, text, flagged):
    root = make_repo({"Dockerfile": text})
    assert (check_dockerfile_user(root, root / "Dockerfile") is not None) is flagged


@needs_tools
def test_real_tools_find_workflow_and_container_problems(make_repo):
    root = make_repo(
        {
            ".github/workflows/pr.yml": DANGEROUS_WORKFLOW,
            "Dockerfile": ROOT_DOCKERFILE,
            # A repo-level config and an inline ignore must not silence anything.
            "zizmor.yml": "rules:\n  template-injection:\n    disable: true\n",
            ".hadolint.yaml": "ignored: [DL3007, DL3064]\n",
        }
    )
    result = collect_infrastructure(str(root), Config())
    assert result.data["tool_status"] == {
        "zizmor": "ok",
        "hadolint": "ok",
        "dockerfile_checks": "ok",
    }
    found = {(f["tool"], f["rule"]): f for f in result.data["findings"]}
    injection = found[("zizmor", "template-injection")]
    assert (injection["severity"], injection["file"], injection["line"]) == (
        "high",
        ".github/workflows/pr.yml",
        10,
    )
    assert ("zizmor", "dangerous-triggers") in found
    assert found[("hadolint", "DL3007")]["category"] == "maintainability"
    secret_arg = found[("hadolint", "DL3064")]
    assert (secret_arg["category"], secret_arg["severity"]) == ("security", "medium")
    assert found[("drrepo", "container-runs-as-root")]["category"] == "security"


def test_toggles_and_missing_inputs(make_repo):
    root = make_repo({"Dockerfile": SAFE_DOCKERFILE})
    disabled = collect_infrastructure(
        str(root), Config(enable_workflow_audit=False, enable_dockerfile_audit=False)
    )
    assert set(disabled.data["tool_status"].values()) == {"disabled by config"}


def test_repo_without_workflows_or_dockerfiles(make_repo):
    empty = collect_infrastructure(str(make_repo({"a.py": "x = 1"})), Config())
    assert empty.data["tool_status"]["zizmor"] == "skipped: no GitHub Actions workflows"
    assert empty.data["tool_status"]["hadolint"] == "skipped: no Dockerfiles"


def test_missing_tool_is_skipped_not_fatal(make_repo, monkeypatch):
    monkeypatch.setattr(infrastructure, "tool_command", lambda _name, _config: None)
    root = make_repo(
        {".github/workflows/ci.yml": DANGEROUS_WORKFLOW, "Dockerfile": ROOT_DOCKERFILE}
    )
    result = collect_infrastructure(str(root), Config())
    assert result.data["tool_status"]["zizmor"] == "skipped: zizmor not installed"
    # The built-in root-user check needs no external tool.
    assert [f["rule"] for f in result.data["findings"]] == ["container-runs-as-root"]


def test_analysts_route_findings_by_category():
    findings = [
        {
            "tool": "zizmor",
            "rule": "template-injection",
            "message": "m",
            "severity": "high",
            "file": ".github/workflows/pr.yml",
            "line": 10,
            "category": "security",
        },
        {
            "tool": "hadolint",
            "rule": "DL3007",
            "message": "latest",
            "severity": "low",
            "file": "Dockerfile",
            "line": 1,
            "category": "maintainability",
        },
    ]
    recon = {
        "security": ok({"findings": [], "tool_status": {"bandit": "ok"}}, name="security"),
        "infrastructure": ok(
            {"findings": findings, "tool_status": {"zizmor": "ok", "hadolint": "ok"}},
            name="infrastructure",
        ),
        "repo_layout": ok({"file_structure": {"has_tests": True}}, name="repo_layout"),
    }
    security = SecurityAnalyst().assess(recon)
    assert [i.source for i in security.issues] == ["zizmor"]
    assert security.score < 100
    maintainability = MaintainabilityAnalyst().assess(recon)
    assert "hadolint" in {i.source for i in maintainability.issues}


def _fake_run(monkeypatch, stdout):
    from types import SimpleNamespace

    seen = []

    def run_capped(argv, **kwargs):
        seen.append((argv, kwargs))
        return SimpleNamespace(stdout=stdout, stderr="", returncode=1)

    monkeypatch.setattr(infrastructure, "tool_command", lambda name, _config: f"/bin/{name}")
    monkeypatch.setattr(infrastructure, "run_capped", run_capped)
    return seen


ZIZMOR_OUTPUT = """[
  {"ident": "template-injection", "desc": "code injection via template expansion",
   "url": "https://docs.zizmor.sh/audits/#template-injection",
   "determinations": {"severity": "High", "confidence": "High"},
   "locations": [
     {"symbolic": {"kind": "Related", "key": {"Local": {"verbatim_path": "x"}}},
      "concrete": {"location": {"start_point": {"row": 0}}}},
     {"symbolic": {"kind": "Primary", "annotation": "may expand into attacker-controllable code",
                   "key": {"Local": {"verbatim_path": "/repo/.github/workflows/pr.yml"}}},
      "concrete": {"location": {"start_point": {"row": 9}}}}]},
  {"ident": "artipacked", "desc": "credential persistence",
   "determinations": {"severity": "Medium", "confidence": "Low"},
   "locations": [{"symbolic": {"kind": "Primary", "key": {"Local": {"verbatim_path": ".github/workflows/pr.yml"}}},
                  "concrete": {"location": {"start_point": {"row": 6}}}}]}
]"""


def test_zizmor_output_is_parsed(monkeypatch, tmp_path):
    seen = _fake_run(monkeypatch, ZIZMOR_OUTPUT)
    findings, status = infrastructure.run_zizmor(tmp_path, timeout=30)
    assert status == "ok"
    injection, artipacked = findings
    assert injection["rule"] == "template-injection" and injection["severity"] == "high"
    assert injection["file"] == ".github/workflows/pr.yml"  # container path mapped back
    assert injection["line"] == 10  # zizmor rows are 0-based
    assert injection["message"].endswith(": may expand into attacker-controllable code")
    assert injection["url"] == "https://docs.zizmor.sh/audits/#template-injection"
    # Not in the exploitable set, and low confidence: two levels down.
    assert artipacked["severity"] == "low"
    argv, _ = seen[0]
    assert "--offline" in argv and "--no-config" in argv


def test_hadolint_output_is_parsed_and_filtered(monkeypatch, tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python\n", encoding="utf-8")
    output = json.dumps(
        [
            {"code": code, "level": level, "message": message, "file": str(dockerfile), "line": n}
            for code, level, message, n in [
                ("DL3002", "warning", "Last USER should not be root", 4),
                ("DL3008", "warning", "Pin versions in apt get install", 2),
                ("DL3059", "info", "Multiple consecutive RUN", 3),
                ("SC2086", "error", "Double quote", 5),
            ]
        ]
    )
    _fake_run(monkeypatch, output)
    findings, status = infrastructure.run_hadolint(tmp_path, [dockerfile], timeout=30)
    assert status == "ok"
    by_rule = {f["rule"]: f for f in findings}
    assert set(by_rule) == {"DL3002", "DL3008", "SC2086"}  # info-level dropped
    assert by_rule["DL3002"]["severity"] == "medium" and by_rule["DL3002"]["category"] == "security"
    assert by_rule["DL3008"]["category"] == "maintainability"
    assert by_rule["DL3008"]["url"].endswith("/DL3008") and by_rule["SC2086"]["url"] is None
    assert by_rule["DL3002"]["file"] == "Dockerfile"


def test_unparseable_linter_output_is_a_skip(monkeypatch, tmp_path):
    _fake_run(monkeypatch, "not json")
    findings, status = infrastructure.run_zizmor(tmp_path, timeout=30)
    assert findings == [] and status.startswith("skipped: unparseable output")
