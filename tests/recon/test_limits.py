"""Scanner subprocesses run under prlimit caps on Linux, unchanged elsewhere."""

import dataclasses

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


def test_scanner_env_keeps_what_tools_need_and_drops_secrets():
    base = {
        "PATH": "/usr/bin",
        "HOME": "/home/u",
        "LC_ALL": "C.UTF-8",
        "SEMGREP_SEND_METRICS": "off",
        "SEMGREP_APP_TOKEN": "s3",
        "GROQ_API_KEY": "gsk_x",
        "GH_TOKEN": "ghp_x",
        "OPENAI_API_KEY": "sk-x",
        "HTTPS_PROXY": "http://proxy:3128",
    }
    env = limits.scanner_env(base)
    assert env == {
        "PATH": "/usr/bin",
        "HOME": "/home/u",
        "LC_ALL": "C.UTF-8",
        "SEMGREP_SEND_METRICS": "off",
        "HTTPS_PROXY": "http://proxy:3128",
    }


def test_scanners_and_git_never_see_api_keys(monkeypatch, tmp_path):
    """The key `Config.from_env` loaded into os.environ must not reach a child."""
    import subprocess
    import sys

    from drrepo.recon.clone import git_env

    monkeypatch.setenv("GROQ_API_KEY", "gsk_leak")
    monkeypatch.setenv("GH_TOKEN", "ghp_leak")
    assert "GROQ_API_KEY" not in git_env() and "GH_TOKEN" not in git_env()
    assert git_env()["GIT_TERMINAL_PROMPT"] == "0"
    proc = limits.run_capped(
        [sys.executable, "-c", "import os; print(os.environ.get('GROQ_API_KEY', 'none'))"],
        cwd=tmp_path,
        timeout=30,
    )
    assert proc.stdout.strip() == "none"
    assert isinstance(proc, subprocess.CompletedProcess)


CONTAINER = Config(scanner_isolation="container", scanner_memory_mb=1024)


@pytest.fixture
def docker(monkeypatch):
    """A container runtime that is "present" without Docker on the test host."""
    monkeypatch.setattr(limits, "container_runtime", lambda runtime, image: f"/usr/bin/{runtime}")


def test_container_command_is_locked_down(docker, tmp_path):
    root = tmp_path / "clone"
    (root / "pkg").mkdir(parents=True)
    command = limits.sandboxed(
        ["/venv/bin/ruff", "check", ".", str(root / "pkg")], CONTAINER, root=root, cwd=root
    )
    argv = command.argv
    assert argv[:3] == ["/usr/bin/docker", "run", "--rm"]
    for flag, value in [
        ("--network", "none"),
        ("--user", limits.CONTAINER_USER),
        ("--cap-drop", "ALL"),
        ("--security-opt", "no-new-privileges"),
        ("--memory", "1024m"),
        ("-v", f"{root.resolve()}:{limits.CONTAINER_ROOT}:ro"),
        ("-w", limits.CONTAINER_ROOT),
        ("--entrypoint", "ruff"),
    ]:
        assert argv[argv.index(flag) + 1] == value, flag
    assert "--read-only" in argv
    image = argv.index(CONTAINER.scanner_image)
    assert argv[image + 1 :] == ["check", ".", f"{limits.CONTAINER_ROOT}/pkg"]
    assert command.cwd is None and command.container == argv[argv.index("--name") + 1]
    # Nothing from the host environment goes into the container.
    assert not any(a.startswith("-e") and "KEY" in a for a in argv)
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-e"] == [
        f"HOME={limits.CONTAINER_TMP}",
        f"XDG_CACHE_HOME={limits.CONTAINER_TMP}/.cache",
    ]


def test_only_network_tools_get_a_network(docker, tmp_path):
    semgrep = limits.sandboxed(["semgrep", "scan"], CONTAINER, root=tmp_path, cwd=tmp_path).argv
    assert semgrep[semgrep.index("--network") + 1] == "bridge"
    offline = dataclasses.replace(CONTAINER, scanner_network_tools=())
    semgrep = limits.sandboxed(["semgrep", "scan"], offline, root=tmp_path, cwd=tmp_path).argv
    assert semgrep[semgrep.index("--network") + 1] == "none"


def test_a_working_directory_outside_the_clone_is_the_container_tmp(docker, tmp_path):
    root, neutral = tmp_path / "clone", tmp_path / "neutral"
    root.mkdir()
    neutral.mkdir()
    argv = limits.sandboxed(["hadolint", "x"], CONTAINER, root=root, cwd=neutral).argv
    assert argv[argv.index("-w") + 1] == limits.CONTAINER_TMP


