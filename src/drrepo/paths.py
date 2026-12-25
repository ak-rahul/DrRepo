"""Where DrRepo keeps its files: keys, reports, score history and logs.

A project folder (the current folder has a `.env` or `.env.local`, as a checkout
of DrRepo does) keeps everything beside it: `reports/` and `logs/`, as before.
Anywhere else DrRepo is an installed app. Report files, which people open and
share, go where documents go; DrRepo's own files (score history, the LLM usage
ledger, the watch list, the dependency cache) and the keys stay in the per-user
app folders, out of synced Documents folders:

- Windows: reports in `Documents\\DrRepo`; the rest in `%LOCALAPPDATA%\\drrepo`
  (logs in its `Logs\\`)
- macOS: reports in `~/Documents/DrRepo`; the rest in
  `~/Library/Application Support/drrepo`, logs in `~/Library/Logs/drrepo`
- Linux: `~/.local/share/drrepo` (reports in its `reports/`), keys in
  `~/.config/drrepo`, logs in `~/.local/state/drrepo/log` (XDG_* move them)

`DATA_DIR` names one folder for all of it instead (`reports/` and `logs/` in
it; the Docker image sets `/app`). platformdirs picks the per-user folders and
reads the platform's own variables and known folders (`LOCALAPPDATA`, a
Documents folder that OneDrive moved, `XDG_*`); DrRepo settings still come only
from `Config.from_env()`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

APP_NAME = "drrepo"
PROJECT_MARKERS = (".env", ".env.local")
REPORTS = "reports"
LOGS = "logs"
LOG_FILE = "app.log"
DOCUMENTS_FOLDER = "DrRepo"
# The folders `drrepo open` and `/open` show.
FOLDERS = ("reports", "data", "logs")


def is_project_folder() -> bool:
    """Whether the current folder has its own `.env` or `.env.local`."""
    return any(Path(name).is_file() for name in PROJECT_MARKERS)


def user_config_dir() -> Path:
    """The per-user folder for the key file (`.env.local`)."""
    import platformdirs

    return platformdirs.user_config_path(APP_NAME, appauthor=False)


def user_data_dir() -> Path:
    """The per-user folder for DrRepo's own files (history, ledgers, cache)."""
    import platformdirs

    return platformdirs.user_data_path(APP_NAME, appauthor=False)


def user_log_dir() -> Path:
    """The per-user folder for `app.log`."""
    import platformdirs

    return platformdirs.user_log_path(APP_NAME, appauthor=False)


def user_reports_dir() -> Path:
    """The per-user folder for report files: `Documents/DrRepo` on Windows and
    macOS, `reports/` in the data folder elsewhere."""
    if sys.platform in ("win32", "darwin"):
        import platformdirs

        return platformdirs.user_documents_path() / DOCUMENTS_FOLDER
    return user_data_dir() / REPORTS


def _local(data_dir: str) -> Path | None:
    """`reports/` under DATA_DIR or the project folder; None for an installed app."""
    if data_dir:
        return Path(data_dir).expanduser() / REPORTS
    return Path(REPORTS) if is_project_folder() else None


def reports_dir(data_dir: str = "") -> Path:
    """Where report files (audit, diff, /export) go by default."""
    return _local(data_dir) or user_reports_dir()


def state_dir(data_dir: str = "") -> Path:
    """Where score history, the LLM usage ledger, the watch list and the
    dependency cache go: beside the reports in a project folder or DATA_DIR."""
    return _local(data_dir) or user_data_dir()


def log_file(data_dir: str = "") -> Path:
    """The default log file: `logs/app.log` under DATA_DIR or the project folder,
    else in the per-user log folder."""
    if data_dir:
        return Path(data_dir).expanduser() / LOGS / LOG_FILE
    if is_project_folder():
        return Path(LOGS) / LOG_FILE
    return user_log_dir() / LOG_FILE


def folder(name: str, data_dir: str = "") -> Path:
    """One of FOLDERS: `reports`, `data` (history and ledgers) or `logs`."""
    if name == "reports":
        return reports_dir(data_dir)
    if name == "data":
        return state_dir(data_dir)
    if name == "logs":
        return log_file(data_dir).parent
    raise ValueError(f"unknown folder {name!r}; choose from {', '.join(FOLDERS)}")


def open_folder(path: Path) -> bool:
    """Create `path` and show it in the file manager; False when none could start."""
    path.mkdir(parents=True, exist_ok=True)
    target = str(path.resolve())
    try:
        if sys.platform == "win32":
            os.startfile(target)  # noqa: S606 (a folder DrRepo chose, not a repository path)
            return True
        opener = shutil.which("open" if sys.platform == "darwin" else "xdg-open")
        if opener is None:
            return False
        subprocess.Popen(
            [opener, target],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    return True
