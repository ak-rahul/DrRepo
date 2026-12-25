"""Where DrRepo keeps its files: keys, reports, score history and logs.

A project folder (the current folder has a `.env` or `.env.local`, as a checkout
of DrRepo does) keeps everything beside it: `reports/` and `logs/`, as before.
Anywhere else DrRepo is an installed app and uses one per-user home, so runs
from different folders share their reports, history and keys:

- Windows: `%LOCALAPPDATA%\\drrepo` (keys, `reports\\`, `Logs\\app.log`)
- Linux: `~/.config/drrepo` (keys), `~/.local/share/drrepo/reports`,
  `~/.local/state/drrepo/log/app.log` (the XDG_* variables move them)
- macOS: `~/Library/Application Support/drrepo`, logs in `~/Library/Logs/drrepo`

`DATA_DIR` names one folder for reports and logs instead (the Docker image sets
it to `/app`). platformdirs picks the per-user folders and reads the platform's
own variables (`LOCALAPPDATA`, `XDG_*`); DrRepo settings still come only from
`Config.from_env()`.
"""

from __future__ import annotations

from pathlib import Path

APP_NAME = "drrepo"
PROJECT_MARKERS = (".env", ".env.local")
REPORTS = "reports"
LOGS = "logs"
LOG_FILE = "app.log"


def is_project_folder() -> bool:
    """Whether the current folder has its own `.env` or `.env.local`."""
    return any(Path(name).is_file() for name in PROJECT_MARKERS)


def user_config_dir() -> Path:
    """The per-user folder for the key file (`.env.local`)."""
    import platformdirs

    return platformdirs.user_config_path(APP_NAME, appauthor=False)


def user_data_dir() -> Path:
    """The per-user folder that holds `reports/`."""
    import platformdirs

    return platformdirs.user_data_path(APP_NAME, appauthor=False)


def user_log_dir() -> Path:
    """The per-user folder for `app.log`."""
    import platformdirs

    return platformdirs.user_log_path(APP_NAME, appauthor=False)


def data_home(data_dir: str = "") -> Path:
    """The folder `reports/` lives in: DATA_DIR, the project folder, or the per-user one."""
    if data_dir:
        return Path(data_dir).expanduser()
    return Path() if is_project_folder() else user_data_dir()


def reports_dir(data_dir: str = "") -> Path:
    """Where reports, score history and the other ledgers go by default."""
    return data_home(data_dir) / REPORTS


def log_file(data_dir: str = "") -> Path:
    """The default log file: `logs/app.log` under DATA_DIR or the project folder,
    else in the per-user log folder."""
    if data_dir or is_project_folder():
        return data_home(data_dir) / LOGS / LOG_FILE
    return user_log_dir() / LOG_FILE
