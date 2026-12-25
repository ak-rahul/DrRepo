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
    "MODEL_NAME",
    "MODEL_NAME_CRITIC",
    "USE_KEYRING",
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


def test_keys_saved_without_a_local_env_file_go_to_the_user_file(monkeypatch, tmp_path):
    """Started in a folder with no .env, `keys set` saves to ~/.config/drrepo, and a
    `drrepo` started in any other such folder finds the key there."""
    from drrepo import config as config_module

    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    monkeypatch.chdir(first)
    monkeypatch.setattr(sys, "stdin", io.StringIO(OPENROUTER_KEY))
    assert cli.main(["keys", "set", "openrouter", "--no-check"]) == cli.EXIT_OK
    user_local = config_module.local_env_file(config_module.user_env_file())
    assert OPENROUTER_KEY in user_local.read_text(encoding="utf-8")
    assert not list(first.iterdir())

    os.environ.pop("OPENROUTER_API_KEY", None)  # loaded by the first run
    monkeypatch.chdir(second)
    resolved = config_module.resolve_env_file(".env")
    assert config_module.Config.from_env(resolved).openrouter_api_key == OPENROUTER_KEY


def test_import_copies_only_the_keys_to_the_user_file(monkeypatch, env_file, capsys):
    from drrepo import config as config_module

    source = env_file.with_name(".env.local")
    source.write_text(
        f"GROQ_API_KEY={GROQ_KEY}\nGH_TOKEN=ghp_{'x' * 36}\nLOG_LEVEL=DEBUG\n"
        "OPENAI_API_KEY='not a key'\n",
        encoding="utf-8",
    )
    assert cli.main(["keys", "import", str(source)]) == cli.EXIT_OK
    out = capsys.readouterr()
    assert GROQ_KEY not in out.out + out.err and keys.mask(GROQ_KEY) in out.out
    assert "OPENAI_API_KEY" in out.err and "skipped" in out.err
    user_local = config_module.local_env_file(config_module.user_env_file())
    saved = keys.file_keys(user_local)
    assert saved == {"GROQ_API_KEY", "GH_TOKEN"}  # no LOG_LEVEL, no invalid value
    assert "GROQ_API_KEY" in keys.file_keys(source)  # copied, not moved
    assert "--move" in out.out


def test_import_move_leaves_one_copy_that_every_folder_reads(monkeypatch, env_file, capsys):
    from drrepo import config as config_module

    source = env_file.with_name(".env.local")
    source.write_text(f"GROQ_API_KEY={GROQ_KEY}\nLOG_LEVEL=DEBUG\n", encoding="utf-8")
    assert cli.main(["keys", "import", str(source), "--move"]) == cli.EXIT_OK
    assert keys.file_keys(source) == {"LOG_LEVEL"}
    os.environ.pop("GROQ_API_KEY", None)  # loaded by the run above
    # Still read in the checkout (its own .env.local has no key), under its settings.
    config = config_module.Config.from_env(str(env_file))
    assert config.groq_api_key == GROQ_KEY and config.log_level == "DEBUG"


def test_import_to_the_keyring(monkeypatch, env_file, capsys):
    from drrepo import config as config_module

    store: dict[tuple[str, str], str] = {}
    fake = type(
        "FakeKeyring",
        (),
        {
            "set_password": staticmethod(lambda s, n, v: store.__setitem__((s, n), v)),
            "get_password": staticmethod(lambda s, n: store.get((s, n))),
        },
    )
    monkeypatch.setattr(keys, "keyring_module", lambda: fake)
    source = env_file.with_name(".env.local")
    source.write_text(f"GROQ_API_KEY={GROQ_KEY}\n", encoding="utf-8")
    assert cli.main(["keys", "import", str(source), "--move", "--keyring"]) == cli.EXIT_OK
    assert GROQ_KEY in store.values()
    user_local = config_module.local_env_file(config_module.user_env_file())
    assert keys.file_keys(user_local) == {"USE_KEYRING"}
    assert not keys.file_keys(source)


def test_import_to_a_refusing_keyring_leaves_the_user_file_alone(monkeypatch, env_file):
    from drrepo import config as config_module

    def set_password(service, name, value):
        if value.startswith("ghp_"):
            raise RuntimeError("locked")

    fake = type("FakeKeyring", (), {"set_password": staticmethod(set_password)})
    monkeypatch.setattr(keys, "keyring_module", lambda: fake)
    user_local = config_module.local_env_file(config_module.user_env_file())
    user_local.parent.mkdir(parents=True, exist_ok=True)
    user_local.write_text(f"GROQ_API_KEY={GROQ_KEY}\n", encoding="utf-8")
    source = env_file.with_name(".env.local")
    source.write_text(f"GROQ_API_KEY={GROQ_KEY}\nGH_TOKEN=ghp_{'x' * 36}\n", encoding="utf-8")
    assert cli.main(["keys", "import", str(source), "--keyring"]) == cli.EXIT_ERROR
    assert keys.file_keys(user_local) == {"GROQ_API_KEY"}  # kept, and no USE_KEYRING


