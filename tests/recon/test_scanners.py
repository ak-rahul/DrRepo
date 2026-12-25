import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from drrepo.config import Config
from drrepo.recon import limits, scanners
from drrepo.recon.scanners import (
    collect_security,
    collect_static_analysis,
    run_bandit,
    run_ruff,
    run_semgrep,
)
from drrepo.recon.secrets import match_secret, scan_secrets


@pytest.fixture
def fake_run(monkeypatch):
    """Replace subprocess.run in the scanner module; records argv and returns canned stdout."""
    calls: list[dict[str, object]] = []
    outputs: dict[str, str] = {}

    def run(argv, **kwargs):
        calls.append({"argv": argv, **kwargs})
        tool = Path(argv[0]).stem
        return SimpleNamespace(stdout=outputs.get(tool, ""), stderr="", returncode=0)

    monkeypatch.setattr(scanners, "find_executable", lambda name: f"/bin/{name}")
    monkeypatch.setattr(scanners, "run_capped", run)
    # On Linux, prlimit would prefix argv and hide the tool name from argv[0].
    monkeypatch.setattr(limits, "_prlimit", lambda: None)
    return SimpleNamespace(calls=calls, outputs=outputs)


def test_ruff_isolated_and_relative_paths(tmp_path, fake_run):
    fake_run.outputs["ruff"] = json.dumps(
        [
            {
                "code": "F821",
                "message": "Undefined name `x`",
                "filename": str(tmp_path / "pkg" / "a.py"),
                "location": {"row": 3},
                "url": "https://docs/F821",
            }
        ]
    )
    result = run_ruff(tmp_path)
    assert result.available
    assert result.findings == [
        {
            "tool": "ruff",
            "rule": "F821",
            "message": "Undefined name `x`",
            "severity": None,
            "file": "pkg/a.py",
            "line": 3,
            "url": "https://docs/F821",
        }
    ]
    call = fake_run.calls[0]
    assert "--isolated" in call["argv"] and call["cwd"] == tmp_path


def test_bandit_skips_asserts_and_excludes_tests(tmp_path, fake_run):
    fake_run.outputs["bandit"] = json.dumps(
        {
            "results": [
                {
                    "test_id": "B602",
                    "issue_text": "shell",
                    "issue_severity": "HIGH",
                    "issue_confidence": "HIGH",
                    "filename": "./app/run.py",
                    "line_number": 8,
                }
            ]
        }
    )
    result = run_bandit(tmp_path)
    assert result.findings[0]["file"] == "app/run.py"
    argv = fake_run.calls[0]["argv"]
    assert argv[argv.index("--skip") + 1] == "B101,B404,B603"
    assert "*/tests/*" in argv[argv.index("-x") + 1]


def test_semgrep_metrics_off(tmp_path, fake_run):
    fake_run.outputs["semgrep"] = json.dumps(
        {
            "results": [
                {
                    "check_id": "python.x.y",
                    "path": "a.py",
                    "start": {"line": 1},
                    "extra": {"message": "m", "severity": "ERROR"},
                }
            ]
        }
    )
    result = run_semgrep(tmp_path)
    assert result.findings[0]["rule"] == "python.x.y"
    assert "--metrics=off" in fake_run.calls[0]["argv"]


def test_unparseable_output_is_unavailable(tmp_path, fake_run):
    fake_run.outputs["ruff"] = "not json"
    result = run_ruff(tmp_path)
    assert not result.available and "unparseable" in result.reason


def test_missing_tool_and_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(scanners, "find_executable", lambda name: None)
    assert run_ruff(tmp_path).reason == "ruff not installed"

    monkeypatch.setattr(scanners, "find_executable", lambda name: "/bin/x")

    def timeout(*_a, **_k):
        raise subprocess.TimeoutExpired("x", 1)

    monkeypatch.setattr(scanners, "run_capped", timeout)
    assert "timed out" in run_bandit(tmp_path, timeout=1).reason


AWS_KEY = "AKIA" + "Q3RZ7XK2M9PLW4TB"
# Split so neither this file nor the repo trips secret scanners (incl. pre-commit).
KEY_HEADER = "PRIVATE" + " KEY"
GH_TOKEN = "ghp_" + "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6"


