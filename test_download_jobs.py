import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import download_jobs
import job_control


def write_job(state_dir, job_id, **overrides):
    """Write a persisted job record directly, as a previous process would."""
    jobs = Path(state_dir) / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    record = {
        "id": job_id,
        "kind": "book",
        "title": "Saved",
        "state": "interrupted",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "path": None,
        "filename": None,
        "bytes": None,
        "error": "server stopped",
        "request": {},
        "result": {},
    }
    record.update(overrides)
    (jobs / f"{job_id}.json").write_text(json.dumps(record), encoding="utf8")
    return job_id


class JobStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.downloads = self.root / "downloads"
        self.state = self.root / "state"
        self.store = download_jobs.JobStore(
            state_dir=self.state, download_dir=self.downloads, max_workers=2
        )
        self.addCleanup(self.store.close, True, 5)

    def output(self, name="book.pdf", data=b"%PDF-ok"):
        self.downloads.mkdir(parents=True, exist_ok=True)
        path = self.downloads / name
        path.write_bytes(data)
        return path

    def reload(self):
        store = download_jobs.JobStore(state_dir=self.state, download_dir=self.downloads)
        self.addCleanup(store.close)
        return store

    def submit(self, **overrides):
        values = dict(
            kind="book",
            title="Example",
            key="example",
            run=lambda: self.output("example.pdf"),
        )
        values.update(overrides)
        return self.store.submit(**values)

    def test_submit_persists_and_completes(self):
        target = self.downloads / "book.pdf"

        def run():
            self.downloads.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-ok")
            return target

        job = self.store.submit(
            kind="book",
            title="Example",
            key="book:example",
            run=run,
            request={"isbn": "9780262033848"},
            result={"md5": "a" * 32},
        )
        self.assertEqual(job["state"], "queued")
        finished = self.store.wait(job["id"], 5)
        self.assertEqual(finished["state"], "done")
        self.assertEqual(finished["path"], str(target.resolve()))
        self.assertEqual(finished["bytes"], 7)
        self.assertEqual(finished["result"]["md5"], "a" * 32)
        self.assertEqual(finished["request"]["isbn"], "9780262033848")
        self.assertNotIn("_key", finished)

        reloaded = download_jobs.JobStore(state_dir=self.state, download_dir=self.downloads)
        self.addCleanup(reloaded.close)
        self.assertEqual(reloaded.get(job["id"])["state"], "done")
        self.assertEqual(reloaded.list()[0]["id"], job["id"])

    def test_deduplicates_active_and_done_jobs(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def run():
            calls.append(1)
            started.set()
            release.wait(5)
            return self.output("same.pdf")

        first = self.store.submit(
            kind="book", title="Same", key="md5:" + "a" * 32, run=run
        )
        self.assertTrue(started.wait(5))
        second = self.store.submit(
            kind="book", title="Same again", key="md5:" + "a" * 32, run=run
        )
        self.assertEqual(second["id"], first["id"])
        release.set()
        self.assertEqual(self.store.wait(first["id"], 5)["state"], "done")
        third = self.store.submit(
            kind="book", title="Same again", key="md5:" + "a" * 32, run=run
        )
        self.assertEqual(third["id"], first["id"])
        self.assertEqual(calls, [1])

    def test_failed_job_can_be_retried_and_error_is_safe(self):
        def fail():
            raise subprocess.TimeoutExpired("aria2c", 1)

        first = self.store.submit(
            kind="book", title="Slow", key="k", run=fail
        )
        failed = self.store.wait(first["id"], 5)
        self.assertEqual(failed["state"], "failed")
        self.assertIn("timed out", failed["error"].lower())
        self.assertNotIn("Traceback", failed["error"])

        second = self.store.submit(
            kind="book", title="Retry", key="k", run=lambda: self.output("retry.pdf")
        )
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual(self.store.wait(second["id"], 5)["state"], "done")

    def test_rejects_empty_or_missing_result(self):
        self.assertEqual(
            self.store.wait(
                self.store.submit(
                    kind="paper",
                    title="Empty",
                    key="empty",
                    run=lambda: self.output("empty.pdf", b""),
                )["id"],
                5,
            )["state"],
            "failed",
        )
        self.assertEqual(
            self.store.wait(
                self.store.submit(
                    kind="paper",
                    title="Missing",
                    key="missing",
                    run=lambda: self.downloads / "nope.pdf",
                )["id"],
                5,
            )["state"],
            "failed",
        )

    def test_concurrency_limit_leaves_second_queued(self):
        store = download_jobs.JobStore(
            state_dir=self.root / "limited-state",
            download_dir=self.downloads,
            max_workers=1,
        )
        self.addCleanup(store.close, True, 5)
        running = threading.Event()
        release = threading.Event()

        def slow():
            running.set()
            release.wait(5)
            return self.output("one.pdf")

        first = store.submit(kind="book", title="One", key="one", run=slow)
        self.assertTrue(running.wait(5))
        second = store.submit(
            kind="book", title="Two", key="two", run=lambda: self.output("two.pdf")
        )
        self.assertEqual(second["state"], "queued")
        release.set()
        self.assertEqual(store.wait(first["id"], 5)["state"], "done")
        self.assertEqual(store.wait(second["id"], 5)["state"], "done")

    def test_stale_jobs_become_interrupted_on_load(self):
        jobs = self.state / "jobs"
        jobs.mkdir(parents=True)
        for job_id, state in [("a" * 12, "running"), ("b" * 12, "queued")]:
            (jobs / f"{job_id}.json").write_text(
                json.dumps(
                    {
                        "id": job_id,
                        "kind": "book",
                        "title": "Stale",
                        "state": state,
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "updated_at": "2026-01-01T00:00:00+00:00",
                        "path": None,
                        "filename": None,
                        "bytes": None,
                        "error": None,
                        "request": {},
                        "result": {},
                    }
                )
            )
        store = download_jobs.JobStore(state_dir=self.state, download_dir=self.downloads)
        self.addCleanup(store.close)
        for job_id in ("a" * 12, "b" * 12):
            job = store.get(job_id)
            self.assertEqual(job["state"], "interrupted")
            self.assertIn("server stopped", job["error"])
        self.assertEqual(store.get("../../etc/passwd"), None)
        self.assertEqual(store.get("not-an-id"), None)

    def test_close_interrupts_queued_jobs(self):
        store = download_jobs.JobStore(
            state_dir=self.root / "close-state",
            download_dir=self.downloads,
            max_workers=1,
        )
        release = threading.Event()
        started = threading.Event()

        def slow():
            started.set()
            release.wait(5)
            return self.output("slow.pdf")

        first = store.submit(kind="book", title="One", key="close-one", run=slow)
        self.assertTrue(started.wait(5))
        second = store.submit(
            kind="book",
            title="Two",
            key="close-two",
            run=lambda: self.output("two.pdf"),
        )
        store.close()
        self.assertEqual(store.get(second["id"])["state"], "interrupted")
        release.set()
        self.assertEqual(store.wait(first["id"], 5)["state"], "done")
        self.assertEqual(store.get(first["id"])["state"], "done")


    # -- v0.2: spec, progress, cancellation, requeue, recovery -------------

    def test_spec_is_persisted_deep_copied_and_validated(self):
        spec = {"version": 1, "request": {"doi": "10.1000/xyz", "steps": ["open"]}}
        job = self.submit(
            kind="paper",
            title="Spec",
            key="spec-key",
            run=lambda: self.output("spec.pdf"),
            spec=spec,
        )
        self.assertEqual(job["spec"], spec)
        spec["request"]["doi"] = "mutated"
        spec["request"]["steps"].append("mutated")
        stored = self.store.get(job["id"])
        self.assertEqual(stored["spec"]["request"]["doi"], "10.1000/xyz")
        self.assertEqual(stored["spec"]["request"]["steps"], ["open"])
        finished = self.store.wait(job["id"], 5)
        self.assertEqual(finished["state"], "done")
        expected = {"version": 1, "request": {"doi": "10.1000/xyz", "steps": ["open"]}}
        self.assertEqual(finished["spec"], expected)
        self.assertNotIn("_key", finished)
        for field in (
            "spec",
            "resume_attempts",
            "cancel_requested",
            "progress_message",
            "progress_percent",
            "progress_updated_at",
        ):
            self.assertIn(field, finished)
        json.dumps(finished)

        duplicate = self.submit(
            kind="paper",
            title="Duplicate",
            key="spec-key",
            run=lambda: self.output("other.pdf"),
            spec={"version": 9},
        )
        self.assertEqual(duplicate["id"], job["id"])
        self.assertEqual(duplicate["spec"], expected)

        reloaded = self.reload()
        self.assertEqual(reloaded.get(job["id"])["spec"], expected)

        before = len(self.store.list(100))
        with self.assertRaises(TypeError):
            self.submit(key="bad-spec-1", spec=["not", "a", "dict"])
        with self.assertRaises(ValueError):
            self.submit(key="bad-spec-2", spec={"bad": object()})
        with self.assertRaises(ValueError):
            self.submit(key="bad-spec-3", spec={"bad": float("nan")})
        self.assertEqual(len(self.store.list(100)), before)

    def test_progress_fields_are_reported_and_persisted(self):
        reported = threading.Event()
        release = threading.Event()

        def run():
            self.assertTrue(job_control.report_progress("Fetching metadata", 25))
            self.assertTrue(job_control.report_progress("Waiting for peers"))
            reported.set()
            release.wait(5)
            job_control.report_progress("Finishing", 100)
            return self.output("progress.pdf")

        job = self.submit(key="progress", title="Progress", run=run)
        self.assertTrue(reported.wait(5))
        current = self.store.get(job["id"])
        self.assertEqual(current["progress_message"], "Waiting for peers")
        # percent=None leaves the previously reported percentage in place.
        self.assertEqual(current["progress_percent"], 25.0)
        self.assertIsNotNone(current["progress_updated_at"])
        release.set()
        finished = self.store.wait(job["id"], 5)
        self.assertEqual(finished["state"], "done")
        self.assertEqual(finished["progress_message"], "Finishing")
        self.assertEqual(finished["progress_percent"], 100.0)
        reloaded = self.reload()
        saved = reloaded.get(job["id"])
        self.assertEqual(saved["progress_message"], "Finishing")
        self.assertEqual(saved["progress_percent"], 100.0)
        self.assertEqual(saved["progress_updated_at"], finished["progress_updated_at"])
        self.assertFalse(job_control.report_progress("outside a job", 50))

    def test_cancel_queued_job_marks_cancelled_and_never_runs(self):
        store = download_jobs.JobStore(
            state_dir=self.root / "cancel-queued-state",
            download_dir=self.downloads,
            max_workers=1,
        )
        self.addCleanup(store.close, True, 5)
        running = threading.Event()
        release = threading.Event()
        calls = []

        def slow():
            running.set()
            release.wait(5)
            return self.output("first.pdf")

        def should_not_run():
            calls.append(1)
            return self.output("second.pdf")

        first = store.submit(kind="book", title="One", key="one", run=slow)
        self.assertTrue(running.wait(5))
        second = store.submit(
            kind="book", title="Two", key="two", run=should_not_run
        )
        self.assertEqual(second["state"], "queued")
        cancelled = store.cancel(second["id"])
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertTrue(cancelled["cancel_requested"])
        self.assertIsNone(cancelled["error"])
        self.assertEqual(store.cancel(second["id"])["state"], "cancelled")
        # The waiter is woken immediately, even though the worker slot is busy.
        started = time.monotonic()
        self.assertEqual(store.wait(second["id"], 2)["state"], "cancelled")
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(store.get(second["id"])["state"], "cancelled")
        thread = store._threads[second["id"]]
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(calls, [])
        self.assertEqual(store.recoverable(), [])
        self.assertIsNone(store.requeue(second["id"], should_not_run))
        release.set()
        self.assertEqual(store.wait(first["id"], 5)["state"], "done")
        self.assertEqual(calls, [])
        self.assertEqual(store.get(second["id"])["state"], "cancelled")

    def test_cancel_running_job_is_cooperative_and_ends_cancelled(self):
        started = threading.Event()
        after_check = threading.Event()
        contexts = []
        events = []

        def run():
            contexts.append(job_control.current_context())
            events.append(job_control.cancellation_event())
            started.set()
            while not job_control.is_cancelled():
                time.sleep(0.005)
            job_control.check_cancelled()
            after_check.set()
            return self.output("cancelled.pdf")

        job = self.submit(key="cancel-run", title="Cancel", run=run)
        self.assertTrue(started.wait(5))
        self.assertIsNotNone(contexts[0])
        self.assertEqual(contexts[0].job_id, job["id"])
        self.assertIsNotNone(events[0])
        requested = self.store.cancel(job["id"])
        self.assertEqual(requested["state"], "running")
        self.assertTrue(requested["cancel_requested"])
        finished = self.store.wait(job["id"], 5)
        self.assertEqual(finished["state"], "cancelled")
        self.assertTrue(finished["cancel_requested"])
        self.assertIsNone(finished["error"])
        self.assertIsNone(finished["path"])
        self.assertFalse(after_check.is_set())
        self.assertFalse((self.downloads / "cancelled.pdf").exists())
        # Cancelled is terminal: repeating cancel is a no-op and requeue refuses.
        self.assertEqual(self.store.cancel(job["id"]), finished)
        self.assertIsNone(self.store.requeue(job["id"], run))
        self.assertEqual(self.store.recoverable(), [])
        self.assertIsNone(job_control.cancellation_event())

    def test_cancellation_wins_over_racing_success_or_failure(self):
        for label, outcome in (
            ("success", lambda: None),
            (
                "failure",
                lambda: (_ for _ in ()).throw(ValueError("late failure")),
            ),
        ):
            with self.subTest(outcome=label):
                started = threading.Event()
                release = threading.Event()

                def run(outcome=outcome, started=started, release=release, label=label):
                    started.set()
                    release.wait(5)
                    outcome()
                    return self.output(f"late-{label}.pdf")

                job = self.submit(
                    key=f"race-{label}", title=label, run=run
                )
                self.assertTrue(started.wait(5))
                self.store.cancel(job["id"])
                release.set()
                finished = self.store.wait(job["id"], 5)
                self.assertEqual(finished["state"], "cancelled")
                self.assertIsNone(finished["error"])
                self.assertIsNone(finished["path"])
                self.assertFalse(
                    (self.downloads / f"late-{label}.pdf").exists()
                )
                self.assertNotIn("Traceback", json.dumps(finished))

    def test_worker_catches_system_exit(self):
        def run():
            raise SystemExit(7)

        job = self.submit(key="exit", title="Exit", run=run)
        failed = self.store.wait(job["id"], 5)
        self.assertEqual(failed["state"], "failed")
        self.assertIn("SystemExit", failed["error"])
        self.assertNotIn("Traceback", failed["error"])
        # The store keeps working after a worker caught SystemExit.
        following = self.submit(
            key="after-exit", title="After", run=lambda: self.output("after.pdf")
        )
        self.assertEqual(self.store.wait(following["id"], 5)["state"], "done")

    def test_cancel_terminal_records_is_a_noop(self):
        done_job = self.submit(key="done-key", title="Done")
        done = self.store.wait(done_job["id"], 5)
        self.assertEqual(done["state"], "done")
        self.assertEqual(self.store.cancel(done_job["id"]), done)

        def fail():
            raise ValueError("bad download")

        failed_job = self.submit(key="fail-key", title="Fail", run=fail)
        failed = self.store.wait(failed_job["id"], 5)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(self.store.cancel(failed_job["id"]), failed)

        interrupted = write_job(self.state, "e" * 12, spec={"s": 1})
        reloaded = self.reload()
        before = reloaded.get(interrupted)
        self.assertEqual(reloaded.cancel(interrupted), before)
        self.assertFalse(reloaded.get(interrupted)["cancel_requested"])
        self.assertIsNone(reloaded.cancel("not-an-id"))
        self.assertIsNone(reloaded.cancel("0" * 12))
        self.assertIsNone(reloaded.cancel(None))

    def test_requeue_interrupted_job_increments_attempts_and_runs(self):
        job_id = write_job(
            self.state,
            "c" * 12,
            state="interrupted",
            spec={"doi": "10.1000/xyz"},
            resume_attempts=0,
            error="server stopped",
            progress_message="old progress",
            progress_percent=40,
            progress_updated_at="2026-01-01T00:00:00+00:00",
            request={"doi": "10.1000/xyz"},
            result={"doi": "10.1000/xyz"},
        )
        store = self.reload()
        recoverable = store.recoverable()
        self.assertEqual([job["id"] for job in recoverable], [job_id])
        self.assertEqual(recoverable[0]["state"], "interrupted")
        self.assertEqual(recoverable[0]["spec"], {"doi": "10.1000/xyz"})
        self.assertEqual(recoverable[0]["resume_attempts"], 0)
        self.assertEqual(recoverable[0]["resume_attempts_remaining"], 3)
        self.assertNotIn("resume_attempts_remaining", store.get(job_id))

        target = self.downloads / "resumed.pdf"

        def run():
            self.downloads.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-resumed")
            return target

        requeued = store.requeue(job_id, run)
        self.assertIsNotNone(requeued)
        self.assertEqual(requeued["state"], "queued")
        self.assertEqual(requeued["resume_attempts"], 1)
        self.assertFalse(requeued["cancel_requested"])
        self.assertIsNone(requeued["error"])
        self.assertIsNone(requeued["progress_message"])
        self.assertIsNone(requeued["progress_percent"])
        self.assertIsNone(requeued["progress_updated_at"])
        self.assertIsNone(requeued["delivery"])
        self.assertEqual(requeued["spec"], {"doi": "10.1000/xyz"})
        thread = store._threads[job_id]
        self.assertTrue(thread.daemon)

        finished = store.wait(job_id, 5)
        self.assertEqual(finished["state"], "done")
        self.assertEqual(finished["path"], str(target.resolve()))
        self.assertEqual(finished["bytes"], len(b"%PDF-resumed"))
        self.assertEqual(finished["resume_attempts"], 1)
        self.assertEqual(finished["spec"], {"doi": "10.1000/xyz"})
        self.assertEqual(finished["request"], {"doi": "10.1000/xyz"})
        self.assertEqual(finished["result"], {"doi": "10.1000/xyz"})

        reloaded = self.reload()
        saved = reloaded.get(job_id)
        self.assertEqual(saved["state"], "done")
        self.assertEqual(saved["resume_attempts"], 1)
        self.assertEqual(reloaded.recoverable(), [])
        self.assertIsNone(reloaded.requeue(job_id, run))

    def test_requeue_and_recoverable_respect_attempt_and_state_limits(self):
        ready = write_job(
            self.state,
            "a" * 12,
            spec={"s": 1},
            resume_attempts=2,
            created_at="2026-01-03T00:00:00+00:00",
        )
        exhausted = write_job(
            self.state,
            "b" * 12,
            spec={"s": 1},
            resume_attempts=3,
            created_at="2026-01-02T00:00:00+00:00",
        )
        no_spec = write_job(self.state, "d" * 12, spec=None, resume_attempts=0)
        cancelled = write_job(
            self.state,
            "e" * 12,
            state="cancelled",
            spec={"s": 1},
            cancel_requested=True,
            error=None,
        )
        done_path = self.output("done-existing.pdf")
        done = write_job(
            self.state,
            "f" * 12,
            state="done",
            spec={"s": 1},
            path=str(done_path),
            filename=done_path.name,
            bytes=done_path.stat().st_size,
        )
        failed = write_job(
            self.state, "1" * 12, state="failed", spec={"s": 1}, error="nope"
        )
        store = self.reload()

        recoverable = store.recoverable(max_attempts=3)
        self.assertEqual([job["id"] for job in recoverable], [ready])
        self.assertEqual(recoverable[0]["resume_attempts_remaining"], 1)
        self.assertEqual(
            [job["id"] for job in store.recoverable(max_attempts=4)],
            [ready, exhausted],
        )
        self.assertEqual(store.recoverable(max_attempts=0), [])
        self.assertNotIn(
            no_spec, [job["id"] for job in store.recoverable(max_attempts=100)]
        )

        before = {
            job_id: json.dumps(store.get(job_id), sort_keys=True)
            for job_id in (exhausted, cancelled, done, failed)
        }
        for job_id in (exhausted, cancelled, done, failed):
            self.assertIsNone(
                store.requeue(job_id, lambda: self.output("never.pdf"))
            )
        after = {
            job_id: json.dumps(store.get(job_id), sort_keys=True)
            for job_id in before
        }
        self.assertEqual(before, after)
        self.assertEqual(store.get(cancelled)["state"], "cancelled")
        self.assertEqual(store.get(done)["state"], "done")
        self.assertIsNone(store.requeue("0" * 12, lambda: self.output("x.pdf")))
        self.assertIsNone(store.requeue("bad-id", lambda: self.output("x.pdf")))

        # A legacy interrupted record with no spec is readable and can still be
        # resumed explicitly, but recoverable() never offers it automatically.
        self.assertIsNotNone(
            store.requeue(
                no_spec, lambda: self.output("old-resumed.pdf"), max_attempts=1
            )
        )
        self.assertEqual(store.get(no_spec)["resume_attempts"], 1)
        self.assertEqual(store.wait(no_spec, 5)["state"], "done")

        requeued = store.requeue(
            ready, lambda: self.output("ready.pdf"), max_attempts=3
        )
        self.assertIsNotNone(requeued)
        self.assertEqual(requeued["resume_attempts"], 3)
        self.assertEqual(store.wait(ready, 5)["state"], "done")
        self.assertEqual(store.recoverable(max_attempts=3), [])

    def test_requeue_validates_run_and_attempts_and_running_jobs(self):
        job_id = write_job(self.state, "a" * 12, spec={"s": 1})
        store = self.reload()
        with self.assertRaises(TypeError):
            store.requeue(job_id, None)
        with self.assertRaises(ValueError):
            store.requeue(
                job_id, lambda: self.output("x.pdf"), max_attempts=-1
            )
        with self.assertRaises(ValueError):
            store.requeue(
                job_id, lambda: self.output("x.pdf"), max_attempts="nope"
            )
        self.assertEqual(store.get(job_id)["state"], "interrupted")
        self.assertEqual(store.get(job_id)["resume_attempts"], 0)
        self.assertIsNone(
            store.requeue(job_id, lambda: self.output("x.pdf"), max_attempts=0)
        )
        self.assertEqual(store.get(job_id)["state"], "interrupted")

        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            release.wait(5)
            return self.output("slow.pdf")

        running = store.submit(kind="book", title="Run", key="run", run=slow)
        self.assertTrue(started.wait(5))
        self.assertIsNone(
            store.requeue(running["id"], lambda: self.output("other.pdf"))
        )
        self.assertEqual(store.get(running["id"])["state"], "running")
        release.set()
        self.assertEqual(store.wait(running["id"], 5)["state"], "done")

    def test_closed_store_refuses_submit_and_requeue_but_stays_readable(self):
        job_id = write_job(self.state, "a" * 12, spec={"s": 1})
        store = self.reload()
        store.close()
        with self.assertRaises(RuntimeError):
            store.submit(
                kind="book",
                title="x",
                key="x",
                run=lambda: self.output("x.pdf"),
            )
        with self.assertRaises(RuntimeError):
            store.requeue(job_id, lambda: self.output("x.pdf"))
        self.assertEqual(store.get(job_id)["state"], "interrupted")
        self.assertEqual([job["id"] for job in store.recoverable()], [job_id])
        self.assertEqual(store.cancel(job_id)["state"], "interrupted")

    def test_load_recovers_active_records_and_cancel_pending_as_cancelled(self):
        running = write_job(
            self.state,
            "a" * 12,
            state="running",
            spec={"kind": "book"},
            progress_message="In progress",
            progress_percent=30,
        )
        queued_cancel = write_job(
            self.state,
            "b" * 12,
            state="queued",
            spec={"kind": "paper"},
            cancel_requested=True,
        )
        running_cancel = write_job(
            self.state,
            "c" * 12,
            state="running",
            spec={"kind": "paper"},
            cancel_requested=True,
        )
        interrupted_cancel = write_job(
            self.state,
            "d" * 12,
            state="interrupted",
            spec={"kind": "paper"},
            cancel_requested=True,
        )
        detached = self.downloads / "gone.pdf"
        done_missing = write_job(
            self.state,
            "e" * 12,
            state="done",
            path=str(detached),
            filename="gone.pdf",
            bytes=7,
            spec={"kind": "book"},
        )
        store = self.reload()

        record = store.get(running)
        self.assertEqual(record["state"], "interrupted")
        self.assertIn("server stopped", record["error"])
        self.assertEqual(record["spec"], {"kind": "book"})
        self.assertEqual(record["resume_attempts"], 0)
        self.assertEqual(record["progress_message"], "In progress")
        self.assertEqual(record["progress_percent"], 30.0)
        self.assertFalse(record["cancel_requested"])

        for job_id in (queued_cancel, running_cancel, interrupted_cancel):
            record = store.get(job_id)
            self.assertEqual(record["state"], "cancelled", job_id)
            self.assertTrue(record["cancel_requested"])
            self.assertIsNone(record["error"])
            self.assertIsNone(store.requeue(job_id, lambda: self.output("x.pdf")))

        self.assertEqual([job["id"] for job in store.recoverable()], [running])
        self.assertEqual(
            json.loads(
                (self.state / "jobs" / f"{running}.json").read_text(encoding="utf8")
            )["state"],
            "interrupted",
        )
        self.assertEqual(
            json.loads(
                (self.state / "jobs" / f"{queued_cancel}.json").read_text(
                    encoding="utf8"
                )
            )["state"],
            "cancelled",
        )

        # Done records whose file vanished stay done; the store does not invent
        # file_exists (AgentService adds that for the public tool response).
        done = store.get(done_missing)
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["path"], str(detached))
        self.assertNotIn("file_exists", done)

    def test_old_v01_records_remain_readable_with_v02_defaults(self):
        old_id = "9" * 12
        jobs = self.state / "jobs"
        jobs.mkdir(parents=True, exist_ok=True)
        (jobs / f"{old_id}.json").write_text(
            json.dumps(
                {
                    "id": old_id,
                    "kind": "book",
                    "title": "Legacy",
                    "state": "done",
                    "created_at": "2025-01-01T00:00:00+00:00",
                    "updated_at": "2025-01-01T00:00:00+00:00",
                    "path": str(self.downloads / "legacy.pdf"),
                    "filename": "legacy.pdf",
                    "bytes": 12,
                    "error": None,
                    "request": {"isbn": "x"},
                    "result": {"md5": "a" * 32},
                    "delivery": None,
                }
            ),
            encoding="utf8",
        )
        store = self.reload()
        record = store.get(old_id)
        self.assertEqual(record["state"], "done")
        self.assertEqual(record["title"], "Legacy")
        self.assertEqual(record["request"], {"isbn": "x"})
        self.assertEqual(record["result"], {"md5": "a" * 32})
        for field in (
            "spec",
            "progress_message",
            "progress_percent",
            "progress_updated_at",
        ):
            self.assertIsNone(record[field])
        self.assertEqual(record["resume_attempts"], 0)
        self.assertFalse(record["cancel_requested"])
        self.assertNotIn("_key", record)
        self.assertEqual(store.recoverable(), [])
        self.assertEqual(store.list()[0]["id"], old_id)
        self.assertEqual(store.wait(old_id, 1)["state"], "done")
        json.dumps(record)

    def test_cancelled_job_stays_cancelled_across_reload_and_is_not_recovered(self):
        started = threading.Event()
        release = threading.Event()

        def run():
            started.set()
            release.wait(5)
            return self.output("reload-cancel.pdf")

        job = self.submit(key="reload-cancel", title="Cancel", run=run)
        self.assertTrue(started.wait(5))
        self.store.cancel(job["id"])
        release.set()
        self.assertEqual(self.store.wait(job["id"], 5)["state"], "cancelled")

        reloaded = self.reload()
        record = reloaded.get(job["id"])
        self.assertEqual(record["state"], "cancelled")
        self.assertTrue(record["cancel_requested"])
        self.assertEqual(reloaded.recoverable(), [])
        self.assertIsNone(
            reloaded.requeue(job["id"], lambda: self.output("never.pdf"))
        )
        self.assertEqual(reloaded.get(job["id"])["state"], "cancelled")

        # A cancelled job does not block an explicit retry with the same key.
        again = self.submit(
            key="reload-cancel",
            title="Again",
            run=lambda: self.output("again.pdf"),
        )
        self.assertNotEqual(again["id"], job["id"])
        self.assertEqual(self.store.wait(again["id"], 5)["state"], "done")
        self.assertEqual(self.store.get(job["id"])["state"], "cancelled")

    def test_wait_returns_terminal_state_and_times_out_for_active_jobs(self):
        started = threading.Event()
        release = threading.Event()

        def run():
            started.set()
            release.wait(5)
            return self.output("waited.pdf")

        job = self.submit(key="wait", title="Wait", run=run)
        self.assertTrue(started.wait(5))
        self.assertEqual(self.store.wait(job["id"], 0.05)["state"], "running")
        release.set()
        self.assertEqual(self.store.wait(job["id"], 5)["state"], "done")
        self.assertIsNone(self.store.wait("not-a-job"))
        self.assertIsNone(self.store.wait("0" * 12))

        stale = write_job(self.state, "a" * 12)
        reloaded = self.reload()
        self.assertEqual(reloaded.wait(stale, 2)["state"], "interrupted")
        self.assertEqual(reloaded.wait(job["id"], 0)["state"], "done")


if __name__ == "__main__":
    unittest.main()
