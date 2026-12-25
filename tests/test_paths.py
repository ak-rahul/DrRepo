"""Where reports, history, logs and the per-user key file go (`drrepo.paths`)."""

import argparse
from pathlib import Path

import pytest

from drrepo import paths
from drrepo.config import Config
from drrepo.interfaces.cli import _log_path, _output_dir
from drrepo.report.store import store_path
from drrepo.usage import ledger_path

# Captured at import, before the autouse fixture swaps it for a temporary folder.
REAL_USER_REPORTS_DIR = paths.user_reports_dir


@pytest.mark.parametrize("marker", [".env", ".env.local"])
def test_a_project_folder_keeps_reports_and_logs_beside_it(tmp_path, monkeypatch, marker):
    monkeypatch.chdir(tmp_path)
    (tmp_path / marker).write_text("LOG_LEVEL=INFO\n", encoding="utf-8")

    assert paths.is_project_folder()
    assert paths.reports_dir() == Path("reports")
    assert paths.state_dir() == Path("reports")
    assert paths.log_file() == Path("logs") / "app.log"
    assert store_path(Config()) == Path("reports") / "history.json"


def test_any_other_folder_uses_the_per_user_folders(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    assert not paths.is_project_folder()
    # Report files where people open them; DrRepo's own files in the app folder.
    assert paths.reports_dir() == paths.user_reports_dir()
    assert paths.state_dir() == paths.user_data_dir()
    assert paths.log_file() == paths.user_log_dir() / "app.log"
    config = Config()
    assert store_path(config) == paths.user_data_dir() / "history.json"
    assert ledger_path(config) == paths.user_data_dir() / "llm_usage.json"
    sqlite = Config(store_backend="sqlite")
    assert store_path(sqlite) == paths.user_data_dir() / "drrepo.db"


def test_data_dir_names_one_folder_for_reports_and_logs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("", encoding="utf-8")  # wins over a project folder too
    data = tmp_path / "data"
    config = Config(data_dir=str(data))

    assert paths.reports_dir(config.data_dir) == data / "reports"
    assert paths.state_dir(config.data_dir) == data / "reports"
    assert paths.log_file(config.data_dir) == data / "logs" / "app.log"
    assert store_path(config) == data / "reports" / "history.json"
    # STORE_PATH still wins for the store and the ledgers beside it.
    moved = Config(data_dir=str(data), store_path=str(tmp_path / "s" / "h.json"))
    assert store_path(moved) == tmp_path / "s" / "h.json"
    assert ledger_path(moved) == tmp_path / "s" / "llm_usage.json"


def test_data_dir_is_read_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    assert Config.from_env(env_file=str(tmp_path / "none.env")).data_dir == str(tmp_path)


def test_cli_flags_choose_the_log_file_and_output_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = Config()

    def args(**values):
        return argparse.Namespace(**values)

    assert _log_path(args(log_file=None), config) == paths.user_log_dir() / "app.log"
    assert _log_path(args(log_file=""), config) is None
    assert _log_path(args(log_file="x.log"), config) == Path("x.log")
    assert _output_dir(args(output_dir=None), config) == paths.user_reports_dir()
    assert _output_dir(args(output_dir="out"), config) == Path("out")


def test_the_per_user_folders_are_named_for_drrepo():
    import platformdirs

    for folder in (
        platformdirs.user_config_path(paths.APP_NAME, appauthor=False),
        platformdirs.user_data_path(paths.APP_NAME, appauthor=False),
        platformdirs.user_log_path(paths.APP_NAME, appauthor=False),
    ):
        assert paths.APP_NAME in folder.parts


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("win32", ("Docs", "DrRepo")), ("darwin", ("Docs", "DrRepo")), ("linux", ("data", "reports"))],
)
def test_report_files_go_to_documents_on_windows_and_macos(monkeypatch, platform, expected):
    import platformdirs

    monkeypatch.setattr(paths.sys, "platform", platform)
    monkeypatch.setattr(platformdirs, "user_documents_path", lambda: Path("Docs"))
    monkeypatch.setattr(paths, "user_data_dir", lambda: Path("data"))

    assert REAL_USER_REPORTS_DIR().parts == expected


def test_folder_names_each_drrepo_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    assert paths.folder("reports") == paths.user_reports_dir()
    assert paths.folder("data") == paths.user_data_dir()
    assert paths.folder("logs") == paths.user_log_dir()
    with pytest.raises(ValueError, match="unknown folder"):
        paths.folder("keys")


def test_drrepo_open_prints_the_folder_and_opens_it(tmp_path, monkeypatch, capsys):
    from drrepo.interfaces import cli

    monkeypatch.chdir(tmp_path)
    opened: list[Path] = []
    monkeypatch.setattr(paths, "open_folder", lambda path: opened.append(path) or True)

    assert cli.main(["open", "--log-file", ""]) == cli.EXIT_OK
    assert opened == [paths.user_reports_dir()]
    assert capsys.readouterr().out.strip() == str(paths.user_reports_dir().absolute())

    assert cli.main(["open", "logs", "--print", "--log-file", ""]) == cli.EXIT_OK
    assert opened == [paths.user_reports_dir()]  # --print opens nothing
    assert capsys.readouterr().out.strip() == str(paths.user_log_dir().absolute())

    monkeypatch.setattr(paths, "open_folder", lambda path: False)
    assert cli.main(["open", "data", "--log-file", ""]) == cli.EXIT_ERROR
    assert "Could not start a file manager" in capsys.readouterr().err
