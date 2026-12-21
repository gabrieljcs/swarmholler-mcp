import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import download_jobs
import job_control
import open_papers
import retrieval


class FakePopen:
    """Minimal Popen stand-in for exercising run_cancellable's polling loop."""

    def __init__(
        self,
        args,
        *,
        returncode=None,
        on_communicate=None,
        ignore_terminate=False,
        stdout=b"",
        stderr=b"",
    ):
        self.args = list(args)
        self.returncode = returncode
        self.on_communicate = on_communicate
        self.ignore_terminate = ignore_terminate
        self.stdout_data = stdout
        self.stderr_data = stderr
        self.terminated = 0
        self.killed = 0
        self.communicate_calls = 0

    def poll(self):
        return self.returncode

    def communicate(self, timeout=None):
        self.communicate_calls += 1
        if self.on_communicate is not None:
            self.on_communicate(self)
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.args, timeout or 0)
        return self.stdout_data, self.stderr_data

    def terminate(self):
        self.terminated += 1
        if not self.ignore_terminate:
            self.returncode = -15

    def kill(self):
        self.killed += 1
        self.returncode = -9

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.args, timeout or 0)
        return self.returncode


class JobControlTest(unittest.TestCase):
    def test_outside_a_job_helpers_are_harmless_noops(self):
        self.assertIsNone(job_control.current_context())
        self.assertIsNone(job_control.cancellation_event())
        self.assertFalse(job_control.is_cancelled())
        job_control.check_cancelled()  # does not raise
        self.assertFalse(job_control.report_progress("ignored", 50))
        self.assertFalse(job_control.report_progress("ignored", "not a number"))

    def test_context_installs_and_restores_nested_state(self):
        first = threading.Event()
        second = threading.Event()
        with job_control.job_context(first, job_id="one"):
            self.assertIs(job_control.current_context().cancel_event, first)
            self.assertEqual(job_control.current_context().job_id, "one")
            self.assertIs(job_control.cancellation_event(), first)
            self.assertFalse(job_control.is_cancelled())
            with job_control.job_context(second, job_id="two"):
                self.assertEqual(job_control.current_context().job_id, "two")
                self.assertIs(job_control.cancellation_event(), second)
            self.assertEqual(job_control.current_context().job_id, "one")
            self.assertIs(job_control.cancellation_event(), first)
        self.assertIsNone(job_control.current_context())
        self.assertIsNone(job_control.cancellation_event())
        job_control.check_cancelled()

    def test_context_is_thread_local_and_cleared_after_errors(self):
        event = threading.Event()
        seen = []

        def other_thread():
            seen.append(
                (
                    job_control.current_context(),
                    job_control.cancellation_event(),
                    job_control.is_cancelled(),
                )
            )
            job_control.check_cancelled()

        with job_control.job_context(event, job_id="main"):
            worker = threading.Thread(target=other_thread)
            worker.start()
            worker.join(5)
            self.assertEqual(seen, [(None, None, False)])
            self.assertIsNotNone(job_control.current_context())
        with self.assertRaises(RuntimeError):
            with job_control.job_context(event, job_id="boom"):
                raise RuntimeError("boom")
        self.assertIsNone(job_control.current_context())
        self.assertIsNone(job_control.cancellation_event())

    def test_check_cancelled_raises_only_after_event_is_set(self):
        event = threading.Event()
        with job_control.job_context(event):
            job_control.check_cancelled()
            self.assertFalse(job_control.is_cancelled())
            event.set()
            self.assertTrue(job_control.is_cancelled())
            with self.assertRaises(job_control.JobCancelled):
                job_control.check_cancelled()
        # The already-set event is harmless once the context is gone.
        job_control.check_cancelled()
        self.assertFalse(job_control.is_cancelled())

    def test_report_progress_normalises_and_forwards(self):
        seen = []
        with job_control.job_context(
            threading.Event(),
            job_id="job",
            on_progress=lambda message, percent: seen.append((message, percent)),
        ):
            self.assertTrue(job_control.report_progress("  Step\n one  ", 12.5))
            self.assertTrue(job_control.report_progress("Step two"))
            self.assertTrue(job_control.report_progress("clamped high", 150))
            self.assertTrue(job_control.report_progress("clamped low", -3))
            self.assertTrue(job_control.report_progress("x" * 400))
            with self.assertRaises(ValueError):
                job_control.report_progress("bad", "not-a-number")
            with self.assertRaises(ValueError):
                job_control.report_progress("bad", float("nan"))
        self.assertEqual(seen[0], ("Step one", 12.5))
        self.assertEqual(seen[1], ("Step two", None))
        self.assertEqual(seen[2], ("clamped high", 100.0))
        self.assertEqual(seen[3], ("clamped low", 0.0))
        self.assertEqual(len(seen[4][0]), 300)
        self.assertEqual(len(seen), 5)


