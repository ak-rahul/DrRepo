"""Cooperative cancellation of one run, seen from every thread the run starts.

An interface passes a `threading.Event` to `AnalysisService.analyze` (`cancel=`);
`Workflow.run` makes it the run's event with `scope`, and the pipeline starts its
threads with `submit`/`spawn`, which copy the context, so every collector,
category and investigation thread sees the same event. Long waits check it:

- `recon/limits.run_capped` kills a scanner's process tree within a second;
- `recon/files.iter_repo_files` stops a file walk at the next file;
- an investigation stops its agent loop at the next model or tool call;
- a retry backoff (`sleep`) wakes up at once.

Each raises `RunCancelled`, a BaseException, so the pipeline's degrade-don't-crash
`except Exception` handlers let it through, and `Workflow.run`'s `finally` still
removes the clone. A run without an event (scripts, the CLI) is never cancelled.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, Future
from contextvars import ContextVar, copy_context
from typing import Any, TypeVar

from drrepo.errors import RunCancelled

T = TypeVar("T")

_event: ContextVar[threading.Event | None] = ContextVar("drrepo_cancel", default=None)


@contextlib.contextmanager
def scope(event: threading.Event | None) -> Iterator[None]:
    """Make `event` the cancel signal of everything this thread runs inside the block."""
    token = _event.set(event)
    try:
        yield
    finally:
        _event.reset(token)


def current() -> threading.Event | None:
    return _event.get()


def cancelled() -> bool:
    event = _event.get()
    return event is not None and event.is_set()


def check() -> None:
    """Raise `RunCancelled` if this run was cancelled."""
    if cancelled():
        raise RunCancelled


def sleep(seconds: float) -> None:
    """`time.sleep`, cut short (with `RunCancelled`) when the run is cancelled."""
    event = _event.get()
    if event is None:
        time.sleep(seconds)
    elif event.wait(seconds):
        raise RunCancelled


def submit(pool: Executor, func: Callable[..., T], *args: Any) -> Future[T]:
    """`pool.submit(func, *args)` in a copy of this thread's context."""
    return pool.submit(copy_context().run, func, *args)


def spawn(target: Callable[[], None], *, name: str) -> threading.Thread:
    """A started daemon thread running `target` in a copy of this thread's context."""
    context = copy_context()
    thread = threading.Thread(target=lambda: context.run(target), daemon=True, name=name)
    thread.start()
    return thread
