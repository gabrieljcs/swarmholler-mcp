"""Cooperative cancellation and progress helpers for background jobs.

A job worker installs a thread-local :class:`JobContext` on its own thread.
Download code can then call :func:`check_cancelled` and
:func:`report_progress` without knowing which job it belongs to.  Outside a
job context both calls are harmless no-ops, so synchronous CLI usage and the
existing tests that patch ``subprocess.run`` are unaffected.

Cooperative code is expected to raise :class:`JobCancelled` by calling
``check_cancelled()`` at safe checkpoints.  :func:`run_cancellable` runs one
child process while watching the job's cancellation event; when the job is
cancelled it terminates (and, if needed, kills) the child before raising
``JobCancelled``.  Callers decide whether a partial output needs removing.
"""

from __future__ import annotations

import math
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

__all__ = [
    "JobCancelled",
    "JobContext",
    "cancellation_event",
    "check_cancelled",
    "current_context",
    "is_cancelled",
    "job_context",
    "report_progress",
    "run_cancellable",
]

CANCEL_MESSAGE = "The download was cancelled."
MAX_MESSAGE_LENGTH = 300
_POLL_INTERVAL = 0.05
_TERMINATE_GRACE = 1.0


class JobCancelled(Exception):
    """The current job was cancelled and should stop as soon as possible."""


class JobContext:
    """Per-thread cancellation/progress plumbing installed by a job worker."""

    __slots__ = ("job_id", "cancel_event", "on_progress")

    def __init__(
        self,
        cancel_event: threading.Event,
        *,
        job_id: str = "",
        on_progress: Callable[[str, float | None], None] | None = None,
    ) -> None:
        self.job_id = job_id
        self.cancel_event = cancel_event
        self.on_progress = on_progress

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()


_local = threading.local()


def current_context() -> JobContext | None:
    """Return the job context installed on this thread, if any."""
    return getattr(_local, "context", None)


def cancellation_event() -> threading.Event | None:
    """Return this thread's job cancellation event, or ``None`` outside a job."""
    context = current_context()
    return context.cancel_event if context is not None else None


def is_cancelled() -> bool:
    """Return True when the current job's cancellation has been requested."""
    event = cancellation_event()
    return event is not None and event.is_set()


def check_cancelled() -> None:
    """Raise :class:`JobCancelled` when the current job has been cancelled."""
    if is_cancelled():
        raise JobCancelled(CANCEL_MESSAGE)


@contextmanager
def job_context(
    cancel_event: threading.Event,
    *,
    job_id: str = "",
    on_progress: Callable[[str, float | None], None] | None = None,
) -> Iterator[JobContext]:
    """Install a job context on the current thread for the ``with`` block.

    The previous context (if any) is restored on exit, so nested use and tests
    cannot leak state between jobs.  ``download_jobs._worker`` owns the normal
    lifecycle; service code should not need to call this directly.
    """
    context = JobContext(cancel_event, job_id=job_id, on_progress=on_progress)
    previous = getattr(_local, "context", None)
    _local.context = context
    try:
        yield context
    finally:
        if previous is None:
            try:
                del _local.context
            except AttributeError:
                pass
        else:
            _local.context = previous


def _clean_message(message: Any) -> str:
    text = " ".join(str(message if message is not None else "").replace("\x1b", "").split())
    return text[:MAX_MESSAGE_LENGTH]


def _clean_percent(percent: Any) -> float:
    try:
        value = float(percent)
    except (TypeError, ValueError) as exc:
        raise ValueError("progress percent must be a number from 0 to 100") from exc
    if math.isnan(value):
        raise ValueError("progress percent must be a number from 0 to 100")
    return min(100.0, max(0.0, value))


def report_progress(message: Any, percent: float | None = None) -> bool:
    """Record progress for the current job and return whether it was stored.

    Outside a job this is a no-op returning ``False``.  ``message`` is
    normalised to a single safe line (truncated to 300 characters).  When
    ``percent`` is given it is clamped to ``0..100``; ``None`` leaves the
    previously reported percent unchanged so callers can report status text
    without discarding a known percentage.
    """
    context = current_context()
    if context is None:
        return False
    text = _clean_message(message)
    value = _clean_percent(percent) if percent is not None else None
    if context.on_progress is not None:
        context.on_progress(text, value)
    return True


def _stop_process(proc: Any) -> None:
    """Terminate a child, escalating to kill, and reap it. Never raises.

    ``Popen.terminate()`` is a no-op for a child that already exited, so this
    is safe to call on every error path without first polling.
    """
    try:
        proc.terminate()
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.communicate(timeout=_TERMINATE_GRACE)
        return
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass
    try:
        proc.kill()
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.communicate(timeout=5)
        return
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass
    try:
        proc.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass


def run_cancellable(
    args: Sequence[str],
    *,
    timeout: float | None = None,
    check: bool = False,
    capture_output: bool = False,
    cancel_event: threading.Event | None = None,
) -> subprocess.CompletedProcess:
    """Run ``args`` like the relevant subset of :func:`subprocess.run`.

    When no job context (and no explicit ``cancel_event``) is active this
    simply calls ``subprocess.run`` with exactly the options requested; that
    keeps the historical code path and tests that mock ``subprocess.run``.

    Inside a job a ``Popen`` is polled against the cancellation event.  On
    cancellation the child is terminated, then killed after a short grace
    period, and :class:`JobCancelled` is raised.  ``timeout`` escalates to
    :class:`subprocess.TimeoutExpired` and ``check=True`` raises
    :class:`subprocess.CalledProcessError`, matching ``subprocess.run``.
    """
    event = cancel_event if cancel_event is not None else cancellation_event()
    if event is None:
        kwargs: dict[str, Any] = {"timeout": timeout}
        if check:
            kwargs["check"] = True
        if capture_output:
            kwargs["capture_output"] = True
        return subprocess.run(args, **kwargs)

    if event.is_set():
        raise JobCancelled(CANCEL_MESSAGE)
    command = [str(arg) for arg in args]
    if not command:
        raise ValueError("run_cancellable requires a command")
    if capture_output:
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    else:
        proc = subprocess.Popen(command)
    deadline = None if timeout is None else time.monotonic() + timeout
    try:
        while True:
            if event.is_set():
                raise JobCancelled(CANCEL_MESSAGE)
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            wait_for = (
                _POLL_INTERVAL
                if remaining is None
                else max(0.0, min(_POLL_INTERVAL, remaining))
            )
            try:
                stdout, stderr = proc.communicate(timeout=wait_for)
                break
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        _stop_process(proc)
        raise
    result = subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
    if check and result.returncode:
        raise subprocess.CalledProcessError(
            result.returncode, command, output=stdout, stderr=stderr
        )
    return result