class RunCancellableTest(unittest.TestCase):
    def test_without_job_context_delegates_to_subprocess_run(self):
        sentinel = subprocess.CompletedProcess(["echo"], 0, stdout=b"ok")
        with (
            patch("job_control.subprocess.run", return_value=sentinel) as run,
            patch("job_control.subprocess.Popen") as popen,
        ):
            got = job_control.run_cancellable(
                ["echo", "ok"], timeout=7, check=True, capture_output=True
            )
        self.assertIs(got, sentinel)
        run.assert_called_once_with(
            ["echo", "ok"], timeout=7, check=True, capture_output=True
        )
        popen.assert_not_called()

    def test_without_job_context_default_options_are_unchanged(self):
        sentinel = subprocess.CompletedProcess(["echo"], 0)
        with patch("job_control.subprocess.run", return_value=sentinel) as run:
            got = job_control.run_cancellable(["echo"], timeout=3)
        self.assertIs(got, sentinel)
        run.assert_called_once_with(["echo"], timeout=3)

    def test_real_process_capture_output_in_job_context(self):
        code = "import sys; sys.stdout.write('out'); sys.stderr.write('err')"
        with job_control.job_context(threading.Event()):
            result = job_control.run_cancellable(
                [sys.executable, "-c", code], timeout=15, capture_output=True
            )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"out")
        self.assertEqual(result.stderr, b"err")

    def test_check_true_raises_called_process_error(self):
        def factory(command, **kwargs):
            return FakePopen(command, returncode=3, stdout=b"bad", stderr=b"err")

        with job_control.job_context(threading.Event()):
            with patch("job_control.subprocess.Popen", side_effect=factory):
                with self.assertRaises(subprocess.CalledProcessError) as caught:
                    job_control.run_cancellable(
                        ["false"], timeout=10, check=True, capture_output=True
                    )
                result = job_control.run_cancellable(
                    ["false"], timeout=10, capture_output=True
                )
        self.assertEqual(caught.exception.returncode, 3)
        self.assertEqual(caught.exception.output, b"bad")
        self.assertEqual(caught.exception.stderr, b"err")
        self.assertEqual(result.returncode, 3)

    def test_timeout_terminates_child_and_raises_timeout_expired(self):
        created = {}

        def factory(command, **kwargs):
            fake = FakePopen(command, returncode=None)
            created["fake"] = fake
            return fake

        with job_control.job_context(threading.Event()):
            with patch("job_control.subprocess.Popen", side_effect=factory):
                with self.assertRaises(subprocess.TimeoutExpired):
                    job_control.run_cancellable(["sleep", "60"], timeout=0.03)
        self.assertEqual(created["fake"].terminated, 1)
        self.assertEqual(created["fake"].killed, 0)

    def test_cancellation_terminates_child_and_raises_job_cancelled(self):
        event = threading.Event()
        created = {}

        def factory(command, **kwargs):
            fake = FakePopen(
                command,
                returncode=None,
                on_communicate=lambda proc: event.set(),
            )
            created["fake"] = fake
            return fake

        with job_control.job_context(event):
            with patch(
                "job_control.subprocess.Popen", side_effect=factory
            ) as popen:
                with self.assertRaises(job_control.JobCancelled):
                    job_control.run_cancellable(["download"], timeout=10)
        self.assertEqual(created["fake"].terminated, 1)
        self.assertEqual(created["fake"].killed, 0)
        popen.assert_called_once()

    def test_cancellation_escalates_to_kill_when_child_ignores_terminate(self):
        event = threading.Event()
        created = {}

        def factory(command, **kwargs):
            fake = FakePopen(
                command,
                returncode=None,
                ignore_terminate=True,
                on_communicate=lambda proc: event.set(),
            )
            created["fake"] = fake
            return fake

        with job_control.job_context(event):
            with patch("job_control.subprocess.Popen", side_effect=factory):
                with self.assertRaises(job_control.JobCancelled):
                    job_control.run_cancellable(["stubborn"], timeout=10)
        self.assertEqual(created["fake"].terminated, 1)
        self.assertEqual(created["fake"].killed, 1)

    def test_pre_cancelled_context_never_spawns_process(self):
        event = threading.Event()
        event.set()
        with patch("job_control.subprocess.Popen") as popen:
            with job_control.job_context(event):
                with self.assertRaises(job_control.JobCancelled):
                    job_control.run_cancellable(["download"], timeout=10)
            with self.assertRaises(job_control.JobCancelled):
                job_control.run_cancellable(
                    ["download"], timeout=10, cancel_event=event
                )
        popen.assert_not_called()

    def test_real_child_process_is_terminated_on_cancellation(self):
        event = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "child.pid"
            code = (
                "import os, sys, time; "
                "open(sys.argv[1], 'w').write(str(os.getpid())); "
                "time.sleep(60)"
            )
            outcome = {}
            pid = None

            def target():
                try:
                    with job_control.job_context(event):
                        job_control.run_cancellable(
                            [sys.executable, "-c", code, str(marker)],
                            timeout=60,
                        )
                except BaseException as exc:  # noqa: BLE001 - recorded for assertion
                    outcome["exc"] = exc

            try:
                worker = threading.Thread(target=target)
                worker.start()
                deadline = time.monotonic() + 15
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists(), "child process did not start")
                pid = int(marker.read_text())
                event.set()
                worker.join(10)
                self.assertFalse(worker.is_alive(), "run_cancellable did not return")
                self.assertIsInstance(outcome.get("exc"), job_control.JobCancelled)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                pid = None
            finally:
                if pid is not None:
                    try:
                        os.kill(pid, 9)
                    except ProcessLookupError:
                        pass


