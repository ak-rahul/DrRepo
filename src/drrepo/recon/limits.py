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

With `SCANNER_ISOLATION=container`, `sandboxed` runs each command in a
throwaway container instead: no network (except the tools in
`SCANNER_NETWORK_TOOLS`, for semgrep's rule downloads), the clone mounted
read-only at `CONTAINER_ROOT`, a read-only root file system with a size-capped
`/tmp`, an unprivileged user, no capabilities, a process cap, and none of the
host's environment. It fails closed: a missing runtime or image raises
`SandboxUnavailable` (an `OSError`, so collectors report the scanner as
skipped), never a silent fallback to running on the host.

`scanner_env` is the environment those processes get: an allow-list of what
tools need to start (PATH, home and temp folders, locale, proxies), never the
API keys and tokens `Config.from_env` loaded into `os.environ`. A scanner or a
git hook that a hostile repository manages to influence has nothing to steal.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from drrepo import cancellation
from drrepo.config import Config
from drrepo.errors import RunCancelled
from drrepo.log import logger

# Where container mode mounts the clone; scanners report paths under it.
CONTAINER_ROOT = "/repo"
# The container's own size-capped tmpfs (not a host path); also its HOME.
CONTAINER_TMP = "/tmp"  # noqa: S108  # nosec B108
CONTAINER_USER = "65534:65534"  # nobody
CONTAINER_PIDS_LIMIT = 256
DEFAULT_TMPFS_MB = 512
# What the container runtime's own CLI needs to reach its daemon.
_RUNTIME_ENV = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_CERT_PATH",
    "DOCKER_TLS_VERIFY",
    "CONTAINER_HOST",
    "XDG_RUNTIME_DIR",
)


# Variables a scanner or git needs to start and find its caches, on any OS.
_SAFE_ENV = frozenset(
    {
        "PATH",
        "PATHEXT",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LANGUAGE",
        "TZ",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        # semgrep downloads its rulesets; behind a proxy it needs these.
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
    }
)
_SAFE_PREFIXES = ("LC_", "SEMGREP_")
# A prefixed variable is still dropped when its name says it holds a secret.
_SECRET_MARKERS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH")


def _passes(name: str) -> bool:
    upper = name.upper()
    if upper in _SAFE_ENV:
        return True
    return upper.startswith(_SAFE_PREFIXES) and not any(m in upper for m in _SECRET_MARKERS)


def scanner_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The allow-listed part of `base` (default `os.environ`) for a scanner or git."""
    source = os.environ if base is None else base
    return {name: value for name, value in source.items() if _passes(name)}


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


class OverLimit(subprocess.SubprocessError):
    """`run_capped`'s `over_limit` check fired: the process tree was killed."""


class SandboxUnavailable(OSError):
    """Container isolation is on, but the runtime or the image is missing."""


@dataclass(frozen=True)
class Command:
    """A command ready to run: the argv, where, with which environment, and the
    container to remove if it has to be killed."""

    argv: list[str]
    cwd: Path | None
    env: dict[str, str]
    container: str | None = None
    runtime: str | None = None

    def cleanup(self) -> None:
        """Remove the container: killing the runtime's CLI leaves it running."""
        if self.container is None or self.runtime is None:
            return
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [self.runtime, "rm", "-f", self.container],
                capture_output=True,
                timeout=30,
                env=self.env,
                stdin=subprocess.DEVNULL,
                check=False,
            )


def _runtime_env() -> dict[str, str]:
    env = scanner_env()
    env.update({name: os.environ[name] for name in _RUNTIME_ENV if name in os.environ})
    return env


