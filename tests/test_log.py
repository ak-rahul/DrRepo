import json
import logging

from drrepo.log import configure_logging, logger


class TestLogging:
    def test_configure_is_idempotent_and_honors_levels(self, tmp_path):
        log_file = tmp_path / "logs" / "app.log"
        configure_logging("DEBUG", log_file=log_file, console_level="WARNING")
        configure_logging("DEBUG", log_file=log_file, console_level="WARNING")
        try:
            assert len(logger.handlers) == 2
            console, file_handler = logger.handlers
            assert console.level == logging.WARNING
            assert file_handler.level == logging.DEBUG
            logger.debug("hello file")
            file_handler.flush()
            assert "hello file" in log_file.read_text(encoding="utf-8")
        finally:
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()

    def test_unknown_level_defaults_to_info(self):
        configure_logging("NOPE", log_file=None)
        try:
            assert logger.level == logging.INFO
        finally:
            for handler in list(logger.handlers):
                logger.removeHandler(handler)


def test_a_library_basic_config_cannot_take_over_the_console():
    """Some SDKs call basicConfig(level=INFO) with a handler of their own; after
    configure_logging() that must be a no-op."""
    root = logging.getLogger()
    before = list(root.handlers)
    configure_logging("INFO", log_file=None)
    configure_logging("INFO", log_file=None)
    try:
        ours = [h for h in root.handlers if h not in before]
        assert len(ours) == 1 and ours[0].level == logging.WARNING
        intruder = logging.NullHandler()
        logging.basicConfig(level=logging.INFO, handlers=[intruder])
        assert intruder not in root.handlers
    finally:
        for handler in [h for h in root.handlers if h not in before]:
            root.removeHandler(handler)
        for handler in list(logger.handlers):
            logger.removeHandler(handler)


def test_json_log_lines():
    from drrepo.log import JsonFormatter

    record = logging.LogRecord(
        "drrepo", logging.WARNING, __file__, 1, "clone %s failed", ("x",), None
    )
    entry = json.loads(JsonFormatter().format(record))
    assert entry["level"] == "WARNING" and entry["message"] == "clone x failed"
    assert entry["logger"] == "drrepo" and entry["timestamp"].endswith("+00:00")


def test_importing_drrepo_attaches_no_handler():
    """Handlers attach only in configure_logging() (no import-time side effects)."""
    import subprocess
    import sys

    probe = (
        "import drrepo, drrepo.log, drrepo.pipeline, drrepo.version; "
        "print(len(drrepo.log.logger.handlers), drrepo.version.__version__ != '')"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    ).stdout.split()
    assert out == ["0", "True"]


def test_package_init_files_hold_only_a_docstring():
    import ast
    from pathlib import Path

    import drrepo

    root = Path(drrepo.__file__).parent
    for init in root.rglob("__init__.py"):
        body = ast.parse(init.read_text(encoding="utf-8")).body
        extra = [n for n in body[1:] if not isinstance(n, ast.ImportFrom | ast.FunctionDef)]
        assert isinstance(body[0], ast.Expr) and not extra, init


def test_console_off_writes_nothing_to_stderr(capsys):
    """The terminal UI logs with console=False: a stray stderr line would tear its
    screen, including through Python's last-resort handler when nothing else is set."""
    root = logging.getLogger()
    before = list(root.handlers)
    configure_logging("INFO", log_file=None, console=False)
    try:
        logger.warning("drrepo warning")
        logging.getLogger("some.library").warning("library warning")
        assert capsys.readouterr().err == ""
        assert not any(isinstance(h, logging.StreamHandler) for h in logger.handlers)
    finally:
        for handler in [h for h in root.handlers if h not in before]:
            root.removeHandler(handler)
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
