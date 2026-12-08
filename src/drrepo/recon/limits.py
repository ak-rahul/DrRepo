"""Resource limits for the subprocesses that parse hostile input (scanners, `git log`).

Every scanner already runs with a wall-clock timeout. On Linux, `prlimit`
(util-linux, in the Docker image) also caps each process:

- **file size** (`SCANNER_FILE_SIZE_MB`, default 512): a scanner can't fill the
  disk, whatever the repository makes it write;
- **address space** (`SCANNER_MEMORY_MB`, default 0 = off): opt-in, because
  some tools reserve far more virtual memory than they use (hadolint's GHC
  runtime reserves a terabyte) and fail under a low cap.

Limits are applied by prefixing the command, not with `preexec_fn`, which is
unsafe in a threaded program like the collector fan-out. Where `prlimit` is
missing (macOS, Windows) commands run unchanged.

`run_capped` runs such a command in its own process group and, on a timeout,
kills the whole group: semgrep's `semgrep-core` child would otherwise outlive
its parent, keep burning CPU and, on Windows, keep the clone locked.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from drrepo.config import Config


@lru_cache(maxsize=1)
def _prlimit() -> str | None:
    return shutil.which("prlimit") if sys.platform.startswith("linux") else None


def limited(argv: list[str], config: Config) -> list[str]:
    """`argv` wrapped in `prlimit` with the configured caps, or unchanged."""
    if not config.enable_scanner_limits:
        return argv
    prlimit = _prlimit()
    if prlimit is None:
        return argv
    caps = []
    if config.scanner_file_size_mb > 0:
        caps.append(f"--fsize={config.scanner_file_size_mb * 1024 * 1024}")
    if config.scanner_memory_mb > 0:
        caps.append(f"--as={config.scanner_memory_mb * 1024 * 1024}")
    return [prlimit, *caps, "--", *argv] if caps else argv


def run_capped(
    argv: list[str],
    *,
    cwd: Path | str | None,
    timeout: float,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """`subprocess.run(argv, ...)` for a scanner: text output captured, no stdin,
    non-zero exits returned. On a timeout the whole process tree is killed before
    `subprocess.TimeoutExpired` is raised."""
    if sys.platform == "win32":
        group: dict[str, object] = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        group = {"start_new_session": True}
    with subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **group,  # type: ignore[call-overload]
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(process)
            process.communicate()
            raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def kill_tree(process: subprocess.Popen[str]) -> None:
    """Kill `process` and everything it started (it leads its own process group)."""
    if sys.platform == "win32":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                capture_output=True,
                timeout=10,
                check=False,
            )
    else:
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        process.kill()