@lru_cache(maxsize=8)
def container_runtime(runtime: str, image: str) -> str:
    """The runtime's path once it and `image` are confirmed present (cached).

    Raises:
        SandboxUnavailable: no runtime on PATH, daemon unreachable, or no image.
    """
    path = shutil.which(runtime)
    if path is None:
        raise SandboxUnavailable(f"container runtime unavailable: {runtime} not on PATH")
    try:
        probe = subprocess.run(
            [path, "image", "inspect", "--format", "{{.Id}}", image],
            capture_output=True,
            text=True,
            timeout=30,
            env=_runtime_env(),
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SandboxUnavailable(f"container runtime unavailable: {e}") from e
    if probe.returncode != 0:
        reason = (probe.stderr or "").strip().splitlines()[:1]
        raise SandboxUnavailable(
            f"container runtime unavailable: image {image!r} not usable"
            + (f" ({reason[0][:200]})" if reason else "")
        )
    if Path("/.dockerenv").exists():
        logger.warning(
            "SCANNER_ISOLATION=container from inside a container: the Docker socket "
            "this needs gives root on the host"
        )
    return path


def container_path(path: Path | str, root: Path) -> str | None:
    """`path` (a host path) as the container sees it, or None if outside `root`."""
    try:
        rel = Path(path).resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return None
    return CONTAINER_ROOT if rel == "." else f"{CONTAINER_ROOT}/{rel}"


def _map_arg(arg: str, root: Path) -> str:
    if not Path(arg).is_absolute():
        return arg
    mapped = container_path(arg, root)
    return arg if mapped is None else mapped


def sandboxed(argv: list[str], config: Config, *, root: Path | None, cwd: Path | None) -> Command:
    """`argv` prepared under the configured isolation.

    `process`: the `prlimit` prefix (`limited`) and the allow-listed environment.
    `container`: a `docker run` of the tool (named by `argv[0]`'s file name) in
    `SCANNER_IMAGE`, with `root` mounted read-only and host paths in the
    arguments mapped under `CONTAINER_ROOT`.

    Raises:
        SandboxUnavailable: container mode without a usable runtime or image.
    """
    if config.scanner_isolation != "container":
        return Command(limited(argv, config), cwd, scanner_env())
    runtime = container_runtime(config.scanner_container_runtime, config.scanner_image)
    tool = Path(argv[0]).name.removesuffix(".exe")
    name = f"drrepo-scan-{secrets.token_hex(6)}"
    network = "bridge" if tool in config.scanner_network_tools else "none"
    tmpfs_mb = config.scanner_file_size_mb if config.scanner_file_size_mb > 0 else DEFAULT_TMPFS_MB
    run = [
        runtime, "run", "--rm", "--name", name,
        "--network", network,
        "--read-only",
        "--tmpfs", f"{CONTAINER_TMP}:rw,size={tmpfs_mb}m",
        "-e", f"HOME={CONTAINER_TMP}",
        "-e", f"XDG_CACHE_HOME={CONTAINER_TMP}/.cache",
        "--user", CONTAINER_USER,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", str(CONTAINER_PIDS_LIMIT),
    ]  # fmt: skip
    if config.scanner_memory_mb > 0:
        run += ["--memory", f"{config.scanner_memory_mb}m"]
    workdir = CONTAINER_TMP
    if root is not None:
        run += ["-v", f"{root.resolve()}:{CONTAINER_ROOT}:ro"]
        workdir = (
            container_path(cwd, root) if cwd is not None else CONTAINER_ROOT
        ) or CONTAINER_TMP
        argv = [argv[0], *(_map_arg(arg, root) for arg in argv[1:])]
    run += ["-w", workdir, "--entrypoint", tool, config.scanner_image, *argv[1:]]
    return Command(run, None, _runtime_env(), container=name, runtime=runtime)


def new_process_group() -> dict[str, Any]:
    """`Popen` keyword arguments that start the child as a process-group leader,
    so `kill_tree` can stop everything it starts."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def run_capped(
    argv: list[str],
    *,
    cwd: Path | str | None,
    timeout: float,
    env: dict[str, str] | None = None,
    cleanup: Callable[[], None] | None = None,
    over_limit: Callable[[], bool] | None = None,
    check_every: float = 1.0,
) -> subprocess.CompletedProcess[str]:
    """`subprocess.run(argv, ...)` for a scanner: text output captured, no stdin,
    non-zero exits returned, environment `env` or else `scanner_env()`. On a
    timeout the whole process tree is killed, then `cleanup` runs (it removes a
    container), before `subprocess.TimeoutExpired` is raised. `over_limit` is
    called every `check_every` seconds while the process runs; when it returns
    True the tree is killed the same way and `OverLimit` is raised (a clone
    growing past its size cap is stopped, not downloaded in full first). A
    cancelled run (`drrepo.cancellation`) kills the tree the same way within
    `check_every` seconds and raises `RunCancelled`."""
    cancellation.check()
    group = new_process_group()
    with subprocess.Popen(
        argv,
        cwd=cwd,
        env=scanner_env() if env is None else env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **group,
    ) as process:
        deadline = time.monotonic() + timeout
        watched = over_limit is not None or cancellation.current() is not None
        while True:
            left = deadline - time.monotonic()
            wait = min(check_every, left) if watched else left
            try:
                # Retrying communicate() after a timeout loses no output.
                stdout, stderr = process.communicate(timeout=max(0.0, wait))
                break
            except subprocess.TimeoutExpired:
                timed_out = time.monotonic() >= deadline
                stopped = cancellation.cancelled()
                if not (timed_out or stopped or (over_limit is not None and over_limit())):
                    continue
                kill_tree(process)
                process.communicate()
                if cleanup is not None:
                    cleanup()
                if stopped:
                    raise RunCancelled from None
                if timed_out:
                    raise subprocess.TimeoutExpired(argv, timeout) from None
                raise OverLimit(f"{argv[0]} stopped: over its limit") from None
            except BaseException:
                # Ctrl+C or another interrupt: Popen's own exit leaves the child
                # running (it leads its own group, so it got no signal), and it
                # must not outlive the run.
                kill_tree(process)
                if cleanup is not None:
                    cleanup()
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