def test_secret_scan_finds_real_looking_secrets_only(make_repo):
    root = make_repo(
        {
            "config.py": f'AWS = "{AWS_KEY}"\napi_key = "your_api_key_here_please"\n',
            "deploy/key.pem": f"-----BEGIN RSA {KEY_HEADER}-----\nabc\n",
            "tests/certs/server.key": f"-----BEGIN {KEY_HEADER}-----\nabc\n",
            "app.js": f"const t = '{GH_TOKEN}';",
            "settings.py": 'password = "Zx8#kQ2!vB9mW4pL"\n',  # chars outside the generic charset
            "secret = 'aaaaaaaaaaaaaaaaaaaa'.py": "",
            "node_modules/pkg/leak.js": f"'{AWS_KEY}'",
            "img.png": b"\x89PNG\x00" + AWS_KEY.encode(),
        }
    )
    findings = scan_secrets(root)
    found = {(f["file"], f["rule"], f["severity"]) for f in findings}
    assert found == {
        ("config.py", "AWS Access Key", "CRITICAL"),
        ("deploy/key.pem", "Private Key Block", "CRITICAL"),
        ("app.js", "GitHub Token", "CRITICAL"),
        ("tests/certs/server.key", "Private Key Block", "LOW"),  # test fixture
    }
    assert all(AWS_KEY not in json.dumps(f) for f in findings)  # never echo the secret


def test_generic_assignment_needs_entropy(make_repo):
    root = make_repo(
        {"a.py": 'client_secret = "Q7v9XkP2mL4nR8sT6wY1zB3c"\ntoken = "aaaaaaaaaaaaaaaaaaaa"\n'}
    )
    findings = scan_secrets(root)
    assert [(f["line"], f["severity"]) for f in findings] == [(1, "HIGH")]


def test_a_placeholder_does_not_hide_a_real_key_later_on_the_line():
    assert match_secret('keys = ["AKIAEXAMPLEEXAMPLE12"]') is None
    assert match_secret(f'keys = ["AKIAEXAMPLEEXAMPLE12", "{AWS_KEY}"]') == "AWS Access Key"


def test_provider_keys_are_named_by_their_provider():
    body = "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6" * 3
    assert match_secret("k = 'sk-ant-" + "api03-" + body + "'") == "Anthropic API Key"
    assert match_secret("k = 'sk-" + body[:48] + "'") == "OpenAI API Key"
    assert match_secret("k = 'sk-or-" + "v1-" + "3f9a1c7e" * 8 + "'") == "OpenRouter API Key"
    assert match_secret("k = 'glpat-" + body[:20] + "'") == "GitLab Token"
    assert match_secret("k = 'npm_" + body[:36] + "'") == "npm Token"


def test_every_provider_pattern_has_the_literals_it_needs():
    """A pattern runs on a file only if one of its literals occurs: a missing or
    wrong literal would silently stop it from ever matching."""
    from drrepo.recon import secrets

    names = {name for name, _, _ in secrets._SECRET_PATTERNS}
    assert set(secrets._LITERALS) | {secrets._GENERIC} == names
    body = "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7bC0eF3hJ6" * 3
    samples = {
        "Anthropic API Key": "sk-ant-api03-" + body,
        "GitLab Token": "glpat-" + body[:20],
        "npm Token": "npm_" + body[:36],
        "AWS Access Key": AWS_KEY,
    }
    for name, sample in samples.items():
        assert any(literal in sample for literal in secrets._LITERALS[name]), name


def test_scan_finds_secrets_on_any_line(make_repo):
    """Only lines the prefilter picks are checked: keys on the first, a middle and
    the last line, across line endings, are all found."""
    text = f'a = "{AWS_KEY}"\r\nx = 1\n\nb = "{AWS_KEY}"\rc = 2\nd = "{AWS_KEY}"'
    root = make_repo({"keys.py": text.encode()})  # bytes: no newline translation
    assert [f["line"] for f in scan_secrets(root)] == [1, 4, 6]


def test_collect_security_combines_and_reports_tool_status(make_repo, monkeypatch):
    root = make_repo({"a.py": f'k = "{AWS_KEY}"'})
    monkeypatch.setattr(
        "drrepo.recon.scanners.run_bandit",
        lambda *_a, **_k: scanners.ScanResult("bandit", True, [{"tool": "bandit", "rule": "B602"}]),
    )
    monkeypatch.setattr(
        "drrepo.recon.scanners.run_semgrep",
        lambda *_a, **_k: scanners.ScanResult("semgrep", False, reason="semgrep not installed"),
    )
    result = collect_security(str(root), Config())
    assert result.data["tool_status"] == {
        "bandit": "ok",
        "semgrep": "skipped: semgrep not installed",
        "secret_scan": "ok",
    }
    assert {f["tool"] for f in result.data["findings"]} == {"bandit", "secret_scan"}