def test_unset_warns_when_the_user_file_still_has_the_key(monkeypatch, env_file, capsys):
    from drrepo import config as config_module

    env_file.with_name(".env.local").write_text(f"GROQ_API_KEY={GROQ_KEY}\n", encoding="utf-8")
    user_local = config_module.local_env_file(config_module.user_env_file())
    user_local.parent.mkdir(parents=True)
    user_local.write_text(f"GROQ_API_KEY={GROQ_KEY}\n", encoding="utf-8")
    assert run_keys(monkeypatch, env_file, "unset", "groq") == cli.EXIT_OK
    assert f"still set in {user_local}" in capsys.readouterr().err


def test_set_several_keys_reads_one_line_each_and_skips_blank_ones(monkeypatch, env_file, capsys):
    stdin = f"{GROQ_KEY}\n\n{OPENROUTER_KEY}\n"
    code = run_keys(
        monkeypatch, env_file, "set", "groq", "openai,openrouter", "--no-check", stdin=stdin
    )
    assert code == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "OPENAI_API_KEY: skipped" in out
    saved = keys.file_keys(env_file.with_name(".env.local"))
    assert saved == {"GROQ_API_KEY", "OPENROUTER_API_KEY"}


def test_set_all_asks_for_every_key_and_default_needs_one(monkeypatch, env_file, capsys):
    assert run_keys(monkeypatch, env_file, "set", "all", "--no-check", stdin="") == cli.EXIT_OK
    assert capsys.readouterr().out.count(": skipped") == len(keys.KEY_TARGETS)
    code = run_keys(monkeypatch, env_file, "set", "groq", "openai", "--default", "--no-check")
    assert code == cli.EXIT_USAGE
    assert run_keys(monkeypatch, env_file, "set", "nope", "--no-check") == cli.EXIT_USAGE


def test_set_several_continues_past_an_invalid_key(monkeypatch, env_file, capsys):
    stdin = f"has spaces in it\n{OPENROUTER_KEY}\n"
    code = run_keys(monkeypatch, env_file, "set", "groq", "openrouter", "--no-check", stdin=stdin)
    assert code == cli.EXIT_USAGE
    assert keys.file_keys(env_file.with_name(".env.local")) == {"OPENROUTER_API_KEY"}


def test_unset_several_or_all(monkeypatch, env_file, capsys):
    local = env_file.with_name(".env.local")
    local.write_text(
        f"GROQ_API_KEY={GROQ_KEY}\nOPENROUTER_API_KEY={OPENROUTER_KEY}\nGH_TOKEN=ghp_{'x' * 36}\n"
        "LOG_LEVEL=DEBUG\n",
        encoding="utf-8",
    )
    assert run_keys(monkeypatch, env_file, "unset", "groq", "github") == cli.EXIT_OK
    assert keys.file_keys(local) == {"OPENROUTER_API_KEY", "LOG_LEVEL"}
    assert run_keys(monkeypatch, env_file, "unset", "all") == cli.EXIT_OK
    assert keys.file_keys(local) == {"LOG_LEVEL"}


def test_expand_targets():
    assert keys.expand_targets(["github,groq", "groq"]) == ["github", "groq"]
    assert keys.expand_targets(["ALL"]) == list(keys.KEY_TARGETS)
    for bad in (["nope"], [], [","]):
        with pytest.raises(ValueError):
            keys.expand_targets(bad)


@pytest.mark.parametrize("problem", ["missing", "user-file"])
def test_import_refuses_a_missing_file_or_the_user_file(monkeypatch, env_file, problem):
    from drrepo import config as config_module

    if problem == "missing":
        source = env_file.with_name("nope.env")
    else:
        source = config_module.local_env_file(config_module.user_env_file())
        source.parent.mkdir(parents=True)
        source.write_text(f"GROQ_API_KEY={GROQ_KEY}\n", encoding="utf-8")
    assert cli.main(["keys", "import", str(source)]) == cli.EXIT_USAGE


def test_a_local_env_file_still_wins_over_the_user_file(monkeypatch, env_file):
    from drrepo import config as config_module

    env_file.with_name(".env.local").write_text("LOG_LEVEL=DEBUG\n", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(OPENROUTER_KEY))
    assert cli.main(["keys", "set", "openrouter", "--no-check"]) == cli.EXIT_OK
    assert OPENROUTER_KEY in env_file.with_name(".env.local").read_text(encoding="utf-8")
    assert not config_module.user_env_file().parent.exists()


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


