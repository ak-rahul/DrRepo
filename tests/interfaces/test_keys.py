"""`drrepo keys`: API keys saved to .env.local, never printed whole."""

import io
import os
import shutil
import subprocess
import sys

import httpx
import pytest

from drrepo.interfaces import cli, keys
from tests.conftest import mock_http

OPENROUTER_KEY = "sk-or-v1-" + "3f9a1c7e" * 8
GROQ_KEY = "gsk_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7d"
SECRETS = (
    "GROQ_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "MODEL_PROVIDER",
)


@pytest.fixture(autouse=True)
def _own_environment(monkeypatch):
    """`Config.from_env` loads the dotenv files into os.environ: keep that in the test."""
    monkeypatch.setattr(os, "environ", os.environ.copy())
    for name in SECRETS:
        os.environ.pop(name, None)


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path / ".env"


def run_keys(monkeypatch, env_file, *argv, stdin=""):
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    return cli.main(["keys", *argv, "--env-file", str(env_file)])


def test_set_saves_the_key_to_env_local_and_prints_only_a_mask(monkeypatch, env_file, capsys):
    code = run_keys(monkeypatch, env_file, "set", "openrouter", "--no-check", stdin=OPENROUTER_KEY)
    assert code == cli.EXIT_OK
    out = capsys.readouterr()
    assert OPENROUTER_KEY not in out.out + out.err
    assert "OPENROUTER_API_KEY saved" in out.out and "sk-o...1c7e" in out.out
    local = env_file.with_name(".env.local")
    assert f"OPENROUTER_API_KEY='{OPENROUTER_KEY}'" in local.read_text(encoding="utf-8")
    assert not env_file.exists()


def test_set_keeps_the_other_lines_and_default_sets_the_provider(monkeypatch, env_file, capsys):
    local = env_file.with_name(".env.local")
    local.write_text("LOG_LEVEL=DEBUG\nOPENROUTER_API_KEY=old\n", encoding="utf-8")
    code = run_keys(
        monkeypatch, env_file, "set", "openrouter", "--default", "--no-check", stdin=OPENROUTER_KEY
    )
    assert code == cli.EXIT_OK
    text = local.read_text(encoding="utf-8")
    assert "LOG_LEVEL=DEBUG" in text and "old" not in text
    assert "MODEL_PROVIDER='openrouter'" in text
    assert text.count("OPENROUTER_API_KEY") == 1


@pytest.mark.parametrize(
    "pasted",
    ["", "   ", f"{GROQ_KEY} OPENAI_BASE_URL=https://evil.example", f"{GROQ_KEY}'#", "short"],
)
def test_set_refuses_what_no_key_looks_like_and_writes_nothing(
    monkeypatch, env_file, capsys, pasted
):
    assert run_keys(monkeypatch, env_file, "set", "groq", "--no-check", stdin=pasted) == 2
    assert "error:" in capsys.readouterr().err
    assert not env_file.with_name(".env.local").exists()


def test_validate_key_refuses_a_line_break_and_warns_on_the_wrong_provider():
    with pytest.raises(keys.InvalidKeyError):
        keys.validate_key("groq", f"{GROQ_KEY}\nOPENAI_BASE_URL=https://evil.example")
    assert keys.validate_key("groq", f"  {GROQ_KEY}\n") == (GROQ_KEY, None)
    _, warning = keys.validate_key("openai", "sk-ant-api03-" + "x" * 40)
    assert warning and "anthropic" in warning
    _, warning = keys.validate_key("openrouter", "abcdefgh12345678")
    assert warning and "doesn't start like" in warning
    assert keys.guess_target(OPENROUTER_KEY) == "openrouter"


def test_set_warns_when_an_environment_variable_would_win(monkeypatch, env_file, capsys):
    os.environ["GROQ_API_KEY"] = "gsk_from_the_shell"
    assert run_keys(monkeypatch, env_file, "set", "groq", "--no-check", stdin=GROQ_KEY) == 0
    assert "environment variable, which wins" in capsys.readouterr().err


def test_set_checks_the_key_with_the_provider(monkeypatch, env_file, capsys):
    seen = {}

    def key_endpoint(request):
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(401)

    monkeypatch.setattr(
        "drrepo.interfaces.health.new_client",
        lambda: mock_http({"GET openrouter.ai/api/v1/key": key_endpoint}),
    )
    code = run_keys(monkeypatch, env_file, "set", "openrouter", stdin=OPENROUTER_KEY)
    assert code == cli.EXIT_ERROR
    assert seen["auth"] == f"Bearer {OPENROUTER_KEY}"
    out = capsys.readouterr().out
    assert "check: down" in out and OPENROUTER_KEY not in out
    assert env_file.with_name(".env.local").is_file()  # saved: the check only reports


def test_list_masks_keys_and_names_their_source(monkeypatch, env_file, capsys):
    env_file.with_name(".env.local").write_text(f"GROQ_API_KEY={GROQ_KEY}\n", encoding="utf-8")
    assert run_keys(monkeypatch, env_file, "list") == 0
    out = capsys.readouterr().out
    assert GROQ_KEY not in out
    groq = next(line for line in out.splitlines() if line.strip().startswith("groq"))
    assert keys.mask(GROQ_KEY) in groq and ".env.local" in groq
    openai = next(line for line in out.splitlines() if line.strip().startswith("openai"))
    assert "not set" in openai


def test_unset_removes_the_key_and_says_where_it_is_still_set(monkeypatch, env_file, capsys):
    local = env_file.with_name(".env.local")
    local.write_text("GH_TOKEN=ghp_x\nGITHUB_TOKEN=ghp_y\nLOG_LEVEL=DEBUG\n", encoding="utf-8")
    env_file.write_text("GITHUB_TOKEN=ghp_z\n", encoding="utf-8")
    assert run_keys(monkeypatch, env_file, "unset", "github") == 0
    out = capsys.readouterr()
    assert "removed GH_TOKEN, GITHUB_TOKEN" in out.out
    assert "still set in" in out.err
    assert local.read_text(encoding="utf-8").strip() == "LOG_LEVEL=DEBUG"
    assert run_keys(monkeypatch, env_file, "unset", "groq") == 0
    assert "not in" in capsys.readouterr().out


def test_keys_need_an_env_file(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(GROQ_KEY))
    assert cli.main(["keys", "set", "groq", "--env-file", ""]) == cli.EXIT_USAGE


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_git_would_commit_only_an_unignored_file_in_a_repository(tmp_path):
    local = tmp_path / ".env.local"
    local.write_text("X=1\n", encoding="utf-8")
    assert cli._git_would_commit(local) is False  # not a repository
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert cli._git_would_commit(local) is True
    (tmp_path / ".gitignore").write_text(".env.*\n", encoding="utf-8")
    assert cli._git_would_commit(local) is False