def test_collect_security_respects_toggles(make_repo):
    root = make_repo({"a.py": "x = 1"})
    result = collect_security(str(root), Config(enable_bandit=False, enable_semgrep=False))
    assert result.data["tool_status"]["bandit"] == "disabled by config"
    assert result.status.value == "ok"  # secret scan still ran


def test_static_analysis_skipped_when_ruff_missing(make_repo, monkeypatch):
    root = make_repo({"a.py": "x"})
    monkeypatch.setattr(
        "drrepo.recon.scanners.run_ruff",
        lambda *_a, **_k: scanners.ScanResult("ruff", False, reason="ruff not installed"),
    )
    result = collect_static_analysis(str(root), Config())
    assert result.status.value == "skipped"
    assert result.data["tool_status"]["ruff"].startswith("skipped")


@pytest.mark.skipif(scanners.find_executable("ruff") is None, reason="ruff not installed")
def test_real_ruff_on_real_file(make_repo):
    root = make_repo({"bad.py": "def f():\n    return undefined_name\n"})
    result = run_ruff(root)
    assert result.available
    assert [(f["rule"], f["file"], f["line"]) for f in result.findings] == [("F821", "bad.py", 2)]


def test_semgrep_rulesets_follow_the_repos_main_languages(make_repo):
    root = make_repo(
        {
            **{f"src/m{i}.py": "x = 1" for i in range(5)},
            **{f"web/c{i}.ts": "let x = 1" for i in range(4)},
            "tools/once.go": "package main",  # below MIN_FILES_FOR_RULESET: no Go ruleset
            **{f"node_modules/lib/i{i}.js": "x" for i in range(9)},  # vendored: ignored
        }
    )
    assert scanners.semgrep_rulesets(root) == ["p/python", "p/typescript"]


def test_semgrep_rulesets_are_capped(make_repo):
    files = {
        f"{lang}/f{i}.{ext}": "x"
        for lang, ext in [("a", "py"), ("b", "js"), ("c", "go"), ("d", "rb"), ("e", "php")]
        for i in range(4)
    }
    assert len(scanners.semgrep_rulesets(make_repo(files))) == scanners.MAX_LANGUAGE_RULESETS


def test_semgrep_gets_every_ruleset_and_collector_records_them(make_repo, fake_run):
    root = make_repo({f"pkg/m{i}.py": "x = 1" for i in range(3)})
    fake_run.outputs["semgrep"] = json.dumps({"results": []})
    fake_run.outputs["bandit"] = json.dumps({"results": []})
    result = collect_security(str(root), Config())
    semgrep_argv = next(c["argv"] for c in fake_run.calls if Path(c["argv"][0]).stem == "semgrep")
    assert "--config=p/security-audit" in semgrep_argv and "--config=p/python" in semgrep_argv
    assert result.data["semgrep_rulesets"] == ["p/security-audit", "p/python"]


def test_the_repository_cannot_configure_or_silence_bandit(tmp_path, fake_run):
    """A `.bandit` file in the tree is never read (an empty `--ini` instead), and
    inline `# nosec` is ignored unless the repository is trusted."""
    run_bandit(tmp_path)
    argv = fake_run.calls[0]["argv"]
    assert argv[argv.index("--ini") + 1] == os.devnull
    assert "--ignore-nosec" in argv
    run_bandit(tmp_path, config=Config(trust_repo_suppressions=True))
    assert "--ignore-nosec" not in fake_run.calls[1]["argv"]
    # In container mode the empty file is the image's, not the host's.
    assert scanners._devnull(Config(scanner_isolation="container")) == "/dev/null"


def test_real_bandit_ignores_a_planted_bandit_file(tmp_path):
    (tmp_path / ".bandit").write_text("[bandit]\ntests: B105\n", encoding="utf-8")
    (tmp_path / "app.py").write_text('x = eval("1")  # nosec\n', encoding="utf-8")
    findings = run_bandit(tmp_path).findings
    assert [f["rule"] for f in findings] == ["B307"]


