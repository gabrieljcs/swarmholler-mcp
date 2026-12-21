"""Persistent, pollable download jobs for the MCP server.

Downloads from a BitTorrent swarm can take minutes, which is longer than an MCP
client should wait for one tool call.  Jobs therefore return a small id
immediately and are executed by daemon threads.  Their state is persisted as
one JSON file per job so ``get_download`` keeps working across server
restarts.  A job that was queued or running when the process stopped is
reported as ``interrupted`` rather than silently restarted; the caller may
reconstruct its ``spec`` and explicitly ``requeue`` it.

Jobs are cancellable.  Cooperative workers poll
:func:`job_control.check_cancelled` (directly or through the cancellable
subprocess helper) and may report progress with
:func:`job_control.report_progress`.  A cancelled job ends in the terminal
``cancelled`` state and is never turned into ``done`` or ``failed``.
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import job_control

ROOT = Path(__file__).resolve().parent
DEFAULT_DOWNLOAD_DIR = ROOT / "downloads"
DEFAULT_STATE_DIR = ROOT / ".swarmholler"
ACTIVE_STATES = {"queued", "running"}
TERMINAL_STATES = {"done", "failed", "interrupted", "cancelled"}
DEFAULT_MAX_RESUME_ATTEMPTS = 3
_JOB_ID = re.compile(r"[a-f0-9]{12}")

# Every field that is part of a job's public record and is persisted.
_PUBLIC_FIELDS = (
    "id",
    "kind",
    "title",
    "state",
    "created_at",
    "updated_at",
    "path",
    "filename",
    "bytes",
    "error",
    "request",
    "result",
    "delivery",
    "spec",
    "resume_attempts",
    "cancel_requested",
    "progress_message",
    "progress_percent",
    "progress_updated_at",
)

_STOPPED_BEFORE_START = "The server stopped before this download started."
_STOPPED_WHILE_RUNNING = (
    "The server stopped before this download finished. "
    "Request it again to retry."
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def failure_message(exc: BaseException) -> str:
    """Turn an exception into one short, user-safe line (never a traceback)."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return "Transfer timed out. Try again later."
    if isinstance(exc, FileExistsError):
        return "The destination file already exists."
    if isinstance(exc, ValueError) and str(exc):
        message = str(exc)
    elif isinstance(exc, OSError) and str(exc):
        message = str(exc)
    else:
        detail = str(exc).strip()
        message = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    message = " ".join(message.replace("\x1b", "").split())
    return message[:500] or "Download failed."


def _normalise_spec(spec: Any) -> dict[str, Any] | None:
    """Validate and deep-copy a job spec so the stored record is JSON-safe."""
    if spec is None:
        return None
    if not isinstance(spec, dict):
        raise TypeError("spec must be a JSON-serializable dict or None")
    try:
        encoded = json.dumps(spec, ensure_ascii=False, allow_nan=False, sort_keys=True)
        return json.loads(encoded)
    except (TypeError, ValueError) as exc:
        raise ValueError("spec must be JSON-serializable") from exc


