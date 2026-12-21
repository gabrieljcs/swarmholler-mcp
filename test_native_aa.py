import gzip
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import native_aa as aa


class NativeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(aa, "DB", self.root / "test.db"))
        self.sample = {
            "_id": "md5:" + "c" * 32,
            "_source": {
                "file_unified_data": {
                    "title_best": "Algebra",
                    "author_best": "Noether",
                    "identifiers_unified": {"doi": ["10.1234/Test", "10.1234/alt"]},
                },
                "additional_SLOW_DATA_IMPORTS_FOR_DUMPS": {
                    "torrent_paths": [
                        {
                            "torrent_path": "foo.torrent",
                            "file_level1": "a.zip",
                            "file_level2": "b.pdf",
                            "byte_offset": 42,
                        }
                    ]
                },
            },
        }

    def shard(self, text):
        path = self.root / "data.gz"
        path.write_bytes(gzip.compress(text.encode()))
        return path

    def record(self, ident, **fields):
        return {
            "_id": "md5:" + ident * 32,
            "_source": {
                "file_unified_data": {
                    "title_best": f"Book {ident}",
                    "author_best": f"Author {ident}",
                    **fields,
                }
            },
        }

    def jsonl(self, *records):
        return self.shard("\n".join(json.dumps(r) for r in records) + "\n")

    def test_lookup(self):
        p = self.shard(json.dumps(self.sample) + "\n")
        self.assertEqual(aa.add(p), 1)
        self.assertEqual(aa.add(p), 0)
        hit = aa.search(title="alg*", author="Noether")[0]
        self.assertEqual(hit["md5"], "c" * 32)
        self.assertEqual(hit["torrent_paths"][0]["byte_offset"], 42)
        for term in (
            "https://doi.org/10.1234/TEST",
            "10.1234/ALT",
            "c" * 32,
            self.sample["_id"],
        ):
            self.assertEqual(aa.search(term), [hit])
        self.sample["_id"] = "doi:10.5666/abc"
        self.assertEqual(aa.add(self.shard(json.dumps([self.sample]))), 1)
        self.assertEqual(aa.search("10.5666/abc")[0]["md5"], "")
        self.assertEqual(len(aa.search("Algebra", offset=1)), 1)

    def test_rollback(self):
        bad = self.shard(json.dumps(self.sample) + "\n{")
        with self.assertRaises(ValueError):
            aa.add(bad)
        self.assertFalse(aa.DB.exists())
        aa.add(self.shard(json.dumps(self.sample)))
        self.sample["_id"] = "md5:" + "a" * 32
        with self.assertRaises(ValueError):
            aa.add(self.shard(json.dumps(self.sample) + "\n{"))
        self.assertEqual(len(aa.search("Algebra")), 1)

    def test_hash_bound_links(self):
        src = self.sample["_source"]
        del src["additional_SLOW_DATA_IMPORTS_FOR_DUMPS"]
        src["file_unified_data"]["classifications_unified"] = {
            "torrent": ["a/demo.torrent", "a/other.torrent"]
        }
        src["source_records"] = [
            {
                "source_type": "lgli_file",
                "source_record": {"md5": "c" * 32, "scimag_id": 2430694},
            },
            {
                "source_type": "lgli_file",
                "source_record": {"md5": "b" * 32, "scimag_id": 123},
            },
            {
                "source_type": "aac_zlib3_book",
                "source_record": {
                    "md5": "c" * 32,
                    "file_data_folder": "demo",
                    "file_aacid": "chosen",
                },
            },
            {
                "source_type": "aac_zlib3_book",
                "source_record": {
                    "md5_reported": "c" * 32,
                    "file_data_folder": "other",
                    "file_aacid": "not-verified",
                },
            },
        ]
        aa.add(self.shard(json.dumps(self.sample)))
        row = aa.search("c" * 32)[0]
        self.assertEqual(row["scimag_id"], 2430694)
        self.assertEqual(
            [t["file_level1"] for t in row["torrent_paths"]], ["chosen", ""]
        )

    def test_independent_shards(self):
        for idx in range(2):
            f = self.root / f"aarecords_journals__{idx}.json.gz"
            self.sample["_id"] = "md5:" + str(idx) * 32
            f.write_bytes(gzip.compress(json.dumps(self.sample).encode() + b"\n"))
            self.assertEqual(aa.import_shard(f), 1)
        self.assertEqual(len(aa.search("Algebra")), 2)
        self.assertEqual(aa.search("Algebra", offset=1, limit=1)[0]["md5"], "1" * 32)
        self.assertEqual(len(aa.search("10.1234/alt")), 2)
        self.assertEqual(len(aa.search("0" * 32)), 1)
        f = self.root / "aarecords_journals__2.json.gz"
        f.write_bytes(b"broken")
        with self.assertRaises((ValueError, OSError, EOFError)):
            aa.import_shard(f)
        self.assertEqual(len(list(aa.databases())), 2)

    def test_nested_source_files_require_hash_agreement(self):
        digest = "e" * 32
        src = {
            "source_records": [
                {
                    "source_type": "ia_record",
                    "source_record": {
                        "requested_key": "md5",
                        "requested_value": digest,
                        "aa_ia_file": {
                            "data_folder": "collection/ia",
                            "aacid": "ia-file",
                        },
                    },
                },
                {
                    "source_type": "aac_upload",
                    "source_record": {
                        "md5": digest,
                        "files": [
                            {
                                "aacid": "correct",
                                "data_folder": "upload",
                                "metadata": {"md5": digest},
                            },
                            {
                                "aacid": "different",
                                "data_folder": "upload",
                                "metadata": {"md5": "f" * 32},
                            },
                        ],
                    },
                },
                {
                    "source_type": "aac_hathi",
                    "source_record": {
                        "requested_key": "md5_reported",
                        "requested_value": digest,
                        "aac_file": {"aacid": "skip", "data_folder": "hathi"},
                    },
                },
            ]
        }
        _, files = aa.source_links(src, bytes.fromhex(digest))
        self.assertEqual(
            files, {"ia.torrent": {"ia-file"}, "upload.torrent": {"correct"}}
        )

    def test_record_isbns_shapes(self):
        data = {
            "identifiers_unified": {
                "isbn": ["978-0-306-40615-7", "0-201-89683-4"],
                "isbn13": "9780262033848",
                "isbn10": "0-262-51087-1",
                "isbn_13": ["979-10-323-0569-0"],
                "isbn_10": ["0-201-63361-2"],
            },
            "isbn_best": "0-8044-2957-x",
            "isbn13_best": ["9780201633610"],
            "isbn_13_best": "978-0-306-40615-7",
            "title_best": "9780306406157",  # not an ISBN field
            "nested": {"metadata": {"isbn": "0-306-40615-2"}},
            "bad": {"isbn": ["9780306406156", "not-an-isbn", 123, None]},
        }
        self.assertEqual(
            set(aa.record_isbns(data)),
            {
                "9780306406157",
                "0306406152",
                "9780201896831",
                "0201896834",
                "9780262033848",
                "0262033844",
                "9780262510875",
                "0262510871",
                "9791032305690",
                "9780201633610",
                "0201633612",
                "9780804429573",
                "080442957X",
            },
        )
        self.assertEqual(aa.record_isbns({}), ())
        self.assertEqual(aa.record_isbns({"title_best": "No ISBNs here"}), ())

    def test_isbn_ingest_and_search(self):
        records = [
            self.record("1", identifiers_unified={"isbn": ["978-0-306-40615-7"]}),
            self.record("2", identifiers_unified={"isbn10": "0-306-40615-2"}),
            self.record("3", identifiers_unified={"isbn13": "979-10-323-0569-0"}),
            self.record("4", isbn_best="0-201-89683-4"),
        ]
        self.assertEqual(aa.add(self.jsonl(*records)), 4)
        for query in (
            "978-0-306-40615-7",
            "0306406152",
            "isbn:9780306406157",
            "isbn-10: 0 306 40615 2",
            "ISBN-13: 978 0 306 40615 7",
        ):
            with self.subTest(query=query):
                hits = aa.search(query)
                self.assertEqual([h["md5"] for h in hits], ["1" * 32, "2" * 32])
                for hit in hits:
                    self.assertEqual(hit["isbns"], ["0306406152", "9780306406157"])
        # 979 ISBN-13 has no ISBN-10 form.
        hit = aa.search("979-10-323-0569-0")
        self.assertEqual([h["md5"] for h in hit], ["3" * 32])
        self.assertEqual(hit[0]["isbns"], ["9791032305690"])
        # Top-level best field and ISBN-10/13 equivalence work.
        self.assertEqual(
            [h["md5"] for h in aa.search("9780201896831")], ["4" * 32]
        )
        # Limits, offsets and field filters apply to ISBN lookups.
        self.assertEqual(
            [h["md5"] for h in aa.search("0306406152", limit=1)], ["1" * 32]
        )
        self.assertEqual(
            [h["md5"] for h in aa.search("0306406152", offset=1, limit=1)],
            ["2" * 32],
        )
        self.assertEqual(aa.search("0306406152", offset=2), [])
        self.assertEqual(
            [h["md5"] for h in aa.search("0306406152", author="Author 2")],
            ["2" * 32],
        )
        self.assertEqual(aa.search("0306406152", author="Nobody"), [])

    def test_isbn_index_deduplicates_canonical_forms(self):
        record = self.record(
            "1",
            identifiers_unified={
                "isbn": ["978-0-306-40615-7", "0-306-40615-2", "9780306406157"],
                "isbn13": "978-0-306-40615-7",
                "isbn10": "0306406152",
            },
        )
        self.assertEqual(aa.add(self.jsonl(record)), 1)
        with closing(sqlite3.connect(aa.DB)) as db:
            self.assertEqual(
                db.execute("select isbn, item from isbns order by isbn").fetchall(),
                [("0306406152", 1), ("9780306406157", 1)],
            )

    def test_isbn_search_does_not_fall_back_to_text(self):
        ghost = self.record("5")
        ghost["_source"]["file_unified_data"]["title_best"] = "Ghost 9780306406157"
        self.assertEqual(aa.add(self.jsonl(ghost)), 1)
        self.assertEqual(aa.search("9780306406157"), [])
        self.assertEqual(aa.search("0306406152"), [])
        with patch.object(aa, "match_expression", wraps=aa.match_expression) as expression:
            self.assertEqual(aa.search("0-306-40615-2"), [])
        expression.assert_called_once_with("", "", "")

    def test_isbn_lookup_across_mixed_old_and_new_shards(self):
        old = self.root / "aarecords_journals__0.json.gz"
        old.write_bytes(
            gzip.compress(
                json.dumps(
                    self.record(
                        "1", identifiers_unified={"isbn": "978-0-306-40615-7"}
                    )
                ).encode()
                + b"\n"
            )
        )
        self.assertEqual(aa.import_shard(old), 1)
        with closing(sqlite3.connect(aa.DB)) as db:
            db.execute("drop table isbns")
            db.commit()
        new = self.root / "aarecords_journals__1.json.gz"
        new.write_bytes(
            gzip.compress(
                json.dumps(
                    self.record(
                        "2", identifiers_unified={"isbn": "0306406152"}
                    )
                ).encode()
                + b"\n"
            )
        )
        self.assertEqual(aa.import_shard(new), 1)
        # The legacy shard returns [] for ISBN queries; the new shard still hits.
        self.assertEqual([h["md5"] for h in aa.search("9780306406157")], ["2" * 32])
        self.assertEqual(len(aa.search(title="Book 1")), 1)

    def test_old_shard_without_isbn_table_is_graceful(self):
        record = self.record("1", identifiers_unified={"isbn": ["978-0-306-40615-7"]})
        self.assertEqual(aa.add(self.jsonl(record)), 1)
        with closing(sqlite3.connect(aa.DB)) as db:
            db.execute("drop table isbns")
            db.commit()
        # No sqlite error and no false FTS fallback for ISBN queries.
        self.assertEqual(aa.search("9780306406157"), [])
        self.assertEqual(aa.search("0-306-40615-2"), [])
        self.assertEqual(aa.search("isbn:978-0-306-40615-7"), [])
        # Existing text/DOI/hash behavior still works without the table.
        hits = aa.search(title="Book 1")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["isbns"], [])
        self.assertEqual(len(aa.search("1" * 32)), 1)
        # Adding a new shard to the legacy database recreates the table.
        fresh = self.record("2", identifiers_unified={"isbn": ["978-0-201-89683-1"]})
        self.assertEqual(aa.add(self.jsonl(fresh)), 1)
        self.assertEqual(
            [h["md5"] for h in aa.search("9780201896831")], ["2" * 32]
        )
        # Legacy rows stay searchable by text even though they aren't indexed.
        self.assertEqual(len(aa.search(title="Book 1")), 1)

    def test_reimport_backfills_isbns_for_existing_record(self):
        first = self.record("1", identifiers_unified={"doi": "10.1234/backfill"})
        self.assertEqual(aa.add(self.jsonl(first)), 1)
        with closing(sqlite3.connect(aa.DB)) as db:
            db.execute("drop table isbns")
            db.commit()
        # Same record id and DOI, now carrying ISBN metadata. It is a
        # duplicate for items, but must enrich the existing ISBN index.
        enriched = self.record(
            "1",
            identifiers_unified={
                "doi": "10.1234/backfill",
                "isbn": "978-0-306-40615-7",
            },
        )
        self.assertEqual(aa.add(self.jsonl(enriched)), 0)
        self.assertEqual(
            [hit["md5"] for hit in aa.search("9780306406157")], ["1" * 32]
        )
        self.assertEqual(
            aa.search("9780306406157")[0]["isbns"],
            ["0306406152", "9780306406157"],
        )