def test_default_to_another_provider_clears_the_old_providers_models(monkeypatch, env_file, capsys):
    from drrepo.config import Config

    env_file.write_text("MODEL_NAME=llama-3.3-70b-versatile\nLOG_LEVEL=DEBUG\n", encoding="utf-8")
    local = env_file.with_name(".env.local")
    local.write_text("MODEL_NAME_CRITIC=llama-3.1-8b-instant\n", encoding="utf-8")
    code = run_keys(
        monkeypatch, env_file, "set", "openrouter", "--default", "--no-check", stdin=OPENROUTER_KEY
    )
    assert code == cli.EXIT_OK
    assert "cleared MODEL_NAME, MODEL_NAME_CRITIC" in capsys.readouterr().out
    for name in ("MODEL_PROVIDER", "MODEL_NAME", "MODEL_NAME_CRITIC"):  # a new process
        os.environ.pop(name, None)
    config = Config.from_env(str(env_file))
    assert config.model_provider == "openrouter"
    assert config.model_name == "" and config.model_name_critic == ""
    assert config.log_level == "DEBUG"  # the rest of .env still applies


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
    assert "check openrouter: down" in out and OPENROUTER_KEY not in out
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


class FakeKeyring:
    """The `keyring` API DrRepo uses, over a dict."""

    def __init__(self, fail=False):
        self.store, self.fail = {}, fail

    def get_password(self, service, name):
        if self.fail:
            raise RuntimeError("no backend")
        return self.store.get((service, name))

    def set_password(self, service, name, value):
        if self.fail:
            raise RuntimeError("no backend")
        self.store[(service, name)] = value

    def delete_password(self, service, name):
        del self.store[(service, name)]


@pytest.fixture
def fake_keyring(monkeypatch):
    ring = FakeKeyring()
    monkeypatch.setitem(sys.modules, "keyring", ring)
    return ring


def test_set_keyring_stores_the_key_there_and_config_reads_it(
    monkeypatch, env_file, capsys, fake_keyring
):
    from drrepo.config import Config

    local = env_file.with_name(".env.local")
    local.write_text("GROQ_API_KEY=old_copy_in_the_file\n", encoding="utf-8")
    code = run_keys(monkeypatch, env_file, "set", "groq", "--keyring", "--no-check", stdin=GROQ_KEY)
    assert code == 0
    assert fake_keyring.store == {("drrepo", "GROQ_API_KEY"): GROQ_KEY}
    text = local.read_text(encoding="utf-8")
    assert "GROQ_API_KEY" not in text and "USE_KEYRING='true'" in text
    assert GROQ_KEY not in capsys.readouterr().out

    for name in ("GROQ_API_KEY", "USE_KEYRING"):  # a new process: nothing loaded yet
        os.environ.pop(name, None)
    config, sources = Config.from_env_with_sources(str(env_file))
    assert config.use_keyring and config.groq_api_key == GROQ_KEY
    assert sources["groq_api_key"] == "keyring"
    os.environ["GROQ_API_KEY"] = "gsk_from_the_shell"  # the environment still wins
    assert Config.from_env(str(env_file)).groq_api_key == "gsk_from_the_shell"
    del os.environ["GROQ_API_KEY"]

    assert run_keys(monkeypatch, env_file, "unset", "groq") == 0
    assert fake_keyring.store == {}
    assert "removed GROQ_API_KEY from the OS keyring" in capsys.readouterr().out


def test_use_keyring_without_the_extra_loses_the_keys_not_the_commands(
    monkeypatch, env_file, capsys
):
    """An install without the extra (the global command) must still start, or the
    commands that turn USE_KEYRING off again fail too."""
    from drrepo import config as config_module
    from drrepo.config import Config

    warnings: list[str] = []
    monkeypatch.setattr(config_module, "_warn_keyring_missing", warnings.append)
    monkeypatch.setitem(sys.modules, "keyring", None)
    os.environ["USE_KEYRING"] = "true"
    assert Config.from_env(str(env_file)).groq_api_key == ""
    assert warnings and "uv sync --extra keyring" in warnings[0]
    assert run_keys(monkeypatch, env_file, "unset", "groq") == 0
    assert "OS keyring not changed" in capsys.readouterr().err


def test_a_broken_keyring_backend_loses_the_key_not_the_run(monkeypatch, env_file, capsys):
    from drrepo.config import Config

    monkeypatch.setitem(sys.modules, "keyring", FakeKeyring(fail=True))
    os.environ["USE_KEYRING"] = "true"
    assert Config.from_env(str(env_file)).groq_api_key == ""
    code = run_keys(monkeypatch, env_file, "set", "groq", "--keyring", "--no-check", stdin=GROQ_KEY)
    assert code == cli.EXIT_ERROR and "keyring refused" in capsys.readouterr().err
    assert not env_file.with_name(".env.local").exists()
