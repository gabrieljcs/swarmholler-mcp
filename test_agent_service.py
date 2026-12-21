import contextlib
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import agent_service
import crossref
import download_jobs
import federation
import isbn_lookup
import job_control
import kindle
import open_papers
import paper_search
import papers
import scry_lookup
import zlib3

DOI = "10.21105/joss.00024"
VALID_PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\nstartxref\n9\n%%EOF\n"


def oa_row(
    title="Attention Is All You Need",
    *,
    doi="10.48550/arxiv.1706.03762",
    is_oa=True,
    author="Ashish Vaswani",
    year=2017,
    source_id="openalex:W1",
    pdf_url="https://example.org/paper.pdf",
):
    return {
        "title": title,
        "author": author,
        "year": year,
        "doi": doi,
        "is_open_access": is_oa,
        "pdf_url": pdf_url if is_oa else None,
        "pdf_urls": [pdf_url] if is_oa and pdf_url else [],
        "url": "https://doi.org/" + doi if doi else None,
        "source_id": source_id,
        "release": None,
    }


def crossref_row(
    title="Crossref Paper",
    *,
    doi=DOI,
    pdf_url="https://example.org/crossref.pdf",
):
    return {
        "title": title,
        "author": "A. Author",
        "year": 2024,
        "doi": doi,
        "is_open_access": bool(pdf_url),
        "pdf_url": pdf_url,
        "pdf_urls": [pdf_url] if pdf_url else [],
        "url": "https://doi.org/" + doi,
        "source_id": "crossref:" + doi,
        "source": "crossref",
    }


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = download_jobs.JobStore(
            state_dir=self.root / "state",
            download_dir=self.root / "downloads",
            max_workers=2,
        )
        self.addCleanup(self.store.close, True, 5)
        self.service = agent_service.AgentService(self.store)
        self.service._local_available = set()
        # Keep unit tests offline by default; individual tests override these.
        self.enterContext(patch.object(crossref, "lookup", return_value=None))
        self.enterContext(patch.object(crossref, "search", return_value=[]))
        self.enterContext(
            patch.object(agent_service.AgentService, "_scry_configured", return_value=False)
        )

    def book_row(
        self,
        *,
        md5="a" * 32,
        source_id="zlib3:1",
        fmt="epub",
        title="Dune",
        author="Frank Herbert",
        **extra,
    ):
        row = {
            "title": title,
            "author": author,
            "year": "1965",
            "lang": "en",
            "format": fmt,
            "md5": md5,
            "source_id": source_id,
            "btih": "b" * 40,
            "name": "release.torrent",
        }
        row.update(extra)
        return row

    def fake_book_download(self, name="book.epub"):
        target = self.service.downloads / name
        seen = []

        def run(path, hit, folder, timeout):
            seen.append(dict(hit))
            folder.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-fake")
            return target

        return target, seen, run

    def book_patches(self, rows, *, formats=None, stack=None):
        stack = stack or contextlib.ExitStack()
        stack.enter_context(patch.object(federation, "local", return_value=rows))
        stack.enter_context(
            patch.object(federation, "enrich", side_effect=lambda values, search: values)
        )
        stack.enter_context(patch.object(federation, "sources", return_value=rows))
        stack.enter_context(
            patch.object(
                agent_service, "cached_manifest", return_value=self.root / "fake.torrent"
            )
        )
        target, seen, run = self.fake_book_download()
        stack.enter_context(patch.object(agent_service.retrieval, "download", side_effect=run))
        stack.enter_context(
            patch.object(agent_service.shutil, "which", return_value="/usr/bin/aria2c")
        )
        return stack, target, seen

    # -- status ---------------------------------------------------------
    def test_library_status_reports_readiness_and_kindle_without_secrets(self):
        with (
            patch.object(
                agent_service.inventory,
                "report",
                return_value={"catalogs": {"zlib3": 3}},
            ),
            patch.object(
                kindle,
                "kindle_status",
                return_value={"configured": False, "password_set": False},
            ),
            patch.object(
                agent_service.shutil, "which", side_effect=lambda name: "/bin/" + name
            ),
        ):
            result = self.service.library_status()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["catalogs"], {"zlib3": 3})
        self.assertTrue(result["readiness"]["aria2c"])
        self.assertEqual(result["kindle"]["configured"], False)

    # -- book search ----------------------------------------------------
    def test_search_books_normalizes_candidates(self):
        self.service._local_available = {"zlib3"}
        rows = [self.book_row()]
        with patch.object(federation, "local", return_value=rows) as local, patch.object(
            federation, "enrich", side_effect=lambda values, search: values
        ):
            result = self.service.search_books(query="Dune")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(local.call_args.args[1], "zlib3")
        candidate = result["candidates"][0]
        self.assertEqual(candidate["title"], "Dune")
        self.assertTrue(candidate["can_fetch"])
        self.assertEqual(candidate["download_id"], "zlib3:1")
        self.assertEqual(candidate["format"], "epub")

    def test_search_books_does_not_send_books_to_arxiv_only(self):
        self.service._local_available = {"arxiv"}
        with patch.object(federation, "local") as local:
            result = self.service.search_books(query="Dune")
        local.assert_not_called()
        self.assertEqual(result["status"], "no_results")
        self.assertIn("No local book catalogs", result["notes"][0])

    def test_search_books_isbn_is_exact_and_validated(self):
        self.service._local_available = {"zlib3"}
        row = self.book_row()
        with patch.object(zlib3, "search", return_value=[row]) as search, patch.object(
            federation, "enrich", side_effect=lambda values, search: values
        ):
            result = self.service.search_books(isbn="978-0-262-03384-8")
        self.assertEqual(result["status"], "ok")
        search.assert_called_once_with("978-0-262-03384-8", limit=5)
        self.assertEqual(result["candidates"][0]["isbn"], "9780262033848")
        self.assertEqual(result["candidates"][0]["match"], "isbn")

        with patch.object(zlib3, "search") as search:
            bad = self.service.search_books(isbn="9780262033849")
        self.assertEqual(bad["status"], "error")
        self.assertIn("check digit", bad["message"])
        search.assert_not_called()

    def test_search_books_recognizes_bare_isbn_in_query(self):
        self.service._local_available = {"zlib3"}
        row = self.book_row(isbns=["9780262033848"])
        with patch.object(zlib3, "search", return_value=[row]) as search, patch.object(
            federation, "enrich", side_effect=lambda values, search: values
        ):
            result = self.service.search_books(query="9780262033848")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(search.call_count, 1)
        self.assertEqual(search.call_args.args[0], "9780262033848")

    def test_online_scry_failure_is_a_note_not_a_crash(self):
        with patch.object(
            federation, "remote", side_effect=SystemExit("Set SCRY_API_KEY")
        ):
            result = self.service.search_books(query="Dune", online=True)
        self.assertEqual(result["status"], "no_results")
        self.assertTrue(any("not configured" in note for note in result["notes"]))

    # -- book auto-selection and jobs ----------------------------------
    def test_get_book_one_work_starts_job_and_polls(self):
        self.service._local_available = {"zlib3"}
        rows = [self.book_row()]
        with contextlib.ExitStack() as stack:
            stack, target, seen = self.book_patches(rows, stack=stack)
            result = self.service.get_book(query="Dune")
            self.assertIn(result["status"], {"queued", "running", "done"})
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        self.assertEqual(seen[0]["md5"], "a" * 32)
        self.assertEqual(job["path"], str(target.resolve()))
        with patch.object(agent_service.shutil, "which", return_value="/usr/bin/aria2c"):
            status = self.service.get_download(job["id"])
        self.assertEqual(status["status"], "done")
        self.assertTrue(status["job"]["file_exists"])

    def test_get_book_picks_preferred_format_for_same_work(self):
        self.service._local_available = {"zlib3"}
        rows = [
            self.book_row(
                md5="1" * 32, source_id="zlib3:1", fmt="pdf", title="Dune"
            ),
            self.book_row(
                md5="2" * 32, source_id="zlib3:2", fmt="epub", title="Dune"
            ),
        ]
        with contextlib.ExitStack() as stack:
            stack, target, seen = self.book_patches(rows, stack=stack)
            result = self.service.get_book(query="Dune")
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["result"]["md5"], "2" * 32)
        self.assertEqual(seen[0]["md5"], "2" * 32)

    def test_get_book_format_filter_changes_selection(self):
        self.service._local_available = {"zlib3"}
        rows = [
            self.book_row(md5="1" * 32, source_id="zlib3:1", fmt="pdf"),
            self.book_row(md5="2" * 32, source_id="zlib3:2", fmt="epub"),
        ]
        with contextlib.ExitStack() as stack:
            stack, target, seen = self.book_patches(rows, stack=stack)
            result = self.service.get_book(query="Dune", format="pdf")
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["result"]["md5"], "1" * 32)

    def test_get_book_distinct_works_needs_selection(self):
        self.service._local_available = {"zlib3"}
        rows = [
            self.book_row(md5="1" * 32, source_id="zlib3:1", title="Dune"),
            self.book_row(md5="2" * 32, source_id="zlib3:2", title="Dune Messiah"),
        ]
        with contextlib.ExitStack() as stack:
            stack, _, _ = self.book_patches(rows, stack=stack)
            result = self.service.get_book(query="Dune")
        self.assertEqual(result["status"], "needs_selection")
        self.assertEqual(len(result["candidates"]), 2)
        self.assertEqual(self.store.list(), [])

    def test_get_book_reports_unfetchable_and_bad_format(self):
        self.service._local_available = {"zlib3"}
        unfetchable = self.book_row(md5="", source_id="zlib3:9")
        unfetchable.pop("btih")
        with patch.object(federation, "local", return_value=[unfetchable]), patch.object(
            federation, "enrich", side_effect=lambda values, search: values
        ):
            result = self.service.get_book(query="Dune")
        self.assertEqual(result["status"], "no_fetchable_copy")

        rows = [self.book_row(fmt="pdf")]
        with patch.object(federation, "local", return_value=rows), patch.object(
            federation, "enrich", side_effect=lambda values, search: values
        ):
            result = self.service.get_book(query="Dune", format="epub")
        self.assertEqual(result["status"], "format_unavailable")
        self.assertIn("pdf", result["message"])

    def test_get_book_isbn_auto_selects_even_with_different_titles(self):
        self.service._local_available = {"zlib3"}
        rows = [
            self.book_row(
                md5="1" * 32,
                source_id="zlib3:1",
                fmt="pdf",
                isbns=["9780262033848"],
            ),
            self.book_row(
                md5="2" * 32,
                source_id="zlib3:2",
                fmt="epub",
                title="Introduction to Algorithms, 3rd ed.",
                isbns=["9780262033848"],
            ),
        ]
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch.object(zlib3, "search", return_value=rows)
            )
            stack.enter_context(
                patch.object(
                    federation, "enrich", side_effect=lambda values, search: values
                )
            )
            stack.enter_context(patch.object(federation, "sources", return_value=rows))
            stack.enter_context(
                patch.object(agent_service, "cached_manifest", return_value=self.root / "x")
            )
            target, seen, run = self.fake_book_download()
            stack.enter_context(
                patch.object(agent_service.retrieval, "download", side_effect=run)
            )
            stack.enter_context(
                patch.object(agent_service.shutil, "which", return_value="/usr/bin/aria2c")
            )
            result = self.service.get_book(isbn="978-0-262-03384-8")
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["result"]["md5"], "2" * 32)
        self.assertEqual(result["candidate"]["isbn"], "9780262033848")

    def test_download_book_rejects_unknown_mapping(self):
        rows = [self.book_row()]
        with patch.object(federation, "sources", return_value=rows), patch.object(
            agent_service.shutil, "which", return_value="/usr/bin/aria2c"
        ):
            result = self.service.download_book("a" * 32, "zlib3:other")
        self.assertEqual(result["status"], "error")
        self.assertIn("No unique local mapping", result["message"])
        self.assertEqual(self.store.list(), [])

    def test_download_book_accepts_identical_duplicate_shard_mappings(self):
        row = self.book_row()
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch.object(federation, "sources", return_value=[row, dict(row)])
            )
            stack.enter_context(
                patch.object(agent_service.shutil, "which", return_value="/usr/bin/aria2c")
            )
            stack.enter_context(
                patch.object(agent_service, "cached_manifest", return_value=self.root / "x")
            )
            target, seen, run = self.fake_book_download()
            stack.enter_context(
                patch.object(agent_service.retrieval, "download", side_effect=run)
            )
            result = self.service.download_book("a" * 32, "zlib3:1")
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        self.assertEqual(len(seen), 1)

    def test_format_filter_overfetches_before_limit(self):
        self.service._local_available = {"zlib3"}
        rows = [
            self.book_row(md5="1" * 32, source_id="zlib3:1", fmt="pdf"),
            self.book_row(md5="2" * 32, source_id="zlib3:2", fmt="pdf"),
            self.book_row(md5="3" * 32, source_id="zlib3:3", fmt="epub"),
        ]

        def local(book_search, catalog, q, title, author, offset, limit):
            return rows[:limit]

        with (
            patch.object(federation, "local", side_effect=local),
            patch.object(
                federation, "enrich", side_effect=lambda values, search: values
            ),
        ):
            result = self.service.search_books(
                query="Dune", format="epub", limit=2
            )
            missing = self.service.search_books(
                query="Dune", format="azw3", limit=2
            )
        self.assertEqual(result["status"], "ok")
        self.assertEqual([c["format"] for c in result["candidates"]], ["epub"])
        self.assertEqual(missing["status"], "format_unavailable")
        self.assertIn("pdf", missing["message"])
        self.assertIn("epub", missing["message"])

    def test_format_filter_paginates_beyond_initial_window(self):
        self.service._local_available = {"zlib3"}
        rows = [
            self.book_row(md5=f"{i:032x}", source_id=f"zlib3:{i}", fmt="pdf")
            for i in range(1, 51)
        ] + [
            self.book_row(md5=f"{i:032x}", source_id=f"zlib3:{i}", fmt="epub")
            for i in range(51, 61)
        ]

        def local(book_search, catalog, q, title, author, offset, limit):
            return rows[:limit]

        with (
            patch.object(federation, "local", side_effect=local),
            patch.object(
                federation, "enrich", side_effect=lambda values, search: values
            ),
        ):
            result = self.service.search_books(
                query="Dune", format="epub", limit=5, offset=5
            )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            [candidate["source_id"] for candidate in result["candidates"]],
            [f"zlib3:{i}" for i in range(56, 61)],
        )

    def test_malformed_torrent_timeout_is_tolerated(self):
        self.service._local_available = {"zlib3"}
        rows = [self.book_row()]
        with contextlib.ExitStack() as stack:
            stack, target, seen = self.book_patches(rows, stack=stack)
            stack.enter_context(
                patch.dict(os.environ, {"SWARMHOLLER_TIMEOUT": "10m"})
            )
            result = self.service.get_book(query="Dune")
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")

    # -- paper discovery ------------------------------------------------
    def test_search_papers_doi_merges_open_access_route(self):
        with (
            patch.object(paper_search, "lookup", return_value=oa_row(doi=DOI)),
            patch.object(federation, "local", return_value=[]),
        ):
            result = self.service.search_papers(doi=DOI)
        self.assertEqual(result["status"], "ok")
        candidate = result["candidates"][0]
        self.assertTrue(candidate["can_fetch"])
        self.assertEqual(candidate["methods"], ["open_access"])
        self.assertEqual(candidate["doi"], DOI)

    def test_search_papers_merges_arxiv_and_openalex_twin(self):
        self.service._local_available = {"arxiv"}
        local_row = {
            "title": "Attention Is All You Need",
            "author": "Ashish Vaswani",
            "year": 2017,
            "source_id": "arxiv:1706.03762",
            "url": "https://arxiv.org/abs/1706.03762",
            "pdf_url": "https://arxiv.org/pdf/1706.03762",
        }
        with (
            patch.object(federation, "local", return_value=[local_row]),
            patch.object(
                federation,
                "enrich",
                side_effect=lambda values, search: values,
            ),
            patch.object(paper_search, "search", return_value=[oa_row()]),
        ):
            result = self.service.search_papers(query="attention")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["candidates"]), 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["arxiv_id"], "1706.03762")
        self.assertEqual(candidate["doi"], "10.48550/arxiv.1706.03762")
        self.assertIn("arxiv", candidate["methods"])
        self.assertIn("open_access", candidate["methods"])

    def test_paper_merge_handles_year_type_and_preprint_year_differences(self):
        arxiv = self.service._local_paper_candidate(
            {
                "title": "Attention Is All You Need",
                "author": "Ashish Vaswani",
                "year": 2016,
                "source_id": "arxiv:1706.03762",
                "url": "https://arxiv.org/abs/1706.03762",
                "pdf_url": "https://arxiv.org/pdf/1706.03762",
            }
        )
        online = self.service._openalex_candidate(
            oa_row(year=2017, source_id="openalex:W9")
        )
        merged = self.service._merge_paper_candidates([arxiv], [online])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["arxiv_id"], "1706.03762")
        self.assertEqual(merged[0]["doi"], "10.48550/arxiv.1706.03762")

        iacr = self.service._local_paper_candidate(
            {
                "title": "A Local IACR Paper",
                "author": "A. Author",
                "year": "2024",
                "source_id": "iacr:2024/123",
                "url": "https://eprint.iacr.org/2024/123",
            }
        )
        online_iacr = self.service._openalex_candidate(
            oa_row(
                title="A Local IACR Paper",
                author="A. Author",
                year=2024,
                source_id="openalex:W10",
                doi="10.1/iacr",
            )
        )
        merged = self.service._merge_paper_candidates([iacr], [online_iacr])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["iacr_id"], "2024/123")

    def test_search_papers_reports_openalex_error_when_no_local(self):
        with (
            patch.object(paper_search, "search", side_effect=OSError("offline")),
            patch.object(federation, "local"),
        ):
            result = self.service.search_papers(query="anything", online=True)
        self.assertEqual(result["status"], "error")
        self.assertIn("offline", result["message"])

    def test_search_papers_offline_only_does_not_call_openalex(self):
        with patch.object(paper_search, "search") as search:
            result = self.service.search_papers(query="anything", online=False)
        search.assert_not_called()
        self.assertEqual(result["status"], "no_results")

    def test_get_paper_ambiguous_title_needs_selection(self):
        with (
            patch.object(
                paper_search,
                "search",
                return_value=[
                    oa_row(title="First Paper", doi="10.1/first", source_id="openalex:W1"),
                    oa_row(title="Second Paper", doi="10.1/second", source_id="openalex:W2"),
                ],
            ),
            patch.object(federation, "local"),
        ):
            result = self.service.get_paper(query="paper")
        self.assertEqual(result["status"], "needs_selection")
        self.assertEqual(len(result["candidates"]), 2)
        self.assertEqual(self.store.list(), [])

    def test_scry_rejection_is_not_reported_as_not_configured(self):
        with patch.object(
            federation,
            "remote",
            side_effect=scry_lookup.ScryRejected(
                "Scry rejected the query. Check your account and search terms."
            ),
        ):
            result = self.service.search_books(query="Dune", online=True)
        self.assertEqual(result["status"], "no_results")
        self.assertFalse(any("not configured" in note for note in result["notes"]))
        self.assertTrue(any("Scry rejected" in note for note in result["notes"]))

    def test_get_paper_doi_open_access_job(self):
        target = self.service.downloads / "paper.pdf"

        def download(doi, folder, timeout=60):
            folder.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-fake")
            return target

        with (
            patch.object(paper_search, "lookup", return_value=oa_row()),
            patch.object(federation, "local", return_value=[]),
            patch.object(open_papers, "download", side_effect=download),
        ):
            result = self.service.get_paper(doi=DOI)
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["result"]["doi"], DOI)
        self.assertEqual(job["result"]["methods"], ["open_access"])
        self.assertEqual(job["path"], str(target.resolve()))

    def test_get_paper_doi_falls_back_from_open_access_to_scimag(self):
        target = self.service.downloads / "scimag.pdf"

        def scimag_download(doi, folder, timeout=600):
            folder.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-fake")
            return target

        local_row = {
            "source_id": "scimag:1",
            "title": "Corner.py",
            "author": "Smith",
            "year": "2015",
            "doi": DOI,
            "md5": "c" * 32,
            "format": "pdf",
            "scimag_match": True,
        }
        with (
            patch.object(
                paper_search, "lookup", return_value=oa_row(title="Corner.py")
            ),
            patch.object(federation, "local", return_value=[local_row]),
            patch.object(
                federation, "enrich", side_effect=lambda values, search: values
            ),
            patch.object(
                open_papers, "download", side_effect=ValueError("No usable open PDF")
            ),
            patch.object(
                agent_service.scimag_fetch, "download", side_effect=scimag_download
            ),
        ):
            result = self.service.get_paper(doi=DOI)
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["result"]["methods"], ["open_access", "scimag"])
        self.assertEqual(job["path"], str(target.resolve()))

    def test_get_paper_closed_without_local_copy_is_unavailable(self):
        with (
            patch.object(
                paper_search, "lookup", return_value=oa_row(is_oa=False)
            ),
            patch.object(federation, "local", return_value=[]),
        ):
            result = self.service.get_paper(doi=DOI)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(self.store.list(), [])

    def test_get_paper_lookup_failure_without_local_is_error(self):
        with (
            patch.object(paper_search, "lookup", side_effect=OSError("offline")),
            patch.object(federation, "local", return_value=[]),
        ):
            result = self.service.get_paper(doi=DOI)
        self.assertEqual(result["status"], "error")
        self.assertIn("offline", result["message"])

    def test_get_paper_arxiv_starts_direct_job(self):
        target = self.service.downloads / "arxiv.pdf"

        def download_url(url, folder, timeout=60):
            self.assertEqual(url, "https://arxiv.org/pdf/1706.03762")
            folder.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-fake")
            return target

        with patch.object(open_papers, "download_url", side_effect=download_url):
            result = self.service.get_paper(arxiv_id="1706.03762v5")
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["title"], "arXiv:1706.03762")
        self.assertEqual(job["result"]["arxiv_id"], "1706.03762")
        self.assertEqual(job["path"], str(target.resolve()))

    def test_get_paper_iacr_prefers_local_pdf(self):
        local_pdf = self.root / "mirror" / "2024" / "123.pdf"
        local_pdf.parent.mkdir(parents=True)
        local_pdf.write_bytes(b"%PDF-local")
        with (
            patch.object(
                papers,
                "by_id",
                return_value={
                    "title": "Local Paper",
                    "author": "A. Author",
                    "year": "2024",
                    "local_path": str(local_pdf),
                },
            ),
            patch.object(open_papers, "_validate", return_value=None),
            patch.object(open_papers, "download_url") as url_fetch,
        ):
            result = self.service.get_paper(iacr_id="2024/123")
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        url_fetch.assert_not_called()
        self.assertEqual(job["filename"], "iacr-2024-123.pdf")
        self.assertEqual(
            Path(job["path"]).read_bytes(), b"%PDF-local"
        )

    # -- Kindle ---------------------------------------------------------
    def _done_job(self, *, outside=False):
        if outside:
            path = self.root / "outside.pdf"
        else:
            path = self.service.downloads / "book.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-ok")
        job = self.store.submit(
            kind="book",
            title="A Book: With Unsafe / Characters?",
            key="kindle:" + str(outside),
            run=lambda: path,
        )
        return self.store.wait(job["id"], 5)

    def test_send_to_kindle_is_explicit_idempotent_and_recorded(self):
        job = self._done_job()
        sent = {
            "sent": True,
            "destination": "r***@kindle.com",
            "sender": "m***@example.com",
            "filename": "A Book.pdf",
            "size_bytes": 8,
            "smtp_host": "smtp.example.com",
            "smtp_security": "starttls",
        }
        with patch.object(kindle, "send_to_kindle", return_value=sent) as send:
            first = self.service.send_to_kindle(job["id"])
            second = self.service.send_to_kindle(job["id"])
            third = self.service.send_to_kindle(job["id"], resend=True)
        self.assertEqual(first["status"], "sent")
        self.assertEqual(first["delivery"]["state"], "sent")
        self.assertEqual(second["status"], "already_sent")
        self.assertEqual(third["status"], "sent")
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args.args[0], str(self.service.downloads / "book.pdf"))
        self.assertEqual(send.call_args.args[1], job["title"])
        stored = self.store.get(job["id"])
        self.assertEqual(stored["delivery"]["state"], "sent")
        self.assertTrue(stored["delivery"]["sent"])

    def test_send_to_kindle_records_smtp_failure(self):
        job = self._done_job()
        with patch.object(
            kindle, "send_to_kindle", side_effect=kindle.KindleError("SMTP refused")
        ):
            result = self.service.send_to_kindle(job["id"])
        self.assertEqual(result["status"], "error")
        self.assertIn("SMTP refused", result["message"])
        stored = self.store.get(job["id"])
        self.assertEqual(stored["delivery"]["state"], "failed")
        self.assertIn("SMTP refused", stored["delivery"]["error"])

    def test_send_to_kindle_rejects_unfinished_and_outside_files(self):
        failed = self.store.submit(
            kind="book",
            title="Nope",
            key="failed",
            run=lambda: (_ for _ in ()).throw(ValueError("bad download")),
        )
        failed = self.store.wait(failed["id"], 5)
        with patch.object(kindle, "send_to_kindle") as send:
            result = self.service.send_to_kindle(failed["id"])
            outside = self._done_job(outside=True)
            blocked = self.service.send_to_kindle(outside["id"])
        self.assertEqual(result["status"], "not_ready")
        self.assertEqual(blocked["status"], "error")
        self.assertIn("outside", blocked["message"])
        send.assert_not_called()

    def test_send_to_kindle_unknown_job(self):
        result = self.service.send_to_kindle("0" * 12)
        self.assertEqual(result["status"], "not_found")

    def test_concurrent_send_to_kindle_only_sends_once(self):
        job = self._done_job()
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def send(path, title):
            calls.append(title)
            entered.set()
            release.wait(5)
            return {
                "sent": True,
                "destination": "r***@kindle.com",
                "sender": "m***@example.com",
                "filename": "A Book.pdf",
                "size_bytes": 8,
                "smtp_host": "smtp.example.com",
                "smtp_security": "starttls",
            }

        results = []

        def invoke():
            results.append(self.service.send_to_kindle(job["id"]))

        with patch.object(kindle, "send_to_kindle", side_effect=send):
            first = threading.Thread(target=invoke)
            first.start()
            self.assertTrue(entered.wait(5))
            second = threading.Thread(target=invoke)
            second.start()
            time.sleep(0.05)
            release.set()
            first.join(5)
            second.join(5)
        self.assertEqual(calls, [job["title"]])
        self.assertEqual(
            sorted(result["status"] for result in results),
            ["already_sent", "sent"],
        )

    # -- v0.2: pagination, discovery fallbacks, jobs, ISBN metadata ------
    def test_search_books_offset_paginates_merged_results(self):
        self.service._local_available = {"zlib3"}
        rows = [
            self.book_row(md5=str(i) * 32, source_id=f"zlib3:{i}")
            for i in range(1, 5)
        ]

        def local(book_search, catalog, q, title, author, offset, limit):
            return rows[:limit]

        with (
            patch.object(federation, "local", side_effect=local),
            patch.object(
                federation, "enrich", side_effect=lambda values, search: values
            ),
        ):
            result = self.service.search_books(query="Dune", limit=2, offset=2)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["offset"], 2)
        self.assertEqual(
            [candidate["source_id"] for candidate in result["candidates"]],
            ["zlib3:3", "zlib3:4"],
        )

    def test_search_papers_page_reaches_openalex_and_cache(self):
        with patch.object(
            paper_search,
            "search",
            return_value=[oa_row(title="Cached Paper")],
        ) as search:
            first = self.service.search_papers(query="cached", limit=3, page=2)
            second = self.service.search_papers(query="cached", limit=3, page=2)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(second["status"], "ok")
        self.assertEqual(search.call_count, 1)
        self.assertEqual(search.call_args.kwargs["page"], 2)
        self.assertEqual(first["page"], 2)
        self.assertEqual(len(first["candidates"]), 1)

    def test_search_papers_uses_local_offset_for_page(self):
        self.service._local_available = {"arxiv"}
        seen = []

        def local(book_search, catalog, q, title, author, offset, limit):
            seen.append((catalog, offset, limit))
            return []

        with (
            patch.object(federation, "local", side_effect=local),
            patch.object(paper_search, "search", return_value=[]),
        ):
            result = self.service.search_papers(
                query="offset", limit=3, page=2, online=True
            )
        self.assertEqual(result["status"], "no_results")
        self.assertIn(("arxiv", 3, 3), seen)

    def test_crossref_title_fallback_when_openalex_is_empty(self):
        with (
            patch.object(paper_search, "search", return_value=[]),
            patch.object(
                crossref,
                "search",
                return_value=[crossref_row(title="Crossref Only")],
            ) as search,
        ):
            result = self.service.search_papers(query="crossref only")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["candidates"][0]["source"], "Crossref")
        self.assertEqual(result["candidates"][0]["methods"], ["direct_pdf"])
        self.assertEqual(search.call_count, 1)

    def test_crossref_doi_fallback_fetches_a_direct_pdf(self):
        target = self.service.downloads / "crossref.pdf"

        def download_url(url, folder, timeout=60):
            self.assertEqual(url, "https://example.org/crossref.pdf")
            folder.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-fake")
            return target

        with (
            patch.object(paper_search, "lookup", return_value=None),
            patch.object(crossref, "lookup", return_value=crossref_row()),
            patch.object(federation, "local", return_value=[]),
            patch.object(open_papers, "download_url", side_effect=download_url),
        ):
            result = self.service.get_paper(doi=DOI)
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["result"]["methods"], ["direct_pdf"])
        self.assertEqual(result["candidate"]["methods"], ["direct_pdf"])
        self.assertEqual(job["path"], str(target.resolve()))

    def test_scry_journals_are_included_when_configured(self):
        scry_row = {
            "title": "A Scry Journal Paper",
            "author": "A. Author",
            "year": "2024",
            "doi": DOI,
            "source_id": "Scry",
            "record_id": "doi:" + DOI,
            "url": "https://doi.org/" + DOI,
            "scimag_match": True,
        }
        with (
            patch.object(agent_service.AgentService, "_scry_configured", return_value=True),
            patch.object(paper_search, "search", return_value=[]),
            patch.object(scry_lookup, "lookup", return_value=[scry_row]) as lookup,
            patch.object(
                federation, "enrich", side_effect=lambda values, search: values
            ),
        ):
            result = self.service.search_papers(query="scry journal")
        self.assertEqual(result["status"], "ok")
        candidate = result["candidates"][0]
        self.assertEqual(candidate["source"], "Scry")
        self.assertTrue(candidate["can_fetch"])
        self.assertEqual(candidate["methods"], ["scimag"])
        self.assertEqual(lookup.call_args.args[4], "journals")

    def test_scry_doi_rows_can_supply_a_local_route(self):
        scry_row = {
            "title": "Scry DOI Paper",
            "author": "A. Author",
            "year": "2024",
            "doi": DOI,
            "source_id": "Scry",
            "record_id": "doi:" + DOI,
            "url": "https://doi.org/" + DOI,
            "md5": "c" * 32,
            "scimag_match": True,
        }
        with (
            patch.object(agent_service.AgentService, "_scry_configured", return_value=True),
            patch.object(paper_search, "lookup", return_value=None),
            patch.object(federation, "local", return_value=[]),
            patch.object(scry_lookup, "lookup", return_value=[scry_row]) as lookup,
            patch.object(
                federation, "enrich", side_effect=lambda values, search: values
            ),
        ):
            result = self.service.search_papers(doi=DOI)
        self.assertEqual(result["status"], "ok")
        candidate = result["candidates"][0]
        self.assertTrue(candidate["can_fetch"])
        self.assertIn("scimag", candidate["methods"])
        self.assertEqual(lookup.call_args.args[0], DOI)
        self.assertEqual(lookup.call_args.args[4], "journals")

    def test_isbn_metadata_fallback_requires_selection(self):
        self.service._local_available = {"zlib3"}
        row = self.book_row(isbns=["9780441013593"])
        with (
            patch.object(zlib3, "search", return_value=[]),
            patch.object(federation, "remote", return_value=[]),
            patch.object(
                isbn_lookup,
                "lookup_isbn",
                return_value={"title": "Dune", "author": "Frank Herbert"},
            ) as openlibrary,
            patch.object(federation, "local", return_value=[row]),
            patch.object(
                federation, "enrich", side_effect=lambda values, search: values
            ),
        ):
            result = self.service.get_book(isbn="978-0-441-01359-3", online=True)
        self.assertEqual(result["status"], "needs_selection")
        self.assertEqual(result["candidates"][0]["match"], "isbn_metadata")
        self.assertIsNone(result["candidates"][0]["isbn"])
        self.assertEqual(result["candidates"][0]["requested_isbn"], "9780441013593")
        self.assertIn("Open Library", result["message"])
        openlibrary.assert_called_once_with("9780441013593")
        self.assertEqual(self.store.list(), [])

    def test_scry_isbn_only_requires_confirmation(self):
        self.service._local_available = {"zlib3"}
        row = self.book_row(
            title="A Different Edition",
            md5="f" * 32,
            source_id="Scry",
        )
        with (
            patch.object(zlib3, "search", return_value=[]),
            patch.object(federation, "remote", return_value=[row]),
            patch.object(
                federation, "enrich", side_effect=lambda values, search: values
            ),
        ):
            result = self.service.get_book(isbn="978-0-441-01359-3", online=True)
        self.assertEqual(result["status"], "needs_selection")
        candidate = result["candidates"][0]
        self.assertEqual(candidate["match"], "isbn_scry")
        self.assertIsNone(candidate["isbn"])
        self.assertEqual(candidate["requested_isbn"], "9780441013593")
        self.assertTrue(candidate["can_fetch"])
        self.assertEqual(self.store.list(), [])

    # -- v0.2: job waiting, progress, cancellation, recovery -------------
    def test_get_download_waits_and_reports_progress(self):
        target = self.service.downloads / "slow.pdf"
        release = threading.Event()
        started = threading.Event()

        def run():
            job_control.report_progress("halfway there", 42)
            started.set()
            release.wait(5)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-fake")
            return target

        job = self.store.submit(kind="paper", title="Slow", key="slow", run=run)
        self.assertTrue(started.wait(5))
        progress = self.service.get_download(job["id"])
        self.assertEqual(progress["status"], "running")
        self.assertEqual(progress["progress"]["message"], "halfway there")
        self.assertEqual(progress["progress"]["percent"], 42)
        timer = threading.Timer(0.1, release.set)
        timer.start()
        try:
            done = self.service.get_download(job["id"], wait_seconds=2)
        finally:
            timer.cancel()
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["job"]["path"], str(target.resolve()))

    def test_cancel_download_stops_a_running_job(self):
        started = threading.Event()

        def run():
            started.set()
            while True:
                job_control.check_cancelled()
                time.sleep(0.01)

        job = self.store.submit(kind="paper", title="Cancel me", key="cancel-run", run=run)
        self.assertTrue(started.wait(5))
        result = self.service.cancel_download(job["id"])
        self.assertEqual(result["status"], "cancelling")
        finished = self.store.wait(job["id"], 5)
        self.assertEqual(finished["state"], "cancelled")
        final = self.service.get_download(job["id"])
        self.assertEqual(final["status"], "cancelled")
        self.assertIsNone(finished["error"])

    def test_cancel_download_prevents_queued_job_from_running(self):
        store = download_jobs.JobStore(
            state_dir=self.root / "queue-state",
            download_dir=self.root / "queue-downloads",
            max_workers=1,
        )
        self.addCleanup(store.close, True, 5)
        service = agent_service.AgentService(store)
        release = threading.Event()
        started = threading.Event()
        queued_ran = []

        def blocking():
            started.set()
            release.wait(5)
            target = store.download_dir / "one.pdf"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-one")
            return target

        store.submit(kind="book", title="One", key="one", run=blocking)
        self.assertTrue(started.wait(5))
        queued = store.submit(
            kind="book",
            title="Two",
            key="two",
            run=lambda: queued_ran.append(1),
        )
        result = service.cancel_download(queued["id"])
        self.assertEqual(result["status"], "cancelled")
        release.set()
        self.assertEqual(store.wait(queued["id"], 5)["state"], "cancelled")
        self.assertEqual(queued_ran, [])

    def test_recover_interrupted_job_from_persisted_spec(self):
        state = self.root / "recover-state"
        jobs = state / "jobs"
        jobs.mkdir(parents=True)
        job_id = "a" * 12
        (jobs / f"{job_id}.json").write_text(
            json.dumps(
                {
                    "id": job_id,
                    "kind": "paper",
                    "title": "arXiv:1706.03762",
                    "state": "running",
                    "created_at": "2026-12-21T00:00:00+00:00",
                    "updated_at": "2026-12-21T00:00:00+00:00",
                    "spec": {
                        "type": "arxiv",
                        "arxiv_id": "1706.03762",
                        "url": "https://arxiv.org/pdf/1706.03762",
                    },
                    "request": {"arxiv_id": "1706.03762"},
                    "result": {"arxiv_id": "1706.03762"},
                }
            )
        )
        store = download_jobs.JobStore(
            state_dir=state, download_dir=self.root / "recover-downloads"
        )
        self.addCleanup(store.close, True, 5)
        service = agent_service.AgentService(store)
        target = store.download_dir / "arxiv.pdf"

        def download_url(url, folder, timeout=60):
            folder.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-recovered")
            return target

        with patch.object(open_papers, "download_url", side_effect=download_url):
            result = service.recover_interrupted()
            recovered = store.wait(job_id, 5)
            again = service.recover_interrupted()
        self.assertEqual(result["recovered"], [job_id])
        self.assertEqual(recovered["state"], "done")
        self.assertEqual(recovered["resume_attempts"], 1)
        self.assertEqual(again["recovered"], [])
        self.assertEqual(recovered["path"], str(target.resolve()))

    def test_resume_adopts_an_existing_verified_pdf(self):
        state = self.root / "adopt-state"
        jobs = state / "jobs"
        jobs.mkdir(parents=True)
        job_id = "b" * 12
        url = "https://arxiv.org/pdf/1706.03762"
        downloads = self.root / "adopt-downloads"
        target = open_papers.target_for_url(url, downloads).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(VALID_PDF)
        (jobs / f"{job_id}.json").write_text(
            json.dumps(
                {
                    "id": job_id,
                    "kind": "paper",
                    "title": "arXiv:1706.03762",
                    "state": "running",
                    "created_at": "2026-12-21T00:00:00+00:00",
                    "updated_at": "2026-12-21T00:00:00+00:00",
                    "spec": {
                        "type": "arxiv",
                        "arxiv_id": "1706.03762",
                        "url": url,
                    },
                }
            )
        )
        store = download_jobs.JobStore(state_dir=state, download_dir=downloads)
        self.addCleanup(store.close, True, 5)
        service = agent_service.AgentService(store)
        with (
            patch.object(open_papers.shutil, "which", return_value=None),
            patch.object(
                open_papers,
                "download_url",
                side_effect=AssertionError("should reuse the verified target"),
            ),
        ):
            result = service.recover_interrupted()
            recovered = store.wait(job_id, 5)
        self.assertEqual(result["recovered"], [job_id])
        self.assertEqual(recovered["state"], "done")
        self.assertEqual(recovered["path"], str(target))
        self.assertIn("already exists", recovered["progress_message"])


if __name__ == "__main__":
    unittest.main()
