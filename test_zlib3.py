import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import zlib3


class ZlibTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "sample.db"
        self.enterContext(patch.object(zlib3, "DB", path))
        with closing(sqlite3.connect(path)) as db:
            db.executescript(zlib3.CREATE)
            db.executemany(
                "insert into books values (?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        123,
                        "aacid__zlib3_records__example",
                        "Cryptography Basics",
                        "Áda Author",
                        "2023",
                        "english",
                        "pdf",
                        "ab" * 16,
                        500,
                        '["01234"]',
                        "2023-03-15",
                    ),
                    (
                        124,
                        "aacid__zlib3_records__knuth",
                        "The Art of Computer Programming",
                        "Donald Knuth",
                        "2023",
                        "english",
                        "pdf",
                        "ac" * 16,
                        501,
                        '["978-0-201-89683-1"]',
                        "2023-03-15",
                    ),
                    (
                        125,
                        "aacid__zlib3_records__cormen",
                        "Introduction to Algorithms",
                        "Thomas Cormen",
                        "2022",
                        "english",
                        "pdf",
                        "ad" * 16,
                        502,
                        '["9780262033848"]',
                        "2022-04-01",
                    ),
                    (
                        126,
                        "aacid__zlib3_records__abelson",
                        "Structure and Interpretation of Computer Programs",
                        "Harold Abelson",
                        "2021",
                        "english",
                        "pdf",
                        "ae" * 16,
                        503,
                        '["0-262-51087-1"]',
                        "2021-01-01",
                    ),
                    (
                        127,
                        "aacid__zlib3_records__gamma",
                        "Design Patterns",
                        "Erich Gamma",
                        "2020",
                        "english",
                        "pdf",
                        "af" * 16,
                        504,
                        '["978-0-201-63361-0", "0-201-63361-2"]',
                        "2020-01-01",
                    ),
                    (
                        128,
                        "aacid__zlib3_records__nine",
                        "A 979 Book",
                        "Nine Seven",
                        "2019",
                        "english",
                        "pdf",
                        "b0" * 16,
                        505,
                        '["979-10-323-0569-0"]',
                        "2019-01-01",
                    ),
                    (
                        129,
                        "aacid__zlib3_records__empty",
                        "Book Without Isbns",
                        "Nobody",
                        "2018",
                        "english",
                        "pdf",
                        "b1" * 16,
                        506,
                        "[]",
                        "2018-01-01",
                    ),
                    (
                        130,
                        "aacid__zlib3_records__lovelace",
                        "Checksum One",
                        "Ada Lovelace",
                        "2017",
                        "english",
                        "pdf",
                        "b2" * 16,
                        507,
                        '["0-306-40615-2"]',
                        "2017-01-01",
                    ),
                    (
                        131,
                        "aacid__zlib3_records__hopper",
                        "Checksum Two",
                        "Grace Hopper",
                        "2016",
                        "english",
                        "pdf",
                        "b3" * 16,
                        508,
                        '["978-0-306-40615-7"]',
                        "2016-01-01",
                    ),
                    (
                        132,
                        "aacid__zlib3_records__turing",
                        "Checksum Three",
                        "Alan Turing",
                        "2015",
                        "english",
                        "pdf",
                        "b4" * 16,
                        509,
                        '["9780306406157", "0306406152"]',
                        "2015-01-01",
                    ),
                    (
                        133,
                        "aacid__zlib3_records__ghost",
                        "Ghost 9780306406157",
                        "Ghost Writer",
                        "2014",
                        "english",
                        "pdf",
                        "b5" * 16,
                        510,
                        "[]",
                        "2014-01-01",
                    ),
                ],
            )
            db.executescript(zlib3.INDEX)
        self.index_count = zlib3.build_isbn_index()

    def isbn_rows(self):
        with closing(sqlite3.connect(zlib3.DB)) as db:
            return db.execute(
                "select isbn, zlibrary_id from isbns order by isbn, zlibrary_id"
            ).fetchall()

    def drop_isbn_table(self):
        with closing(sqlite3.connect(zlib3.DB)) as db:
            db.execute("drop table isbns")
            db.commit()

    def test_lookup(self):
        row = zlib3.search(title="cryptograph*", author="Ada")[0]
        self.assertEqual(row["md5"], "")
        self.assertEqual(row["md5_reported"], "ab" * 16)
        self.assertEqual(row["source_id"], "zlib3:123")
        self.assertEqual(row["isbns"], ["01234"])
        for query in ("AB" * 16, row["source_id"], row["aacid"]):
            self.assertEqual(zlib3.search(query), [row])

    def test_limits(self):
        self.assertFalse(zlib3.search("---"))
        self.assertFalse(zlib3.search("cryptography", offset=1))
        self.assertFalse(zlib3.search("zlib3:123", title="Author"))

    def test_isbn_equivalence(self):
        # Stored hyphenated ISBN-13; query by ISBN-10 and by ISBN-13.
        for query in ("978-0-201-89683-1", "0-201-89683-4", "isbn:9780201896831"):
            with self.subTest(query=query):
                self.assertEqual(
                    [r["zlibrary_id"] for r in zlib3.search(query)], [124]
                )
        # Stored ISBN-13, query by ISBN-10 and vice versa.
        self.assertEqual([r["zlibrary_id"] for r in zlib3.search("0262033844")], [125])
        self.assertEqual(
            [r["zlibrary_id"] for r in zlib3.search("978-0-262-51087-5")], [126]
        )
        # One record carrying both forms matches either and is returned once.
        self.assertEqual(
            [r["zlibrary_id"] for r in zlib3.search("9780201633610")], [127]
        )
        self.assertEqual([r["zlibrary_id"] for r in zlib3.search("0201633612")], [127])
        # 979 ISBN-13 has no ISBN-10 form.
        self.assertEqual(
            [r["zlibrary_id"] for r in zlib3.search("979-10-323-0569-0")], [128]
        )

    def test_isbn_prefixes(self):
        expected = [130, 131, 132]
        for query in (
            "9780306406157",
            "0-306-40615-2",
            "isbn:978-0-306-40615-7",
            "isbn-10: 0 306 40615 2",
            "ISBN-13: 978 0 306 40615 7",
        ):
            with self.subTest(query=query):
                self.assertEqual(
                    [r["zlibrary_id"] for r in zlib3.search(query)], expected
                )

    def test_isbn_limits_and_offset(self):
        self.assertEqual(
            [r["zlibrary_id"] for r in zlib3.search("9780306406157", limit=2)],
            [130, 131],
        )
        self.assertEqual(
            [
                r["zlibrary_id"]
                for r in zlib3.search("0-306-40615-2", offset=1, limit=1)
            ],
            [131],
        )
        self.assertEqual(
            [r["zlibrary_id"] for r in zlib3.search("9780306406157", offset=2)],
            [132],
        )
        self.assertEqual(zlib3.search("9780306406157", offset=3), [])

    def test_isbn_no_match(self):
        # Checksum-valid but not in the fixture.
        self.assertEqual(zlib3.search("978-1-23456-789-7"), [])
        self.assertEqual(zlib3.search("123456789X"), [])
        self.assertEqual(zlib3.search("isbn:978-1-23456-789-7", offset=1), [])
        # Invalid checksums are not ISBN lookups and match no title token.
        self.assertEqual(zlib3.search("9781234567898"), [])
        self.assertEqual(zlib3.search("030640615X"), [])
        self.assertEqual(zlib3.search("0306406153"), [])

    def test_isbn_does_not_fall_back_to_fts(self):
        # Row 133 has the ISBN digits in its title but no matching isbns entry.
        hits = [r["zlibrary_id"] for r in zlib3.search("9780306406157")]
        self.assertEqual(hits, [130, 131, 132])
        self.assertNotIn(133, hits)
        self.assertEqual(zlib3.search("9780306406157", author="Ghost"), [])
        with patch.object(
            zlib3, "match_expression", wraps=zlib3.match_expression
        ) as expression:
            self.assertEqual(len(zlib3.search("0-306-40615-2")), 3)
        expression.assert_called_once_with("", "", "")

    def test_isbn_with_field_filter(self):
        self.assertEqual(
            [r["zlibrary_id"] for r in zlib3.search("9780306406157", author="Lovelace")],
            [130],
        )
        self.assertEqual(zlib3.search("9780306406157", title="Lovelace"), [])

    def test_file_mapping(self):
        import gzip
        import json

        source = zlib3.DB.with_suffix(".gz")
        inventory = zlib3.DB.with_suffix(".json")
        name = "annas_archive_data__aacid__zlib3_files__20230808T051503Z--20230808T051504Z.torrent"
        stamp = "20230808T051503Z"
        key = "aacid__zlib3_files__" + stamp + "__123__AbC"
        header = b'"aacid","primary_id","md5","byte_offset","byte_length"\n'
        row = ('"' + key + '","123","' + "ab" * 16 + '",12345,456\n').encode()
        inventory.write_text(json.dumps([{"display_name": name, "btih": "a" * 40}]))
        with gzip.open(source, "wb") as f:
            f.write(header + row)
        zlib3.map_files(source, inventory)
        linked = zlib3.search("zlib3:123")[0]
        self.assertEqual(linked["md5"], "ab" * 16)
        self.assertEqual(linked["file_aacid"], key)
        self.assertEqual(linked["btih"], "a" * 40)
        self.assertFalse(
            list(
                zlib3.file_rows(
                    iter([header, row.replace(b'"123"', b'"124"')]),
                    {stamp: True},
                    1,
                    500,
                )
            )
        )
        inventory.write_text(
            json.dumps([{"display_name": name, "btih": c * 40} for c in "ab"])
        )
        self.assertEqual(zlib3.release_table(inventory), {})

    def test_book_isbn_normalization(self):
        self.assertEqual(
            zlib3._book_isbns(
                '["978-0-8044-2957-3", "0-8044-2957-x", "ISBN 9780306406157", '
                '"0 306 40615 2", "bad", 42, null, "979-10-323-0569-0"]'
            ),
            (
                "9780804429573",
                "080442957X",
                "9780306406157",
                "0306406152",
                "9791032305690",
            ),
        )
        self.assertEqual(zlib3._book_isbns('"9780306406157"'), ("9780306406157", "0306406152"))
        for value in (None, "", "[]", "{}", "not json", "[123, null]"):
            with self.subTest(value=value):
                self.assertEqual(zlib3._book_isbns(value), ())

    def test_isbn_index_population_and_counts(self):
        rows = self.isbn_rows()
        self.assertEqual(self.index_count, 15)
        self.assertEqual(len(rows), 15)
        # Both canonical forms are indexed, including derived ISBN-10/13.
        for zlibrary_id in (130, 131, 132):
            self.assertIn(("9780306406157", zlibrary_id), rows)
            self.assertIn(("0306406152", zlibrary_id), rows)
        self.assertIn(("9780201896831", 124), rows)
        self.assertIn(("0201896834", 124), rows)
        self.assertIn(("9780262033848", 125), rows)
        self.assertIn(("0262033844", 125), rows)
        self.assertIn(("9780262510875", 126), rows)
        self.assertIn(("0262510871", 126), rows)
        # Multi-form stored arrays are stored once per canonical form.
        self.assertEqual(rows.count(("9780201633610", 127)), 1)
        self.assertEqual(rows.count(("0201633612", 127)), 1)
        # 979 ISBN-13 has no ISBN-10 equivalent.
        self.assertEqual([i for i, z in rows if z == 128], ["9791032305690"])
        # Invalid and empty stored ISBN arrays are skipped.
        self.assertEqual([z for i, z in rows if z in (123, 129, 133)], [])

    def test_indexed_lookup_uses_isbns_table(self):
        with patch.object(
            zlib3, "_isbn_condition", side_effect=AssertionError("json fallback")
        ):
            self.assertEqual(
                [r["zlibrary_id"] for r in zlib3.search("0-306-40615-2")],
                [130, 131, 132],
            )
            self.assertEqual(
                [r["zlibrary_id"] for r in zlib3.search("978-0-201-89683-1")],
                [124],
            )
            self.assertEqual(
                [r["zlibrary_id"] for r in zlib3.search("979-10-323-0569-0")],
                [128],
            )
        with patch.object(zlib3, "_isbn_condition") as fallback:
            self.assertEqual(
                [r["zlibrary_id"] for r in zlib3.search("9780201633610")], [127]
            )
        fallback.assert_not_called()

    def test_isbn_index_rebuild_is_idempotent(self):
        before = self.isbn_rows()
        self.assertEqual(zlib3.build_isbn_index(), 15)
        self.assertEqual(zlib3.build_isbn_index(zlib3.DB), 15)
        self.assertEqual(self.isbn_rows(), before)
        self.assertEqual(
            [r["zlibrary_id"] for r in zlib3.search("9780306406157")],
            [130, 131, 132],
        )

    def test_fallback_without_table(self):
        self.drop_isbn_table()
        with patch.object(
            zlib3, "_isbn_condition", wraps=zlib3._isbn_condition
        ) as fallback:
            self.assertEqual(
                [r["zlibrary_id"] for r in zlib3.search("0-306-40615-2")],
                [130, 131, 132],
            )
            self.assertEqual(
                [r["zlibrary_id"] for r in zlib3.search("978-0-201-89683-1")], [124]
            )
            self.assertEqual(
                [r["zlibrary_id"] for r in zlib3.search("979-10-323-0569-0")], [128]
            )
            # Still no FTS fallback and filters still apply on the legacy path.
            self.assertEqual(zlib3.search("9780306406157", author="Ghost"), [])
        self.assertEqual(fallback.call_count, 4)

    def test_fallback_limits_and_offsets(self):
        self.drop_isbn_table()
        self.assertEqual(
            [r["zlibrary_id"] for r in zlib3.search("9780306406157", limit=2)],
            [130, 131],
        )
        self.assertEqual(
            [
                r["zlibrary_id"]
                for r in zlib3.search("0-306-40615-2", offset=1, limit=1)
            ],
            [131],
        )
        self.assertEqual(
            [r["zlibrary_id"] for r in zlib3.search("9780306406157", offset=2)],
            [132],
        )
        self.assertEqual(zlib3.search("9780306406157", offset=3), [])
        self.assertEqual(zlib3.search("978-1-23456-789-7"), [])

    def test_empty_isbn_table_falls_back(self):
        # A schema-only fixture has the table but no indexed rows.
        with closing(sqlite3.connect(zlib3.DB)) as db:
            db.execute("delete from isbns")
            db.commit()
        self.assertEqual(
            [r["zlibrary_id"] for r in zlib3.search("978-0-201-89683-1")], [124]
        )
        self.assertEqual(
            [r["zlibrary_id"] for r in zlib3.search("9780306406157")],
            [130, 131, 132],
        )

    def test_migrate_old_database_without_isbn_table(self):
        self.drop_isbn_table()
        with closing(sqlite3.connect(zlib3.DB)) as db:
            self.assertEqual(db.execute("select count(*) from books").fetchone()[0], 11)
        # Before migration, lookup works through the JSON scan.
        with patch.object(
            zlib3, "_isbn_condition", wraps=zlib3._isbn_condition
        ) as fallback:
            self.assertEqual(
                [r["zlibrary_id"] for r in zlib3.search("9780306406157")],
                [130, 131, 132],
            )
        self.assertTrue(fallback.called)
        # Migration populates the table in place without touching books.
        self.assertEqual(zlib3.build_isbn_index(zlib3.DB), 15)
        self.assertEqual(len(self.isbn_rows()), 15)
        with closing(sqlite3.connect(zlib3.DB)) as db:
            self.assertEqual(db.execute("select count(*) from books").fetchone()[0], 11)
        with patch.object(
            zlib3, "_isbn_condition", side_effect=AssertionError("json fallback")
        ):
            self.assertEqual(
                [
                    r["zlibrary_id"]
                    for r in zlib3.search("0306406152", offset=1, limit=1)
                ],
                [131],
            )

    def test_build_isbn_index_rejects_missing_or_foreign_database(self):
        missing = zlib3.DB.with_name("missing.db")
        with self.assertRaises(FileNotFoundError):
            zlib3.build_isbn_index(missing)
        self.assertFalse(missing.exists())
        empty = zlib3.DB.with_name("empty.db")
        with closing(sqlite3.connect(empty)) as db:
            db.executescript(zlib3.CREATE)
        # A zlib3 database with no books still gets an empty index.
        self.assertEqual(zlib3.build_isbn_index(empty), 0)
        with closing(sqlite3.connect(empty)) as db:
            self.assertEqual(db.execute("select count(*) from isbns").fetchone()[0], 0)
        foreign = zlib3.DB.with_name("foreign.db")
        with closing(sqlite3.connect(foreign)) as db:
            db.execute("create table other(x integer)")
            db.commit()
        with self.assertRaises(ValueError):
            zlib3.build_isbn_index(foreign)

    def test_isbn_index_cli(self):
        import subprocess
        import sys

        self.drop_isbn_table()
        script = Path(zlib3.__file__).with_name("zlib3.py")
        result = subprocess.run(
            [sys.executable, str(script), "isbn-index", "--db", str(zlib3.DB)],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Indexed 15 ISBN rows", result.stdout)
        self.assertEqual(len(self.isbn_rows()), 15)
        with patch.object(
            zlib3, "_isbn_condition", side_effect=AssertionError("json fallback")
        ):
            self.assertEqual(
                [r["zlibrary_id"] for r in zlib3.search("9780306406157")],
                [130, 131, 132],
            )
