import json
import unittest
import urllib.error
from http.client import IncompleteRead
from unittest.mock import patch

import isbn_lookup
from isbn_lookup import MAX_RESPONSE, lookup_isbn

EDITION_URL = "https://openlibrary.org/isbn/9780306406157.json"
AUTHOR_URL = "https://openlibrary.org/authors/{}.json"


class FakeResponse:
    def __init__(self, payload, status=200, url=None):
        self.payload = (
            payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        )
        self.status = status
        self.url = url

    def read(self, size=-1):
        if size is None or size < 0:
            return self.payload
        return self.payload[:size]

    def geturl(self):
        return self.url or "https://openlibrary.org/books/OL4256224M"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def author(key, name):
    return {"key": "/authors/" + key, "name": name}


EDITION = {
    "key": "/books/OL4256224M",
    "title": "Error-correction coding for digital communications",
    "authors": [{"key": "/authors/OL1706341A"}, {"key": "/authors/OL3306203A"}],
    "publish_date": "1981",
    "isbn_10": ["0306406152"],
    "isbn_13": ["9780306406157"],
}


class IsbnLookupTest(unittest.TestCase):
    def lookup(self, value, *responses, **kwargs):
        calls = []
        queue = list(responses)

        def urlopen(request, timeout=None):
            calls.append((request.full_url, timeout))
            if not queue:
                raise AssertionError(f"Unexpected request: {request.full_url}")
            response = queue.pop(0)
            if isinstance(response, BaseException):
                raise response
            if isinstance(response, dict):
                return FakeResponse(response, url=request.full_url)
            return response

        with patch.object(
            isbn_lookup.urllib.request, "urlopen", side_effect=urlopen
        ):
            result = lookup_isbn(value, **kwargs)
        return result, calls

    def test_full_metadata_lookup(self):
        result, calls = self.lookup(
            "0-306-40615-2",
            EDITION,
            author("OL1706341A", "George C. Clark"),
            author("OL3306203A", "J. Bibb Cain"),
        )
        self.assertEqual(
            [url for url, _ in calls],
            [
                EDITION_URL,
                AUTHOR_URL.format("OL1706341A"),
                AUTHOR_URL.format("OL3306203A"),
            ],
        )
        self.assertEqual(calls[0][1], 15)
        # Author enrichment shares the one timeout budget.
        for _, remaining in calls[1:]:
            self.assertGreater(remaining, 0)
            self.assertLessEqual(remaining, 15)
        self.assertEqual(
            result,
            {
                "title": "Error-correction coding for digital communications",
                "author": "George C. Clark, J. Bibb Cain",
                "year": "1981",
                "publish_date": "1981",
                "isbn": "9780306406157",
                "isbn10": "0306406152",
                "isbns": ["9780306406157", "0306406152"],
                "url": "https://openlibrary.org/books/OL4256224M",
                "source": "openlibrary",
                "source_id": "openlibrary:OL4256224M",
                "metadata_only": True,
            },
        )
        # Metadata only: never a hash, torrent, or download selector.
        self.assertTrue(result["metadata_only"])
        self.assertNotIn("md5", result)
        self.assertNotIn("torrent", result)
        self.assertNotIn("download_id", result)
        self.assertNotIn("pdf_url", result)

    def test_direct_author_names_and_fallback_url(self):
        result, calls = self.lookup(
            "9780306406157",
            {
                "title": "A Book",
                "authors": [{"name": "Ada Lovelace"}],
                "publish_date": "May 1981",
            },
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], EDITION_URL)
        self.assertEqual(result["author"], "Ada Lovelace")
        self.assertEqual(result["year"], "1981")
        self.assertEqual(result["publish_date"], "May 1981")
        self.assertEqual(result["url"], EDITION_URL)
        self.assertEqual(result["source_id"], "openlibrary:9780306406157")

    def test_isbn10_lowercase_x_and_prefixes_use_isbn13_path(self):
        for value in (
            "0-8044-2957-x",
            "0 8044 2957 X",
            "isbn:978-0-8044-2957-3",
            "ISBN-13: 978 0 8044 2957 3",
            "isbn-10: 080442957X",
        ):
            with self.subTest(value=value):
                result, calls = self.lookup(value, {"title": "A Book"})
                self.assertEqual(
                    calls[0][0],
                    "https://openlibrary.org/isbn/9780804429573.json",
                )
                self.assertEqual(result["isbn"], "9780804429573")
                self.assertEqual(result["isbn10"], "080442957X")
                self.assertEqual(result["isbns"], ["9780804429573", "080442957X"])

    def test_979_isbn13_has_no_isbn10(self):
        result, calls = self.lookup(
            "979-10-323-0569-0",
            {"title": "Nine", "publish_date": "2020", "key": "/books/OL9M"},
        )
        self.assertEqual(
            calls[0][0], "https://openlibrary.org/isbn/9791032305690.json"
        )
        self.assertEqual(result["isbn"], "9791032305690")
        self.assertIsNone(result["isbn10"])
        self.assertEqual(result["isbns"], ["9791032305690"])
        self.assertEqual(result["author"], "")
        self.assertEqual(result["year"], "2020")
        self.assertEqual(result["url"], "https://openlibrary.org/books/OL9M")

    def test_404_and_empty_records_return_none(self):
        not_found = urllib.error.HTTPError(
            EDITION_URL, 404, "Not Found", None, None
        )
        self.assertIsNone(self.lookup("9780306406157", not_found)[0])

        result, calls = self.lookup("9780306406157", {})
        self.assertIsNone(result)
        self.assertEqual(len(calls), 1)

        result, _ = self.lookup("9780306406157", {"publish_date": "1981"})
        self.assertIsNone(result)

    def test_http_errors_are_user_safe(self):
        for code, fragment in (
            (500, "Open Library returned HTTP 500"),
            (503, "Open Library returned HTTP 503"),
        ):
            with self.subTest(code=code):
                error = urllib.error.HTTPError(
                    EDITION_URL, code, "error", None, None
                )
                with self.assertRaises(OSError) as raised:
                    self.lookup("9780306406157", error)
                self.assertEqual(str(raised.exception), fragment)
                self.assertNotIn("https://", str(raised.exception))

        rate_limited = urllib.error.HTTPError(
            EDITION_URL, 429, "Too Many Requests", None, None
        )
        with self.assertRaisesRegex(OSError, "Open Library rate limit.*HTTP 429"):
            self.lookup("9780306406157", rate_limited)

        # A non-200 status on an otherwise successful response is an error.
        with self.assertRaisesRegex(OSError, "Open Library returned HTTP 204"):
            self.lookup("9780306406157", FakeResponse({"title": "T"}, status=204))

    def test_timeouts_and_network_errors(self):
        timeout = TimeoutError("timed out")
        with self.assertRaisesRegex(TimeoutError, "Open Library request timed out"):
            self.lookup("9780306406157", timeout)

        wrapped = urllib.error.URLError(TimeoutError("timed out"))
        with self.assertRaisesRegex(TimeoutError, "Open Library request timed out"):
            self.lookup("9780306406157", wrapped)

        with self.assertRaisesRegex(OSError, "Could not reach Open Library"):
            self.lookup("9780306406157", urllib.error.URLError("connection refused"))

        with self.assertRaisesRegex(OSError, "Could not reach Open Library"):
            self.lookup("9780306406157", OSError("network down"))

        with self.assertRaisesRegex(OSError, "Could not reach Open Library"):
            self.lookup("9780306406157", IncompleteRead(b"partial"))

        # The caller's timeout is passed to urllib and validated first.
        _, calls = self.lookup("9780306406157", {"title": "T"}, timeout=2.5)
        self.assertEqual(calls[0][1], 2.5)
        for value in (0, -1, 61, "abc", None, float("nan")):
            with self.subTest(timeout=value):
                with patch.object(isbn_lookup.urllib.request, "urlopen") as fn:
                    with self.assertRaisesRegex(ValueError, "timeout must be positive"):
                        lookup_isbn("9780306406157", timeout=value)
                fn.assert_not_called()

    def test_invalid_isbn_never_fetches(self):
        with patch.object(isbn_lookup.urllib.request, "urlopen") as fn:
            for value in (
                "",
                "   ",
                "not an isbn",
                "9780306406156",
                "0306406153",
                "0306406152 extra",
                "9780306406157/../../x",
                None,
                123,
            ):
                with self.subTest(value=value):
                    with self.assertRaisesRegex(ValueError, "valid ISBN"):
                        lookup_isbn(value)
            fn.assert_not_called()

    def test_invalid_json_and_oversized_response(self):
        for payload in (b"not json", b"", b'{"title":'):
            with self.subTest(payload=payload[:20]):
                with self.assertRaisesRegex(ValueError, "invalid JSON"):
                    self.lookup("9780306406157", FakeResponse(payload))

        with self.assertRaisesRegex(ValueError, "too large"):
            self.lookup(
                "9780306406157", FakeResponse(b"x" * (MAX_RESPONSE + 1))
            )

        with self.assertRaisesRegex(ValueError, "unexpected response"):
            self.lookup("9780306406157", FakeResponse([{"title": "T"}]))

    def test_author_lookup_failure_is_best_effort(self):
        edition = {
            "title": "A Book",
            "authors": [{"key": "/authors/OL1A"}],
            "by_statement": "Ada Lovelace and Charles Babbage",
        }
        failure = urllib.error.HTTPError(
            AUTHOR_URL.format("OL1A"), 500, "error", None, None
        )
        result, calls = self.lookup("9780306406157", edition, failure)
        self.assertEqual(result["author"], "Ada Lovelace and Charles Babbage")
        self.assertEqual(len(calls), 2)

        result, _ = self.lookup(
            "9780306406157", edition, FakeResponse(b"not json")
        )
        self.assertEqual(result["author"], "Ada Lovelace and Charles Babbage")

        result, _ = self.lookup(
            "9780306406157",
            {"title": "A Book", "contributions": ["Ada Lovelace", "Charles Babbage"]},
        )
        self.assertEqual(result["author"], "Ada Lovelace, Charles Babbage")

    def test_author_enrichment_is_bounded(self):
        edition = {
            "title": "Many Authors",
            "authors": [{"key": f"/authors/OL{number}A"} for number in range(5)],
        }
        responses = [author(f"OL{number}A", f"Author {number}") for number in range(3)]
        result, calls = self.lookup("9780306406157", edition, *responses)
        self.assertEqual(result["author"], "Author 0, Author 1, Author 2")
        self.assertEqual(len(calls), 4)

    def test_author_keys_are_validated_before_fetching(self):
        for key in (
            "https://evil.example/authors/x",
            "/authors/../../etc/passwd",
            "/authors/OL1A?x=1",
            "/works/OL1W",
        ):
            with self.subTest(key=key):
                result, calls = self.lookup(
                    "9780306406157", {"title": "T", "authors": [{"key": key}]}
                )
                self.assertEqual(len(calls), 1)
                self.assertEqual(result["author"], "")

    def test_insecure_or_foreign_redirects_are_rejected(self):
        for url in (
            "http://openlibrary.org/books/OL4256224M",
            "https://evil.example/books/OL4256224M",
            "ftp://openlibrary.org/books/OL4256224M",
        ):
            with self.subTest(url=url):
                with self.assertRaisesRegex(OSError, "unsafe redirect"):
                    self.lookup(
                        "9780306406157",
                        FakeResponse({"title": "T"}, url=url),
                    )

    def test_year_extraction(self):
        for publish_date, expected in (
            ("1981", "1981"),
            ("May 1981", "1981"),
            ("1981-05-01", "1981"),
            ("c2004.", "2004"),
            ("no date", None),
        ):
            with self.subTest(publish_date=publish_date):
                result, _ = self.lookup(
                    "9780306406157", {"title": "T", "publish_date": publish_date}
                )
                self.assertEqual(result["year"], expected)
        result, _ = self.lookup(
            "9780306406157", {"title": "T", "publish_year": 1999}
        )
        self.assertEqual(result["year"], "1999")


if __name__ == "__main__":
    unittest.main()
