"""Real-catalog fixtures for ISBN, edition, format, and author selection."""

import contextlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent_service
import download_jobs
import federation
import zlib3


class RealCatalogSelectionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "zlib3.db"
        self.downloads = self.root / "downloads"
        self.rows = [
            (
                1,
                "aacid__zlib3_records__1",
                "Dune",
                "Frank Herbert",
                "1965",
                "english",
                "epub",
                "1" * 32,
                100,
                json.dumps(["978-0-441-01359-3"]),
                "",
            ),
            (
                2,
                "aacid__zlib3_records__2",
                "Dune",
                "Frank Herbert",
                "1965",
                "english",
                "pdf",
                "2" * 32,
                100,
                json.dumps(["9780441013593"]),
                "",
            ),
            (
                3,
                "aacid__zlib3_records__3",
                "Dune Messiah",
                "Frank Herbert",
                "1969",
                "english",
                "epub",
                "3" * 32,
                100,
                json.dumps(["9780593098233"]),
                "",
            ),
        ]
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.executescript(zlib3.CREATE)
            db.executemany("insert into books values(?,?,?,?,?,?,?,?,?,?,?)", self.rows)
            db.executescript(zlib3.INDEX)
        zlib3.build_isbn_index(self.db)
        mapping = self.db.with_name("zlib3_files.db")
        with contextlib.closing(sqlite3.connect(mapping)) as db, db:
            db.executescript(
                """
                create table releases(stamp text primary key,name text,btih text);
                create table links(zlibrary_id integer primary key,file_aacid text,md5 text,stamp text);
                """
            )
            db.execute(
                "insert into releases values(?,?,?)",
                ("20230808T051503Z", "release.torrent", "b" * 40),
            )
            for row in self.rows:
                db.execute(
                    "insert into links values(?,?,?,?)",
                    (
                        row[0],
                        f"aacid__zlib3_files__test__{row[0]}",
                        row[7],
                        "20230808T051503Z",
                    ),
                )
        self.enterContext(patch.object(zlib3, "DB", self.db))
        self.enterContext(
            patch.dict(federation.DATABASES, {"zlib3": self.db})
        )
        self.store = download_jobs.JobStore(
            state_dir=self.root / "state", download_dir=self.downloads
        )
        self.addCleanup(self.store.close, True, 5)
        self.service = agent_service.AgentService(self.store)

    def fake_download(self, name="chosen.epub"):
        target = self.downloads / name
        seen = []

        def run(path, hit, folder, timeout):
            seen.append(dict(hit))
            folder.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"%PDF-real-fixture")
            return target

        return target, seen, run

    def test_isbn_auto_selects_preferred_format_and_resolves_mapping(self):
        target, seen, run = self.fake_download()
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch.object(agent_service.shutil, "which", return_value="/usr/bin/aria2c")
            )
            stack.enter_context(
                patch.object(agent_service, "cached_manifest", return_value=self.root / "fake.torrent")
            )
            stack.enter_context(
                patch.object(agent_service.retrieval, "download", side_effect=run)
            )
            result = self.service.get_book(isbn="978-0-441-01359-3")
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["result"]["md5"], "1" * 32)
        self.assertEqual(seen[0]["source_id"], "zlib3:1")
        self.assertEqual(job["path"], str(target.resolve()))

    def test_name_lookup_requires_selection_among_edition_and_sequel(self):
        result = self.service.get_book(query="Dune", author="Frank Herbert")
        self.assertEqual(result["status"], "needs_selection")
        self.assertEqual(
            {candidate["title"] for candidate in result["candidates"]},
            {"Dune", "Dune Messiah"},
        )
        self.assertEqual(self.store.list(), [])

    def test_unique_title_auto_selects_real_index_mapping(self):
        target, seen, run = self.fake_download("messiah.epub")
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch.object(agent_service.shutil, "which", return_value="/usr/bin/aria2c")
            )
            stack.enter_context(
                patch.object(agent_service, "cached_manifest", return_value=self.root / "fake.torrent")
            )
            stack.enter_context(
                patch.object(agent_service.retrieval, "download", side_effect=run)
            )
            result = self.service.get_book(
                title="Dune Messiah", author="Frank Herbert"
            )
            job = self.store.wait(result["job"]["id"], 5)
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["result"]["md5"], "3" * 32)
        self.assertEqual(seen[0]["source_id"], "zlib3:3")

    def test_isbn10_query_finds_indexed_isbn13_row(self):
        result = self.service.search_books(isbn="0-441-01359-7")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            {candidate["source_id"] for candidate in result["candidates"]},
            {"zlib3:1", "zlib3:2"},
        )
        self.assertTrue(all(candidate["isbn"] == "9780441013593" for candidate in result["candidates"]))


if __name__ == "__main__":
    unittest.main()