def _max_attempts(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_attempts must be a non-negative integer") from exc
    if isinstance(value, bool):
        raise ValueError("max_attempts must be a non-negative integer")
    if number < 0:
        raise ValueError("max_attempts must be a non-negative integer")
    return number


def _loaded_record(raw: dict[str, Any]) -> dict[str, Any]:
    """Build a clean public v0.2 record from an on-disk JSON object.

    Missing fields default to their v0.1 equivalents (``spec`` None, zero
    resume attempts, no cancellation, no progress), so old job files stay
    readable.  Unknown/private keys are dropped just like before.
    """
    record = {key: copy.deepcopy(raw.get(key)) for key in _PUBLIC_FIELDS}
    record["id"] = str(raw["id"])
    record["kind"] = record["kind"] if isinstance(record["kind"], str) else ""
    record["title"] = record["title"] if isinstance(record["title"], str) else ""
    record["state"] = record["state"] if isinstance(record["state"], str) else "failed"
    record["created_at"] = (
        record["created_at"] if isinstance(record["created_at"], str) else ""
    )
    record["updated_at"] = (
        record["updated_at"] if isinstance(record["updated_at"], str) else ""
    )
    if not isinstance(record["request"], dict):
        record["request"] = {}
    if not isinstance(record["result"], dict):
        record["result"] = {}
    if not isinstance(record.get("spec"), dict):
        record["spec"] = None
    try:
        attempts = int(record.get("resume_attempts", 0))
    except (TypeError, ValueError):
        attempts = 0
    record["resume_attempts"] = max(0, attempts)
    record["cancel_requested"] = bool(record.get("cancel_requested", False))
    percent = record.get("progress_percent")
    if isinstance(percent, bool) or not isinstance(percent, (int, float)):
        record["progress_percent"] = None
    elif percent != percent or percent in (float("inf"), float("-inf")):
        record["progress_percent"] = None
    else:
        record["progress_percent"] = min(100.0, max(0.0, float(percent)))
    if not isinstance(record.get("progress_message"), str):
        record["progress_message"] = None
    if not isinstance(record.get("progress_updated_at"), str):
        record["progress_updated_at"] = None
    return record


class JobStore:
    """Run downloads in the background and expose their persisted state."""

    def __init__(
        self,
        state_dir: Path | str = DEFAULT_STATE_DIR,
        download_dir: Path | str = DEFAULT_DOWNLOAD_DIR,
        max_workers: int = 2,
    ) -> None:
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.download_dir = Path(download_dir).expanduser().resolve()
        self.jobs_dir = self.state_dir / "jobs"
        self.max_workers = max(1, int(max_workers))
        self._slots = threading.BoundedSemaphore(self.max_workers)
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        # Completion events wake wait(); cancellation events are signalled as
        # soon as cancel() is called, separately, so wait() never returns early
        # while a running job is still winding down.
        self._events: dict[str, threading.Event] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._closed = False
        self._load()

    # -- persistence -----------------------------------------------------
    def _load(self) -> None:
        if not self.jobs_dir.is_dir():
            return
        for path in sorted(self.jobs_dir.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict) or not _JOB_ID.fullmatch(
                str(raw.get("id", ""))
            ):
                continue
            record = _loaded_record(raw)
            if isinstance(raw.get("_key"), str):
                # Keep the idempotency key private and out of the public view.
                record["_key"] = raw["_key"]
            state = record["state"]
            if state in ACTIVE_STATES:
                if record["cancel_requested"]:
                    record["state"] = "cancelled"
                    record["error"] = None
                else:
                    record["state"] = "interrupted"
                    record["error"] = _STOPPED_WHILE_RUNNING
                record["updated_at"] = _now()
                self._jobs[path.stem] = record
                self._save(record)
            elif state == "interrupted" and record["cancel_requested"]:
                # A cancellation that was requested before shutdown is final,
                # never something recovery should offer to resume.
                record["state"] = "cancelled"
                record["error"] = None
                record["updated_at"] = _now()
                self._jobs[path.stem] = record
                self._save(record)
            else:
                self._jobs[path.stem] = record

    def _save(self, record: dict[str, Any]) -> None:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        path = self.jobs_dir / (record["id"] + ".json")
        temporary = self.jobs_dir / (record["id"] + ".json.tmp")
        temporary.write_text(
            json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf8",
        )
        os.replace(temporary, path)

    def _public(self, record: dict[str, Any]) -> dict[str, Any]:
        snapshot = copy.deepcopy(record)
        snapshot.pop("_key", None)
        return snapshot

    def _update(self, job_id: str, **changes: Any) -> dict[str, Any]:
        with self._lock:
            record = self._jobs[job_id]
            record.update(changes)
            record["updated_at"] = _now()
            self._save(record)
            return self._public(record)

    def _record_progress(self, job_id: str, message: str, percent: float | None) -> None:
        """Persist progress reported from inside a job worker."""
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None or record.get("state") != "running":
                return
            record["progress_message"] = message
            if percent is not None:
                record["progress_percent"] = percent
            stamp = _now()
            record["progress_updated_at"] = stamp
            record["updated_at"] = stamp
            self._save(record)

    # -- public API ------------------------------------------------------
    def submit(
        self,
        *,
        kind: str,
        title: str,
        key: str,
        run: Callable[[], Path | str],
        request: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        spec: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Start a job, or return an equivalent active/finished job.

        ``key`` is the idempotency key.  A queued/running job with the same key
        is returned unchanged, as is a completed one whose file is still on
        disk.  Failed, interrupted, and cancelled jobs never block a retry.

        ``spec`` is an optional JSON-serializable dict persisted so a later
        process can reconstruct the job's ``run`` closure and resume it after
        it becomes ``interrupted``.  It is stored deep-copied and never
        executed by the store.
        """
        if not callable(run):
            raise TypeError("run must be callable")
        stored_spec = _normalise_spec(spec)
        with self._lock:
            if self._closed:
                raise RuntimeError("The download job store is closed")
            for existing in self._jobs.values():
                if existing.get("_key") != key:
                    continue
                state = existing.get("state")
                if state in ACTIVE_STATES:
                    return self._public(existing)
                if state == "done" and existing.get("path"):
                    if Path(existing["path"]).is_file():
                        return self._public(existing)
            job_id = secrets.token_hex(6)
            while job_id in self._jobs:
                job_id = secrets.token_hex(6)
            timestamp = _now()
            record: dict[str, Any] = {
                "id": job_id,
                "kind": kind,
                "title": title,
                "state": "queued",
                "created_at": timestamp,
                "updated_at": timestamp,
                "path": None,
                "filename": None,
                "bytes": None,
                "error": None,
                "request": copy.deepcopy(dict(request or {})),
                "result": copy.deepcopy(dict(result or {})),
                "delivery": None,
                "spec": stored_spec,
                "resume_attempts": 0,
                "cancel_requested": False,
                "progress_message": None,
                "progress_percent": None,
                "progress_updated_at": None,
                "_key": key,
            }
            self._jobs[job_id] = record
            self._events[job_id] = threading.Event()
            self._cancel_events[job_id] = threading.Event()
            self._save(record)
            thread = threading.Thread(
                target=self._worker,
                args=(job_id, run),
                name=f"swarmholler-job-{job_id}",
                daemon=True,
            )
            self._threads[job_id] = thread
            thread.start()
            return self._public(record)

    def _worker(self, job_id: str, run: Callable[[], Path | str]) -> None:
        acquired = False
        try:
            # Wait for a worker slot while remaining responsive to cancellation
            # and shutdown: a queued-cancelled job must never call ``run`` and
            # must not keep a slot occupied.
            while True:
                with self._lock:
                    record = self._jobs.get(job_id)
                    if record is None:
                        return
                    if (
                        record["state"] != "queued"
                        or record.get("cancel_requested")
                        or self._closed
                    ):
                        break
                if self._slots.acquire(timeout=0.05):
                    acquired = True
                    break
            if not acquired:
                with self._lock:
                    record = self._jobs.get(job_id)
                    if record is None:
                        return
                    if record["state"] == "queued" and self._closed:
                        self._update(
                            job_id, state="interrupted", error=_STOPPED_BEFORE_START
                        )
                    elif record["state"] == "queued" and record.get(
                        "cancel_requested"
                    ):
                        self._update(
                            job_id,
                            state="cancelled",
                            cancel_requested=True,
                            error=None,
                        )
                    # Otherwise another path (cancel/close) already made it terminal.
                return

            with self._lock:
                record = self._jobs.get(job_id)
                if record is None:
                    return
                if self._closed:
                    if record["state"] == "queued":
                        self._update(
                            job_id, state="interrupted", error=_STOPPED_BEFORE_START
                        )
                    return
                if record["state"] != "queued":
                    return
                if record.get("cancel_requested"):
                    self._update(
                        job_id, state="cancelled", cancel_requested=True, error=None
                    )
                    return
                self._update(job_id, state="running")
                cancel_event = self._cancel_events[job_id]

            cancelled = False
            error: str | None = None
            target: Path | None = None
            size = 0
            try:
                with job_control.job_context(
                    cancel_event,
                    job_id=job_id,
                    on_progress=lambda message, percent: self._record_progress(
                        job_id, message, percent
                    ),
                ):
                    job_control.check_cancelled()
                    raw_target = run()
                    target = Path(raw_target).resolve()
                    job_control.check_cancelled()
                    if not target.is_file():
                        raise FileNotFoundError("Download did not produce a file")
                    size = target.stat().st_size
                    if size == 0:
                        raise ValueError("Download produced an empty file")
            except job_control.JobCancelled:
                cancelled = True
            except (Exception, SystemExit) as exc:
                # Keep job failures visible and never crash the worker thread.
                error = failure_message(exc)

            with self._lock:
                record = self._jobs.get(job_id)
                if record is None:
                    return
                if (
                    cancelled
                    or record.get("cancel_requested")
                    or record.get("state") == "cancelled"
                ):
                    # Cancellation always wins over a racing success or failure.
                    if target is not None:
                        # If cancellation landed after run() published its
                        # verified file but before we recorded done, remove
                        # that just-created file so a retry is not blocked.
                        try:
                            if target.is_relative_to(self.download_dir.resolve()):
                                target.unlink(missing_ok=True)
                        except OSError:
                            pass
                    self._update(
                        job_id,
                        state="cancelled",
                        cancel_requested=True,
                        error=None,
                        path=None,
                        filename=None,
                        bytes=None,
                    )
                elif error is not None:
                    self._update(job_id, state="failed", error=error)
                elif target is None:
                    self._update(
                        job_id,
                        state="failed",
                        error="Download did not produce a file",
                    )
                else:
                    self._update(
                        job_id,
                        state="done",
                        path=str(target),
                        filename=target.name,
                        bytes=size,
                        error=None,
                    )
        finally:
            if acquired:
                self._slots.release()
            event = self._events.get(job_id)
            if event is not None:
                event.set()

    def cancel(self, job_id: str) -> dict[str, Any] | None:
        """Request cancellation of a job and return its public record.

        Queued jobs become ``cancelled`` immediately and their run closure is
        never called.  Running jobs get ``cancel_requested=True`` plus a
        cancellation signal; their worker records ``cancelled`` as soon as the
        cooperative code notices (even if the run had already produced a file).
        Terminal records (including already cancelled ones) are returned
        unchanged.  An unknown or malformed id returns ``None``.
        """
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            return None
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return None
            state = record.get("state")
            if state not in ACTIVE_STATES:
                return self._public(record)
            timestamp = _now()
            if state == "queued":
                record.update(
                    state="cancelled",
                    cancel_requested=True,
                    error=None,
                    path=None,
                    filename=None,
                    bytes=None,
                    updated_at=timestamp,
                )
                self._save(record)
                event = self._events.get(job_id)
                if event is not None:
                    event.set()
                cancel_event = self._cancel_events.get(job_id)
                if cancel_event is not None:
                    cancel_event.set()
                return self._public(record)
            # Running: the worker owns the transition to the terminal state.
            record["cancel_requested"] = True
            record["updated_at"] = timestamp
            self._save(record)
            cancel_event = self._cancel_events.get(job_id)
            if cancel_event is not None:
                cancel_event.set()
            return self._public(record)

    def requeue(
        self,
        job_id: str,
        run: Callable[[], Path | str],
        max_attempts: int = DEFAULT_MAX_RESUME_ATTEMPTS,
    ) -> dict[str, Any] | None:
        """Restart one ``interrupted`` job, incrementing ``resume_attempts``.

        Only ``interrupted`` records that were not being cancelled are
        eligible, and only while ``resume_attempts < max_attempts`` (so
        ``max_attempts=3`` allows the initial run plus three resumes).  The
        record is reset to ``queued`` with fresh progress/cancel/completion
        state and a daemon worker is started with the supplied ``run`` closure.
        Cancelled and done jobs are never touched; there is no automatic
        resumption anywhere.

        Returns the queued public record, or ``None`` when the id is unknown or
        the record is not eligible.  Raises ``TypeError`` when ``run`` is not
        callable, ``ValueError`` for a bad ``max_attempts``, and
        ``RuntimeError`` when the store is closed (same as ``submit``).
        """
        if not callable(run):
            raise TypeError("run must be callable")
        limit = _max_attempts(max_attempts)
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            return None
        with self._lock:
            if self._closed:
                raise RuntimeError("The download job store is closed")
            record = self._jobs.get(job_id)
            if record is None:
                return None
            if record.get("state") != "interrupted":
                return None
            if record.get("cancel_requested"):
                return None
            attempts = int(record.get("resume_attempts", 0))
            if attempts >= limit:
                return None
            timestamp = _now()
            record.update(
                state="queued",
                resume_attempts=attempts + 1,
                cancel_requested=False,
                error=None,
                path=None,
                filename=None,
                bytes=None,
                delivery=None,
                progress_message=None,
                progress_percent=None,
                progress_updated_at=None,
                updated_at=timestamp,
            )
            self._events[job_id] = threading.Event()
            self._cancel_events[job_id] = threading.Event()
            self._save(record)
            thread = threading.Thread(
                target=self._worker,
                args=(job_id, run),
                name=f"swarmholler-job-{job_id}",
                daemon=True,
            )
            self._threads[job_id] = thread
            thread.start()
            return self._public(record)

    def recoverable(
        self, max_attempts: int = DEFAULT_MAX_RESUME_ATTEMPTS
    ) -> list[dict[str, Any]]:
        """Return interrupted jobs that have a spec and resume attempts left.

        Cancelled, done, and failed jobs are never included, nor are old v0.1
        records that have no ``spec``.  Each returned copy carries the
        computed ``resume_attempts_remaining`` field; it is not persisted.
        """
        limit = _max_attempts(max_attempts)
        with self._lock:
            records = [
                record
                for record in self._jobs.values()
                if record.get("state") == "interrupted"
                and isinstance(record.get("spec"), dict)
                and not record.get("cancel_requested")
                and int(record.get("resume_attempts", 0)) < limit
            ]
            records.sort(
                key=lambda record: (record.get("created_at") or "", record["id"]),
                reverse=True,
            )
            result = []
            for record in records:
                snapshot = self._public(record)
                snapshot["resume_attempts_remaining"] = max(
                    0, limit - int(record.get("resume_attempts", 0))
                )
                result.append(snapshot)
            return result

    def get(self, job_id: str) -> dict[str, Any] | None:
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            return None
        with self._lock:
            record = self._jobs.get(job_id)
            return self._public(record) if record else None

    def list(self, limit: int = 20) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        with self._lock:
            records = sorted(
                self._jobs.values(),
                key=lambda record: (record.get("created_at") or "", record["id"]),
                reverse=True,
            )
            return [self._public(record) for record in records[:limit]]

    def set_delivery(self, job_id: str, delivery: dict[str, Any]) -> dict[str, Any] | None:
        """Record the outcome of sending a completed file somewhere."""
        with self._lock:
            if job_id not in self._jobs:
                return None
            self._update(job_id, delivery=copy.deepcopy(delivery))
            return self.get(job_id)

    def wait(self, job_id: str, timeout: float | None = None) -> dict[str, Any] | None:
        """Wait until a job reaches a terminal state. Useful to callers and tests."""
        with self._lock:
            record = self._jobs.get(job_id)
            if not record:
                return None
            event = self._events.get(job_id)
            if event is None and record.get("state") in TERMINAL_STATES:
                # A terminal job loaded from disk has no live event.
                return self._public(record)
        if event is not None:
            event.wait(timeout)
        else:
            deadline = time.monotonic() + (timeout if timeout is not None else 0)
            while time.monotonic() < deadline:
                current = self.get(job_id)
                if not current or current.get("state") in TERMINAL_STATES:
                    return current
                time.sleep(0.02)
        return self.get(job_id)

    def close(self, wait: bool = False, timeout: float | None = None) -> None:
        """Stop accepting jobs and interrupt those that have not started.

        Already running jobs are allowed to finish (their callers may still be
        waiting on them); queued jobs become ``interrupted`` and their worker
        never invokes the run closure.  A closed store refuses ``submit`` and
        ``requeue``.
        """
        with self._lock:
            self._closed = True
            threads = list(self._threads.values())
            for job_id, record in self._jobs.items():
                if record["state"] == "queued":
                    self._update(
                        job_id,
                        state="interrupted",
                        error=_STOPPED_BEFORE_START,
                    )
                    event = self._events.get(job_id)
                    if event:
                        event.set()
        if wait:
            for thread in threads:
                thread.join(timeout)
