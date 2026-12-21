import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from open_papers import MAX_PDF, download, download_url, normalize

DOI = "10.21105/joss.00024"
SAMPLE_PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\nstartxref\n9\n%%EOF\n"


def output_path(args):
    return Path(args[args.index("--output") + 1])


def curl_file(payload, *, status="200", redirect=""):
    """Emulate a single successful curl invocation with the module's flags."""

    def run(args, **kwargs):
        if payload is not None:
            output_path(args).write_bytes(payload)
        return subprocess.CompletedProcess(
            args, 0, stdout=f"{status} {redirect}".encode(), stderr=b""
        )

    return run


class PaperDownload(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def test_normalize(self):
        self.assertEqual(normalize("https://doi.org/" + DOI.upper()), DOI)
        self.assertEqual(normalize("doi: " + DOI), DOI)
        for bad in ("", "../x", "10.21105/../bad", "10.21105/with spaces"):
            with self.assertRaises(ValueError):
                normalize(bad)

    def test_normalize_doi_urls(self):
        self.assertEqual(normalize("http://dx.doi.org/" + DOI), DOI)
        self.assertEqual(normalize("DOI:" + DOI.upper()), DOI)
        self.assertEqual(normalize("https://doi.org/10.21105%2Fjoss.00024"), DOI)
        for bad in (
            "https://doi.org/10.21105%2F..%2Fbad",
            "https://doi.org/10.21105%2Fwith%20spaces",
            None,
            42,
        ):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    normalize(bad)

    def test_closed(self):
        def fetch(url, path, *a):
            path.write_text(
                json.dumps(
                    {
                        "doi": DOI,
                        "locations": [
                            {"is_oa": False, "pdf_url": "https://example.org/a"}
                        ],
                    }
                )
            )

        with patch("open_papers._fetch", side_effect=fetch) as fn:
            with self.assertRaisesRegex(ValueError, "No open PDF"):
                download(DOI, self.folder)
            self.assertEqual(fn.call_count, 1)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_reject_html_and_fallback(self):
        sample = b"%PDF-1.4\nstartxref\n200\n%%EOF\n"

        def fetch(url, path, *a):
            if "api.openalex.org" in url:
                path.write_text(
                    json.dumps(
                        {
                            "doi": DOI,
                            "locations": [
                                {"is_oa": True, "pdf_url": "https://example.org/" + p}
                                for p in ["a", "b"]
                            ],
                        }
                    )
                )
            else:
                path.write_bytes(sample if url.endswith("b") else b"<!doctype html>")

        with (
            patch("open_papers._fetch", side_effect=fetch) as fn,
            patch("open_papers.shutil.which", return_value=None),
        ):
            p = download(DOI, self.folder)
            self.assertEqual(p.read_bytes(), sample)
            with self.assertRaises(FileExistsError):
                download(DOI, self.folder)
            self.assertEqual(fn.call_count, 3)

    def test_mismatch(self):
        def fetch(url, path, *a):
            path.write_text(json.dumps({"doi": DOI + "x"}))

        with patch("open_papers._fetch", side_effect=fetch):
            with self.assertRaisesRegex(ValueError, "mismatch"):
                download(DOI, self.folder)
        self.assertEqual(list(self.folder.iterdir()), [])


class DirectPdfDownload(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("open_papers.shutil.which", return_value=None))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "downloads"
        self.url = "https://arxiv.org/pdf/2401.12599"
        self.name = (
            "arxiv.org_pdf_2401.12599-"
            + hashlib.sha256(self.url.encode()).hexdigest()[:12]
            + ".pdf"
        )

    def test_success_reuses_fetch_and_publishes_atomically(self):
        seen = []

        def run(args, **kwargs):
            seen.append(args)
            output_path(args).write_bytes(SAMPLE_PDF)
            return subprocess.CompletedProcess(
                args, 0, stdout=b"200 ", stderr=b""
            )

        with patch("open_papers.subprocess.run", side_effect=run) as fn:
            target = download_url(self.url, self.folder, timeout=30)
            self.assertEqual(target, self.folder / self.name)
            self.assertEqual(target.read_bytes(), SAMPLE_PDF)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(self.folder.iterdir()), [target])
            args = seen[0]
            self.assertEqual(args[0], "curl")
            self.assertEqual(args[args.index("--proto") + 1], "=https")
            self.assertEqual(args[args.index("--max-filesize") + 1], str(MAX_PDF))
            self.assertEqual(args[-1], self.url)
            with self.assertRaises(FileExistsError):
                download_url(self.url, self.folder)
            self.assertEqual(fn.call_count, 1)
        # The same URL in another folder produces the same deterministic name.
        other = self.root / "other"
        with patch("open_papers.subprocess.run", side_effect=curl_file(SAMPLE_PDF)):
            second = download_url(self.url, other)
        self.assertEqual(second.name, self.name)

    def test_follows_https_redirect_and_rejects_downgrade(self):
        final = "https://cdn.example.org/files/paper.pdf"
        calls = []

        def run(args, **kwargs):
            calls.append(args[-1])
            if len(calls) == 1:
                return subprocess.CompletedProcess(
                    args, 0, stdout=f"302 {final}".encode(), stderr=b""
                )
            output_path(args).write_bytes(SAMPLE_PDF)
            return subprocess.CompletedProcess(args, 0, stdout=b"200 ", stderr=b"")

        with patch("open_papers.subprocess.run", side_effect=run):
            target = download_url(self.url, self.folder)
        self.assertEqual(target.name, self.name)
        self.assertEqual(calls, [self.url, final])

        downgrade = subprocess.CompletedProcess(
            ["curl"], 0, stdout=b"302 http://example.org/paper.pdf", stderr=b""
        )
        denied = self.root / "denied"
        with patch("open_papers.subprocess.run", return_value=downgrade) as fn:
            with self.assertRaisesRegex(ValueError, "public HTTPS URL"):
                download_url(self.url, denied)
            self.assertEqual(fn.call_count, 1)
        self.assertEqual(list(denied.iterdir()), [])

    def test_too_many_redirects(self):
        redirect = subprocess.CompletedProcess(
            ["curl"], 0, stdout=b"302 https://example.org/next", stderr=b""
        )
        with patch("open_papers.subprocess.run", return_value=redirect) as fn:
            with self.assertRaisesRegex(ValueError, "Too many redirects"):
                download_url("https://example.org/start", self.folder)
            self.assertEqual(fn.call_count, 5)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_rejects_non_https_and_local_paths(self):
        bad = [
            "http://arxiv.org/pdf/2401.12599",
            "ftp://example.org/paper.pdf",
            "file:///etc/passwd",
            "/etc/passwd",
            "C:\\paper.pdf",
            "arxiv.org/pdf/2401.12599",
            "https://localhost/paper.pdf",
            "https://127.0.0.1/paper.pdf",
            "https://example.org:8443/paper.pdf",
            "https://user:pass@example.org/paper.pdf",
            "https://example.org/a b.pdf",
            "https://example.org/\npaper.pdf",
            "",
            None,
            Path("/etc/passwd"),
        ]
        with patch("open_papers.subprocess.run") as fn:
            for value in bad:
                with self.subTest(value=value):
                    with self.assertRaisesRegex(ValueError, "public HTTPS URL"):
                        download_url(value, self.folder)
            fn.assert_not_called()
        self.assertFalse(self.folder.exists())

    def test_url_filename_is_sanitized(self):
        url = "https://example.org/a%20b/../evil.pdf?token=1"
        expected = (
            "example.org_a_20b_.._evil.pdf-"
            + hashlib.sha256(url.encode()).hexdigest()[:12]
            + ".pdf"
        )
        with patch("open_papers.subprocess.run", side_effect=curl_file(SAMPLE_PDF)):
            target = download_url(url, self.folder)
        self.assertEqual(target.name, expected)
        self.assertEqual(target.resolve().parent, self.folder.resolve())
        self.assertEqual(list(self.folder.iterdir()), [target])

    def test_rejects_non_pdf_and_incomplete_pdf(self):
        with patch(
            "open_papers.subprocess.run",
            side_effect=curl_file(b"<!doctype html>"),
        ):
            with self.assertRaisesRegex(ValueError, "Expected a PDF"):
                download_url(self.url, self.folder)
        self.assertEqual(list(self.folder.iterdir()), [])

        with patch(
            "open_papers.subprocess.run",
            side_effect=curl_file(b"%PDF-1.4\nno trailer"),
        ):
            with self.assertRaisesRegex(ValueError, "Incomplete PDF"):
                download_url(self.url, self.folder)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_pdfinfo_failure(self):
        def run(args, **kwargs):
            if args[0] == "pdfinfo":
                raise subprocess.CalledProcessError(1, args)
            output_path(args).write_bytes(SAMPLE_PDF)
            return subprocess.CompletedProcess(args, 0, stdout=b"200 ", stderr=b"")

        with (
            patch("open_papers.shutil.which", return_value="/usr/bin/pdfinfo"),
            patch("open_papers.subprocess.run", side_effect=run) as fn,
        ):
            with self.assertRaisesRegex(ValueError, "pdfinfo"):
                download_url(self.url, self.folder)
            self.assertEqual(fn.call_args_list[1].args[0][0], "pdfinfo")
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_oversize_response_rejected(self):
        payload = b"%PDF-1.4\n" + b"x" * 64

        def run(args, **kwargs):
            self.assertEqual(args[args.index("--max-filesize") + 1], "16")
            output_path(args).write_bytes(payload)
            return subprocess.CompletedProcess(args, 0, stdout=b"200 ", stderr=b"")

        with (
            patch("open_papers.MAX_PDF", 16),
            patch("open_papers.subprocess.run", side_effect=run) as fn,
        ):
            with self.assertRaisesRegex(OSError, "exceeds 16 bytes"):
                download_url(self.url, self.folder)
            self.assertEqual(fn.call_count, 1)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_curl_failure_timeout_and_http_error(self):
        failure = subprocess.CompletedProcess(["curl"], 63, stdout=b"", stderr=b"")
        with patch("open_papers.subprocess.run", return_value=failure):
            with self.assertRaisesRegex(OSError, "curl 63"):
                download_url(self.url, self.folder)
        self.assertEqual(list(self.folder.iterdir()), [])

        def slow(*args, **kwargs):
            raise subprocess.TimeoutExpired("curl", 1)

        with patch("open_papers.subprocess.run", side_effect=slow):
            with self.assertRaisesRegex(TimeoutError, "timed out"):
                download_url(self.url, self.folder, timeout=1)
        self.assertEqual(list(self.folder.iterdir()), [])

        with patch(
            "open_papers.subprocess.run",
            side_effect=curl_file(b"not found", status="404"),
        ):
            with self.assertRaisesRegex(OSError, "returned HTTP 404"):
                download_url(self.url, self.folder)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_existing_target_low_disk_and_symlink(self):
        self.folder.mkdir(parents=True)
        target = self.folder / self.name
        target.write_bytes(b"existing")
        with patch("open_papers.subprocess.run") as fn:
            with self.assertRaises(FileExistsError):
                download_url(self.url, self.folder)
            fn.assert_not_called()
        self.assertEqual(target.read_bytes(), b"existing")

        links = self.root / "links"
        links.mkdir()
        (links / self.name).symlink_to(target)
        with patch("open_papers.subprocess.run") as fn:
            with self.assertRaises(FileExistsError):
                download_url(self.url, links)
            fn.assert_not_called()

        low = SimpleNamespace(free=1)
        with (
            patch("open_papers.shutil.disk_usage", return_value=low),
            patch("open_papers.subprocess.run") as fn,
        ):
            with self.assertRaisesRegex(OSError, "Low disk space"):
                download_url(self.url, self.root / "lowdisk")
            fn.assert_not_called()