def test_process_mode_is_prlimit_and_the_scrubbed_env(monkeypatch, tmp_path):
    monkeypatch.setattr(limits, "_prlimit", lambda: None)
    monkeypatch.setenv("GROQ_API_KEY", "gsk")
    command = limits.sandboxed(["ruff", "check"], Config(), root=tmp_path, cwd=tmp_path)
    assert command.argv == ["ruff", "check"] and command.cwd == tmp_path
    assert "GROQ_API_KEY" not in command.env and command.container is None
    command.cleanup()  # a no-op without a container


def test_container_mode_fails_closed_without_a_runtime(monkeypatch, tmp_path):
    from drrepo.recon import scanners

    limits.container_runtime.cache_clear()
    monkeypatch.setattr(limits.shutil, "which", lambda _name: None)
    with pytest.raises(limits.SandboxUnavailable, match="docker not on PATH"):
        limits.sandboxed(["ruff"], CONTAINER, root=tmp_path, cwd=tmp_path)
    ran = []
    monkeypatch.setattr(scanners, "run_capped", lambda *a, **k: ran.append(a))
    result = scanners.run_ruff(tmp_path, config=CONTAINER)
    assert not result.available and "container runtime unavailable" in (result.reason or "")
    assert ran == []  # never falls back to running on the host
    limits.container_runtime.cache_clear()


def test_container_mode_fails_closed_without_the_image(monkeypatch):
    from types import SimpleNamespace

    limits.container_runtime.cache_clear()
    monkeypatch.setattr(limits.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        limits.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stderr="Error: No such image: drrepo\n"),
    )
    with pytest.raises(limits.SandboxUnavailable, match="No such image"):
        limits.container_runtime("docker", "drrepo:latest")
    limits.container_runtime.cache_clear()


def test_a_timed_out_container_is_removed(monkeypatch, docker, tmp_path):
    import subprocess

    from drrepo.recon import scanners

    removed = []

    def timeout(argv, *, cwd, timeout, env, cleanup):
        cleanup()
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(scanners, "run_capped", timeout)
    monkeypatch.setattr(limits.subprocess, "run", lambda argv, **_k: removed.append(argv))
    result = scanners.run_ruff(tmp_path, config=CONTAINER)
    assert "timed out" in (result.reason or "")
    assert removed and removed[0][1:3] == ["rm", "-f"]
    assert removed[0][3].startswith("drrepo-scan-")


def test_container_paths_map_back_to_repo_relative(tmp_path):
    from drrepo.recon.files import relative_posix

    assert relative_posix(f"{limits.CONTAINER_ROOT}/src/app.py", tmp_path) == "src/app.py"
    assert relative_posix(tmp_path / "a.py", tmp_path) == "a.py"


def test_run_capped_calls_cleanup_on_timeout(tmp_path):
    import subprocess
    import sys

    cleaned = []
    with pytest.raises(subprocess.TimeoutExpired):
        limits.run_capped(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=tmp_path,
            timeout=1,
            cleanup=lambda: cleaned.append(True),
        )
    assert cleaned == [True]


def test_run_capped_stops_a_process_that_goes_over_its_limit(tmp_path):
    import subprocess
    import sys
    import time

    checks = []

    def over_limit():
        checks.append(True)
        return len(checks) >= 2

    started = time.monotonic()
    with pytest.raises(limits.OverLimit):
        limits.run_capped(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=tmp_path,
            timeout=30,
            over_limit=over_limit,
            check_every=0.1,
        )
    assert time.monotonic() - started < 10 and len(checks) == 2
    done = limits.run_capped(
        [sys.executable, "-c", "print('ok')"], cwd=tmp_path, timeout=30, over_limit=lambda: False
    )
    assert done.returncode == 0 and done.stdout.strip() == "ok"
    assert issubclass(limits.OverLimit, subprocess.SubprocessError)


def test_run_capped_kills_the_scanner_when_the_run_is_cancelled(tmp_path):
    import sys
    import threading
    import time

    from drrepo import cancellation
    from drrepo.errors import RunCancelled

    event = threading.Event()
    threading.Timer(0.3, event.set).start()
    cleaned = []
    started = time.monotonic()
    with cancellation.scope(event), pytest.raises(RunCancelled):
        limits.run_capped(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=tmp_path,
            timeout=30,
            cleanup=lambda: cleaned.append(True),
            check_every=0.1,
        )
    assert time.monotonic() - started < 10 and cleaned == [True]
    with cancellation.scope(event), pytest.raises(RunCancelled):  # never starts once cancelled
        limits.run_capped([sys.executable, "-c", "pass"], cwd=tmp_path, timeout=30)
