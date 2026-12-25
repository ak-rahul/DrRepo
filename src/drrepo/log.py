"""Logging for DrRepo.

Importing this module has no side effects beyond creating the named logger:
no directories are created and no handlers are attached. Entrypoints (CLI,
terminal UI) call `configure_logging()` once with the configured
level and format. Library code just does `from drrepo.log import logger`.

`LOG_FORMAT=json` writes one JSON object per line (`timestamp`, `level`,
`logger`, `message`, plus `exception` when there is one), for log shippers.

Every handler DrRepo attaches, and the DrRepo logger itself, carries a
`SecretFilter`: a record's message, exception and stack text lose every key
registered with `register_secrets` (the configured API keys and GitHub token)
and every value the secret scanner recognizes, before any handler writes it.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

LOGGER_NAME = "drrepo"
_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_ROOT_MARK = "_drrepo_root_handler"

logger = logging.getLogger(LOGGER_NAME)
# No handler until an entrypoint calls `configure_logging()`. Until then Python's
# last-resort handler prints WARNING and above to stderr, which is what library
# use wants; records never reach the root logger, so they aren't printed twice.
logger.propagate = False

REDACTED = "[REDACTED]"
# Shorter values are too likely to occur in ordinary text to replace safely.
_MIN_SECRET_LENGTH = 8


class _SecretSet:
    """The registered values, longest first; replaced whole under a lock, so a
    reader on another thread always sees a complete tuple."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.values: tuple[str, ...] = ()

    def __contains__(self, value: object) -> bool:
        return value in self.values

    def add(self, values: Iterable[str]) -> None:
        new = {v for v in values if v and len(v) >= _MIN_SECRET_LENGTH}
        with self._lock:
            if not new <= set(self.values):
                merged = new | set(self.values)
                self.values = tuple(sorted(merged, key=len, reverse=True))


_secrets = _SecretSet()


def register_secrets(values: Iterable[str]) -> None:
    """Scrub each of `values` from every log record from now on (empty and short
    ones are ignored). Registered values are kept for the life of the process."""
    _secrets.add(values)


def scrub(text: str) -> str:
    """`text` without any registered secret or scanner-recognized key."""
    if not text:
        return text
    for value in _secrets.values:  # longest first: a key containing another goes whole
        if value in text:
            text = text.replace(value, REDACTED)
    from drrepo.recon.secrets import redact_secrets  # here: keeps this module a leaf

    return redact_secrets(text)


class SecretFilter(logging.Filter):
    """Scrub secrets from a record in place; never drops one.

    The message is formatted (and its args cleared) so a key passed as an argument
    is caught, and the exception text is formatted here and stored in `exc_text`,
    which the formatters use instead of formatting `exc_info` again.
    """

    _formatter = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a bad format string: let the handler report it as usual
            return True
        record.msg = scrub(message)
        record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = self._formatter.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = scrub(record.exc_text)
        if record.stack_info:
            record.stack_info = scrub(record.stack_info)
        return True


_SECRET_FILTER = SecretFilter()
# On the logger too, so DrRepo's own records are scrubbed before Python's
# last-resort handler prints them (library use, no `configure_logging()`).
logger.addFilter(_SECRET_FILTER)


class JsonFormatter(logging.Formatter):
    """One JSON object per record, so log pipelines can parse fields instead of text."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "thread": record.threadName,
        }
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            entry["exception"] = record.exc_text
        return json.dumps(entry, ensure_ascii=False)


def _level(name: str | None, default: int = logging.INFO) -> int:
    value = logging.getLevelName((name or "").upper())
    return value if isinstance(value, int) else default


def configure_logging(
    level: str = "INFO",
    log_file: str | Path | None = "logs/app.log",
    console_level: str | None = None,
    fmt: str = "text",
    console: bool = True,
) -> None:
    """Attach a stderr console handler (and optionally a file handler) to the DrRepo logger.

    `level` applies to the file; `console_level` (default: same as `level`) lets
    the CLI keep the terminal quiet while still logging everything to disk. Safe
    to call repeatedly: handlers are replaced, never duplicated. Console output
    goes to stderr, which keeps stdout clean for `--json` output. `console=False`
    attaches no console handler, for the terminal UI, where stray stderr lines
    would tear the screen.
    """
    numeric_level = _level(level)
    numeric_console = _level(console_level, numeric_level) if console_level else numeric_level

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter: logging.Formatter = (
        JsonFormatter() if fmt == "json" else logging.Formatter(_FORMAT, datefmt=_DATE_FORMAT)
    )

    if console:
        stream = logging.StreamHandler()  # stderr
        stream.setLevel(numeric_console)
        stream.setFormatter(formatter)
        stream.addFilter(_SECRET_FILTER)
        logger.addHandler(stream)
    else:
        # Without any handler, Python's last-resort handler prints warnings to stderr.
        logger.addHandler(logging.NullHandler())

    if log_file:
        path = Path(log_file)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.FileHandler(path, encoding="utf-8")
        except OSError as e:
            logger.warning(f"Could not open log file {path}: {e}; logging to console only")
        else:
            file_handler.setFormatter(formatter)
            file_handler.setLevel(numeric_level)
            file_handler.addFilter(_SECRET_FILTER)
            logger.addHandler(file_handler)

    logger.setLevel(min(numeric_level, numeric_console))
    _configure_root(formatter, console)


def _configure_root(formatter: logging.Formatter, console: bool = True) -> None:
    """Give the root logger a WARNING-level stderr handler of DrRepo's own.

    Third-party warnings then print in DrRepo's format, and a library that calls
    `logging.basicConfig` itself (some SDKs do, at INFO) finds the root configured
    and leaves it alone, so the CLI's log level holds. Without `console` the
    handler discards, for the same reason.
    """
    root = logging.getLogger()
    for old in [h for h in root.handlers if getattr(h, _ROOT_MARK, False)]:
        root.removeHandler(old)
        old.close()
    handler: logging.Handler = logging.StreamHandler() if console else logging.NullHandler()
    handler.setLevel(logging.WARNING)
    handler.setFormatter(formatter)
    # Third-party records (httpx, SDKs) reach only this handler: it scrubs them.
    handler.addFilter(_SECRET_FILTER)
    setattr(handler, _ROOT_MARK, True)
    root.addHandler(handler)