class CooperativeDownloadTest(unittest.TestCase):
    def test_retrieval_transfer_without_job_context_uses_subprocess_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / "stage"
            stage.mkdir()
            completed = subprocess.CompletedProcess(["aria2c"], 0)
            with (
                patch("retrieval.subprocess.run", return_value=completed) as run,
                patch("retrieval.subprocess.Popen") as popen,
            ):
                payload = retrieval.transfer(
                    root / "release.torrent", 3, stage, 20, local=True
                )
            self.assertEqual(payload, stage.resolve() / "book")
            run.assert_called_once()
            command = run.call_args.args[0]
            self.assertEqual(command[0], "aria2c")
            self.assertIn(f"--dir={stage.resolve()}", command)
            self.assertIn("--select-file=3", command)
            self.assertIn("--index-out=3=book", command)
            self.assertIn("--interface=127.0.0.1", command)
            self.assertIn(str((root / "release.torrent").resolve()), command)
            self.assertEqual(run.call_args.kwargs, {"check": True, "timeout": 20})
            popen.assert_not_called()

    def test_retrieval_transfer_cancels_child_process_in_job_context(self):
        event = threading.Event()
        fake = FakePopen(
            ["aria2c"], returncode=None, on_communicate=lambda proc: event.set()
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage = root / "stage"
            stage.mkdir()
            with (
                job_control.job_context(event),
                patch(
                    "retrieval.subprocess.Popen", return_value=fake
                ) as popen,
                patch("retrieval.subprocess.run") as run,
            ):
                with self.assertRaises(job_control.JobCancelled):
                    retrieval.transfer(root / "release.torrent", 2, stage, 30)
            popen.assert_called_once()
            run.assert_not_called()
            self.assertEqual(fake.terminated, 1)
            self.assertEqual(fake.killed, 0)

    def test_retrieval_download_cancellation_leaves_no_partial_outputs(self):
        data = b"%PDF-ok"
        hit = {
            "md5": hashlib.md5(data).hexdigest(),
            "btih": "a" * 40,
            "source_id": 1,
            "format": "pdf",
        }
        event = threading.Event()
        created = {}

        def on_communicate(proc):
            if event.is_set():
                return
            stage = Path(
                next(arg[6:] for arg in proc.args if arg.startswith("--dir="))
            )
            (stage / "book").write_bytes(b"%PDF-partial")
            event.set()

        def factory(command, **kwargs):
            fake = FakePopen(
                command, returncode=None, on_communicate=on_communicate
            )
            created["fake"] = fake
            return fake

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            torrent = root / "release.torrent"
            torrent.write_bytes(b"")
            folder = root / "downloads"
            with (
                patch("retrieval.select", return_value=(1, len(data))),
                patch("retrieval.subprocess.Popen", side_effect=factory) as popen,
                job_control.job_context(event),
            ):
                with self.assertRaises(job_control.JobCancelled):
                    retrieval.download(torrent, hit, folder, timeout=30)
            self.assertEqual(list(folder.iterdir()), [])
            self.assertFalse((folder / (hit["md5"] + ".pdf")).exists())
            self.assertEqual(created["fake"].terminated, 1)
            popen.assert_called_once()

    def test_open_papers_fetch_in_job_context_succeeds(self):
        event = threading.Event()
        seen_kwargs = {}

        def on_communicate(proc):
            output = next(
                proc.args[index + 1]
                for index, arg in enumerate(proc.args)
                if arg == "--output"
            )
            Path(output).write_bytes(b"%PDF-ok")

        def factory(command, **kwargs):
            seen_kwargs.update(kwargs)
            return FakePopen(
                command,
                returncode=0,
                stdout=b"200 ",
                stderr=b"",
                on_communicate=on_communicate,
            )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "paper.pdf"
            with (
                job_control.job_context(event),
                patch("open_papers.subprocess.Popen", side_effect=factory) as popen,
                patch("open_papers.subprocess.run") as run,
            ):
                open_papers._fetch(
                    "https://example.org/paper.pdf",
                    path,
                    1024,
                    time.monotonic() + 30,
                )
            self.assertEqual(path.read_bytes(), b"%PDF-ok")
            self.assertEqual(
                seen_kwargs,
                {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE},
            )
            popen.assert_called_once()
            run.assert_not_called()

    def test_open_papers_fetch_cancellation_removes_partial_output(self):
        event = threading.Event()

        def factory(command, **kwargs):
            return FakePopen(
                command, returncode=None, on_communicate=lambda proc: event.set()
            )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "paper.pdf"
            path.write_bytes(b"%PDF-partial")
            with (
                job_control.job_context(event),
                patch("open_papers.subprocess.Popen", side_effect=factory) as popen,
                patch("open_papers.subprocess.run") as run,
            ):
                with self.assertRaises(job_control.JobCancelled):
                    open_papers._fetch(
                        "https://example.org/paper.pdf",
                        path,
                        1024,
                        time.monotonic() + 30,
                    )
            self.assertFalse(path.exists())
            popen.assert_called_once()
            run.assert_not_called()

    def test_open_papers_download_url_cancellation_leaves_no_outputs(self):
        event = threading.Event()
        created = {}

        def on_communicate(proc):
            if event.is_set():
                return
            output = next(
                proc.args[index + 1]
                for index, arg in enumerate(proc.args)
                if arg == "--output"
            )
            Path(output).write_bytes(b"%PDF-partial")
            event.set()

        def factory(command, **kwargs):
            fake = FakePopen(
                command, returncode=None, on_communicate=on_communicate
            )
            created["fake"] = fake
            return fake

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "downloads"
            with (
                patch("open_papers.subprocess.Popen", side_effect=factory) as popen,
                patch("open_papers.subprocess.run") as run,
                job_control.job_context(event),
            ):
                with self.assertRaises(job_control.JobCancelled):
                    open_papers.download_url(
                        "https://example.org/paper.pdf", folder, timeout=30
                    )
            self.assertEqual(list(folder.iterdir()), [])
            self.assertEqual(created["fake"].terminated, 1)
            popen.assert_called_once()
            run.assert_not_called()


class WorkerSubprocessCancellationTest(unittest.TestCase):
    def test_worker_cancellation_stops_real_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            downloads = root / "downloads"
            store = download_jobs.JobStore(
                state_dir=root / "state", download_dir=downloads, max_workers=1
            )
            self.addCleanup(store.close, True, 5)
            marker = root / "child.pid"
            code = (
                "import os, sys, time; "
                "open(sys.argv[1], 'w').write(str(os.getpid())); "
                "time.sleep(60)"
            )
            pid = None

            def run():
                job_control.run_cancellable(
                    [sys.executable, "-c", code, str(marker)], timeout=60
                )
                downloads.mkdir(parents=True, exist_ok=True)
                target = downloads / "never.pdf"
                target.write_bytes(b"%PDF-never")
                return target

            try:
                job = store.submit(
                    kind="book",
                    title="Subprocess",
                    key="subprocess",
                    run=run,
                    spec={"md5": "a" * 32},
                )
                deadline = time.monotonic() + 15
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists(), "child process did not start")
                pid = int(marker.read_text())
                self.assertEqual(store.get(job["id"])["state"], "running")
                cancelled = store.cancel(job["id"])
                self.assertTrue(cancelled["cancel_requested"])
                finished = store.wait(job["id"], 10)
                self.assertEqual(finished["state"], "cancelled")
                self.assertIsNone(finished["error"])
                self.assertIsNone(finished["path"])
                self.assertFalse((downloads / "never.pdf").exists())
                self.assertIsNone(job_control.cancellation_event())
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                pid = None
            finally:
                if pid is not None:
                    try:
                        os.kill(pid, 9)
                    except ProcessLookupError:
                        pass


if __name__ == "__main__":
    unittest.main()
