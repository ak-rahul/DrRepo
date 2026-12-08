"""Scanner subprocesses run under prlimit caps on Linux, unchanged elsewhere."""

import pytest

from drrepo.config import Config
from drrepo.recon import limits


def test_caps_are_a_prlimit_prefix(monkeypatch):
    monkeypatch.setattr(limits, "_prlimit", lambda: "/usr/bin/prlimit")
    argv = ["bandit", "-r", "."]
    assert limits.limited(argv, Config()) == [
        "/usr/bin/prlimit",
        f"--fsize={512 * 1024 * 1024}",
        "--",
        *argv,
    ]
    both = limits.limited(argv, Config(scanner_memory_mb=2048, scanner_file_size_mb=64))
    assert both[1:3] == [f"--fsize={64 * 1024 * 1024}", f"--as={2048 * 1024 * 1024}"]
    assert limits.limited(argv, Config(enable_scanner_limits=False)) == argv


def test_without_prlimit_commands_run_unchanged(monkeypatch):
    monkeypatch.setattr(limits, "_prlimit", lambda: None)
    assert limits.limited(["ruff", "check"], Config()) == ["ruff", "check"]


def test_scanners_are_launched_through_the_wrapper(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from drrepo.recon import scanners

    seen = []
    monkeypatch.setattr(limits, "_prlimit", lambda: "/usr/bin/prlimit")
    monkeypatch.setattr(scanners, "find_executable", lambda _t: "/bin/ruff")
    monkeypatch.setattr(
        scanners,
        "run_capped",
        lambda argv, **_k: seen.append(argv) or SimpleNamespace(stdout="[]", returncode=0),
    )
    scanners.run_ruff(tmp_path, config=Config(scanner_file_size_mb=1))
    assert seen[0][:3] == ["/usr/bin/prlimit", f"--fsize={1024 * 1024}", "--"]


def test_a_timeout_kills_the_whole_process_tree(tmp_path):
    """semgrep-core outliving semgrep is the case: the grandchild must die too."""
    import subprocess
    import sys
    import time

    started, survived = tmp_path / "started", tmp_path / "survived"
    child = (
        "import pathlib, time; "
        f"pathlib.Path({str(started)!r}).write_text('x'); "
        "time.sleep(5); "
        f"pathlib.Path({str(survived)!r}).write_text('x')"
    )
    parent = (
        f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); "
        "time.sleep(60)"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        limits.run_capped([sys.executable, "-c", parent], cwd=tmp_path, timeout=2.5)
    time.sleep(4)
    assert started.exists() and not survived.exists()