def test_semgrep_ignores_nosemgrep_unless_trusted(tmp_path, fake_run):
    run_semgrep(tmp_path)
    assert "--disable-nosem" in fake_run.calls[0]["argv"]
    # Nor do the repository's .gitignore files pick what semgrep scans.
    assert "--no-git-ignore" in fake_run.calls[0]["argv"]
    run_semgrep(tmp_path, config=Config(trust_repo_suppressions=True))
    assert "--disable-nosem" not in fake_run.calls[1]["argv"]


def test_redact_secrets_hides_values_and_keeps_placeholders():
    from drrepo.recon.secrets import redact_secrets

    key = "ghp_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"
    BEGIN, PRIVATE = "-----" + "BEGIN ", "PRIVATE" + " KEY-----"  # split: the pre-commit key hook
    text = (
        f'token = "{key}"\n'
        'api_key = "your_api_key_here_123456"\n'
        f"{BEGIN}OPENSSH {PRIVATE}\nb3BlbnNzaC1rZXk\n-----END OPENSSH {PRIVATE}\n"
        f"{BEGIN}EC {PRIVATE}\nunterminated"
    )
    out = redact_secrets(text)
    assert key not in out and "[REDACTED GitHub Token]" in out
    assert "your_api_key_here_123456" in out
    assert "b3BlbnNzaC1rZXk" not in out and "unterminated" not in out
    assert redact_secrets("plain text") == "plain text" and redact_secrets("") == ""


def _fake_key(label="RSA"):
    """A key-shaped block built at run time (the pre-commit key hook scans this file)."""
    import base64

    body = base64.b64encode(bytes(range(256)) * 3).decode()
    lines = [body[i : i + 64] for i in range(0, len(body), 64)]
    dash = "-" * 5
    header = f"{dash}BEGIN {label} PRIVATE KEY{dash}"
    footer = f"{dash}END {label} PRIVATE KEY{dash}"
    return header, lines, footer


def test_a_header_literal_in_source_redacts_only_the_header():
    from drrepo.recon.secrets import redact_secrets

    header, _lines, footer = _fake_key()
    code = f'HEADER = "{header}"\ndef parse(data):\n    return data\nFOOTER = "{footer}"\n'
    out = redact_secrets(code)
    assert header not in out
    assert "def parse(data):\n    return data\n" in out and footer in out


def test_a_key_is_redacted_whole_and_keeps_its_line_breaks():
    from drrepo.recon.secrets import redact_secrets

    header, lines, footer = _fake_key()
    text = "before\n" + "\n".join([header, *lines, footer]) + "\nafter\n"
    out = redact_secrets(text)
    assert not any(line in out for line in lines) and footer not in out
    assert out.count("\n") == text.count("\n")  # line numbers after it still match
    assert out.splitlines()[-1] == "after"
    # Cut short (no footer), and inside a string literal with escaped newlines.
    assert not any(line in redact_secrets("\n".join([header, *lines[:3]])) for line in lines)
    escaped = 'k = "' + "\\n".join([header, *lines[:3], footer]) + '"\nnext()'
    assert redact_secrets(escaped).endswith('"\nnext()') and lines[1] not in redact_secrets(escaped)


def test_body_lines_without_their_header_are_redacted():
    # A line range or search hit from inside a key: no header in the text.
    from drrepo.recon.secrets import redact_secrets

    _header, lines, _footer = _fake_key()
    numbered = "\n".join(f"{n:>5}| {line}" for n, line in enumerate(lines[1:5], start=2))
    out = redact_secrets(numbered)
    assert not any(line in out for line in lines[1:5]) and "    2| " in out
    # One such line alone (a token, a digest) and hex digests stay.
    assert redact_secrets(lines[1]) == lines[1]
    digests = "\n".join(["sha256:" + "ab" * 32] * 3)
    assert redact_secrets(digests) == digests


def test_adjacent_sri_hashes_are_not_taken_for_a_key_body():
    from drrepo.recon.secrets import redact_secrets

    _header, lines, _footer = _fake_key()
    html = "\n".join(
        f'<script src="{n}.js" integrity="sha384-{line}" crossorigin="anonymous"></script>'
        for n, line in enumerate(lines[1:3])
    )
    assert redact_secrets(html) == html
    # Body lines that look like one get a neutral marker, not "private key".
    out = redact_secrets("\n".join(lines[1:3]))
    assert "Private Key" not in out and out.count("[REDACTED Base64 Block]") == 2
