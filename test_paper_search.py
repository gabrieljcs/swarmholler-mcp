import json
import os
import unittest
import urllib.error
from email.message import Message
from http.client import IncompleteRead
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import paper_search
from paper_search import candidate, lookup, normalize_doi, search

DOI = "10.21105/joss.00024"


class FakeResponse:
    def __init__(self, payload, status=200):
        self.payload = (
            payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        )
        self.status = status

    def read(self, size=-1):
        if size is None or size < 0:
            return self.payload
        return self.payload[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def make_work(**overrides):
    work = {
        "id": "https://openalex.org/W2741809807",
        "doi": "https://doi.org/10.21105/joss.00024",
        "display_name": "The state of OA: a large-scale analysis",
        "publication_year": 2018,
        "authorships": [
            {"author": {"display_name": "Heather Piwowar"}},
            {"author": {"display_name": "Jason Priem"}},
        ],
        "primary_location": {
            "is_oa": True,
            "landing_page_url": "https://doi.org/10.21105/joss.00024",
            "pdf_url": "https://example.org/primary.pdf",
            "source": {"display_name": "PeerJ"},
        },
        "best_oa_location": {
            "is_oa": True,
            "landing_page_url": "https://example.org/landing",
            "pdf_url": "https://example.org/best.pdf",
        },
        "locations": [
            {"is_oa": True, "pdf_url": "https://example.org/best.pdf"},
            {"is_oa": True, "pdf_url": "https://example.org/primary.pdf"},
            {"is_oa": True, "pdf_url": "https://example.org/other.pdf"},
            {"is_oa": False, "pdf_url": "https://example.org/closed.pdf"},
            {"is_oa": True, "pdf_url": "http://example.org/insecure.pdf"},
            {"is_oa": True, "pdf_url": "https://user:pass@example.org/secret.pdf"},
            {"is_oa": True, "pdf_url": "https://localhost/private.pdf"},
            "not a location",
        ],
        "open_access": {"is_oa": True, "oa_status": "gold"},
        "type": "article",
        "cited_by_count": 123,
        "is_retracted": False,
        "publication_date": "2018-02-13",
        "has_fulltext": True,
        "relevance_score": 42.5,
    }
    work.update(overrides)
    return work


def expected_candidate():
    return {
        "title": "The state of OA: a large-scale analysis",
        "author": "Heather Piwowar; Jason Priem",
        "year": 2018,
        "doi": DOI,
        "is_open_access": True,
        "pdf_url": "https://example.org/best.pdf",
        "pdf_urls": [
            "https://example.org/best.pdf",
            "https://example.org/primary.pdf",
            "https://example.org/other.pdf",
        ],
        "url": "https://doi.org/" + DOI,
        "landing_url": "https://doi.org/" + DOI,
        "source_id": "openalex:W2741809807",
        "source": "openalex",
        "venue": "PeerJ",
        "type": "article",
        "publication_date": "2018-02-13",
        "cited_by_count": 123,
        "open_access_status": "gold",
        "is_retracted": False,
        "has_fulltext": True,
        "relevance_score": 42.5,
    }


def http_error(code, headers=None):
    return urllib.error.HTTPError(
        "https://api.openalex.org/works", code, "error", headers, None
    )


class PaperSearchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_normalize_doi(self):
        self.assertEqual(normalize_doi("10.21105/JOSS.00024"), DOI)
        self.assertEqual(normalize_doi("doi: " + DOI), DOI)
        self.assertEqual(normalize_doi("https://doi.org/" + DOI.upper()), DOI)
        self.assertEqual(normalize_doi("http://dx.doi.org/" + DOI), DOI)
        self.assertEqual(normalize_doi("https://doi.org/10.21105%2Fjoss.00024"), DOI)
        for bad in (
            "",
            "../x",
            "10.21105/../bad",
            "10.21105/with spaces",
            "https://doi.org/10.21105%2Fwith%20spaces",
            "https://example.org/10.21105/joss.00024",
            None,
            42,
        ):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    normalize_doi(bad)

    def test_candidate_shape(self):
        self.assertEqual(candidate(make_work()), expected_candidate())

    def test_candidate_defaults_and_id_forms(self):
        bare = candidate({"id": "https://openalex.org/W77", "display_name": "Bare"})
        self.assertEqual(bare["source_id"], "openalex:W77")
        self.assertEqual(bare["title"], "Bare")
        self.assertEqual(bare["author"], "")
        self.assertIsNone(bare["year"])
        self.assertIsNone(bare["doi"])
        self.assertFalse(bare["is_open_access"])
        self.assertIsNone(bare["pdf_url"])
        self.assertEqual(bare["pdf_urls"], [])
        self.assertEqual(bare["url"], "https://openalex.org/W77")
        self.assertIsNone(bare["venue"])
        self.assertIsNone(bare["type"])
        self.assertIsNone(bare["publication_date"])
        self.assertEqual(bare["cited_by_count"], 0)
        self.assertIsNone(bare["open_access_status"])
        self.assertFalse(bare["is_retracted"])
        self.assertFalse(bare["has_fulltext"])
        self.assertIsNone(bare["relevance_score"])

        short = candidate({"id": "W88", "doi": "https://doi.org/10.21105/JOSS.00024"})
        self.assertEqual(short["source_id"], "openalex:W88")
        self.assertEqual(short["doi"], DOI)
        self.assertEqual(short["url"], "https://doi.org/" + DOI)
        self.assertEqual(
            candidate({"id": "W99"})["url"], "https://openalex.org/W99"
        )

        for bad in (None, "not a dict", {}, {"id": "no work id"}):
            with self.subTest(value=bad):
                self.assertIsNone(candidate(bad))

    def test_candidate_landing_url_fallbacks(self):
        work = make_work(
            doi=None,
            primary_location={"landing_page_url": "https://example.org/landing"},
        )
        self.assertEqual(candidate(work)["url"], "https://example.org/landing")

        work = make_work(
            doi=None,
            primary_location={"landing_page_url": "http://example.org/landing"},
            best_oa_location={"landing_page_url": "https://example.org/oa-landing"},
        )
        self.assertEqual(candidate(work)["url"], "https://example.org/oa-landing")

        work = make_work(doi=None, primary_location=None, best_oa_location=None)
        self.assertEqual(candidate(work)["url"], "https://openalex.org/W2741809807")

    def test_candidate_closed_access_has_no_pdf(self):
        work = make_work(
            doi=None,
            open_access={"is_oa": False, "oa_status": "closed"},
            best_oa_location={
                "is_oa": False,
                "pdf_url": "https://example.org/closed.pdf",
            },
            primary_location={
                "is_oa": False,
                "landing_page_url": "https://example.org/landing",
                "pdf_url": "https://example.org/closed.pdf",
            },
            locations=[{"is_oa": False, "pdf_url": "https://example.org/closed.pdf"}],
            has_fulltext=False,
        )
        result = candidate(work)
        self.assertFalse(result["is_open_access"])
        self.assertIsNone(result["pdf_url"])
        self.assertEqual(result["pdf_urls"], [])
        self.assertEqual(result["url"], "https://example.org/landing")
        self.assertEqual(result["open_access_status"], "closed")
        self.assertFalse(result["has_fulltext"])

    def test_candidate_open_access_without_https_pdf(self):
        work = make_work(
            open_access={"is_oa": True, "oa_status": "gold"},
            best_oa_location={
                "is_oa": True,
                "pdf_url": "http://example.org/paper.pdf",
                "landing_page_url": "http://example.org/landing",
            },
            primary_location={
                "is_oa": True,
                "pdf_url": None,
                "landing_page_url": "http://example.org/landing",
            },
            locations=[{"is_oa": True, "pdf_url": "http://example.org/paper.pdf"}],
        )
        result = candidate(work)
        self.assertTrue(result["is_open_access"])
        self.assertIsNone(result["pdf_url"])
        self.assertEqual(result["pdf_urls"], [])
        self.assertEqual(result["url"], "https://doi.org/" + DOI)

    def test_candidate_tolerates_malformed_nested_data(self):
        work = make_work(
            authorships=[
                None,
                {},
                {"author": {"display_name": " "}, "raw_author_name": "Raw Name"},
                {
                    "author": {"display_name": "Display Name"},
                    "raw_author_name": "Other",
                },
            ],
            best_oa_location=None,
            primary_location={"source": "not a dict"},
            locations=[None, "x", {"is_oa": True, "pdf_url": 5}],
        )
        result = candidate(work)
        self.assertEqual(result["author"], "Raw Name; Display Name")
        self.assertIsNone(result["pdf_url"])
        self.assertEqual(result["pdf_urls"], [])
        self.assertIsNone(result["venue"])
        self.assertEqual(result["url"], "https://doi.org/" + DOI)

    def test_search_request_parameters(self):
        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse({"results": [make_work()]}),
        ) as fn:
            results = search(
                query="open, access: PDF",
                title="The state of OA",
                author="Piwowar",
                limit=3,
                timeout=12,
            )
        self.assertEqual(results, [expected_candidate()])
        call = fn.call_args
        self.assertEqual(call.kwargs["timeout"], 12.0)
        request = call.args[0]
        self.assertEqual(request.get_header("Accept"), "application/json")
        parts = urlsplit(request.full_url)
        self.assertEqual(parts.scheme, "https")
        self.assertEqual(parts.netloc, "api.openalex.org")
        self.assertEqual(parts.path, "/works")
        query = parse_qs(parts.query)
        self.assertEqual(query["search"], ["open, access: PDF"])
        self.assertEqual(query["per-page"], ["3"])
        self.assertEqual(query["page"], ["1"])
        self.assertEqual(
            query["filter"],
            ["title.search:The state of OA,raw_author_name.search:Piwowar"],
        )
        self.assertNotIn("mailto", query)
        selected = query["select"][0].split(",")
        for field in (
            "id",
            "doi",
            "display_name",
            "publication_year",
            "authorships",
            "primary_location",
            "best_oa_location",
            "locations",
            "open_access",
            "type",
            "cited_by_count",
            "is_retracted",
            "publication_date",
            "has_fulltext",
            "relevance_score",
        ):
            self.assertIn(field, selected)

    def test_search_field_combinations(self):
        cases = [
            (
                {"query": "graph neural networks"},
                ["graph neural networks"],
                None,
            ),
            (
                {"title": "Attention, memory, and learning"},
                None,
                ["title.search:Attention, memory, and learning"],
            ),
            (
                {"author": "Le Guin"},
                None,
                ["raw_author_name.search:Le Guin"],
            ),
            (
                {"title": "A", "author": "B"},
                None,
                ["title.search:A,raw_author_name.search:B"],
            ),
        ]
        for kwargs, expected_search, expected_filter in cases:
            with (
                self.subTest(kwargs=kwargs),
                patch(
                    "paper_search.urllib.request.urlopen",
                    return_value=FakeResponse({"results": []}),
                ) as fn,
            ):
                self.assertEqual(search(limit=2, **kwargs), [])
                query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
                self.assertEqual(query.get("search"), expected_search)
                self.assertEqual(query.get("filter"), expected_filter)

    def test_search_user_text_is_query_encoded(self):
        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse({"results": []}),
        ) as fn:
            search(query="a&b?c#d", title="x&y: z")
        parts = urlsplit(fn.call_args.args[0].full_url)
        self.assertEqual(parts.path, "/works")
        query = parse_qs(parts.query)
        self.assertEqual(query["search"], ["a&b?c#d"])
        self.assertEqual(query["filter"], ["title.search:x&y: z"])
        self.assertNotIn("a&b", parts.query)

    def test_search_empty_and_invalid_parameters(self):
        with patch("paper_search.urllib.request.urlopen") as fn:
            for kwargs in (
                {},
                {"query": "  "},
                {"title": " "},
                {"author": ""},
                {"query": None, "title": None, "author": None},
            ):
                with self.subTest(kwargs=kwargs):
                    self.assertEqual(search(**kwargs), [])
            for bad in (0, 11, -1, None, "many"):
                with self.subTest(limit=bad):
                    with self.assertRaises(ValueError):
                        search(query="x", limit=bad)
            for bad in (0, -1, 1001, None, "many", 2.5, True, "2.5"):
                with self.subTest(page=bad):
                    with self.assertRaisesRegex(ValueError, "page"):
                        search(query="x", page=bad)
            with self.assertRaisesRegex(ValueError, "page"):
                search(query=DOI, page=0)
            for bad in (0, -1, 61, float("inf"), "slow", None):
                with self.subTest(timeout=bad):
                    with self.assertRaises(ValueError):
                        search(query="x", timeout=bad)
            with self.assertRaises(ValueError):
                search(query=42)
            with self.assertRaises(ValueError):
                search(title=["x"])
            fn.assert_not_called()

        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse({"results": []}),
        ) as fn:
            search(query="x", limit=10, timeout=60)
            self.assertEqual(fn.call_args.kwargs["timeout"], 60.0)
            search(query="x", limit=1, timeout=0.5)
            self.assertEqual(fn.call_args.kwargs["timeout"], 0.5)

    def test_search_page_pagination_parameters(self):
        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse({"results": []}),
        ) as fn:
            search(query="papers", limit=4, page=3)
        query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
        self.assertEqual(query["page"], ["3"])
        self.assertEqual(query["per-page"], ["4"])

        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse({"results": []}),
        ) as fn:
            search(query="papers", limit=2, page="2")
        query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
        self.assertEqual(query["page"], ["2"])
        self.assertEqual(query["per-page"], ["2"])

        for kwargs, expected_page in (
            ({"query": "x", "limit": 3, "page": 1000}, "1000"),
            ({"query": "x"}, "1"),
        ):
            with (
                self.subTest(kwargs=kwargs),
                patch(
                    "paper_search.urllib.request.urlopen",
                    return_value=FakeResponse({"results": []}),
                ) as fn,
            ):
                self.assertEqual(search(**kwargs), [])
                self.assertEqual(fn.call_count, 1)
                query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
                self.assertEqual(query["page"], [expected_page])

        with patch("paper_search.urllib.request.urlopen") as fn:
            for bad in (0, -1, 1001, None, "many", 2.5, True, "2.5"):
                with self.subTest(page=bad):
                    with self.assertRaisesRegex(ValueError, "page"):
                        search(query="x", page=bad)
            fn.assert_not_called()

    def test_page_validation_happens_before_doi_lookup(self):
        with patch("paper_search.lookup") as fn:
            with self.assertRaisesRegex(ValueError, "page"):
                search(query=DOI, page=0)
            fn.assert_not_called()

    def test_search_doi_query_uses_lookup(self):
        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse(make_work()),
        ) as fn:
            results = search(query="https://doi.org/10.21105/JOSS.00024")
        self.assertEqual(results, [expected_candidate()])
        url = fn.call_args.args[0].full_url
        self.assertNotIn("search=", url)
        self.assertNotIn("filter=", url)
        self.assertIn("/works/https://doi.org/" + DOI + "?", url)

        not_found = urllib.error.HTTPError(
            "https://api.openalex.org/works/x", 404, "Not Found", None, None
        )
        with patch("paper_search.urllib.request.urlopen", side_effect=not_found):
            self.assertEqual(search(query="10.21105/joss.00024"), [])

        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse({"results": []}),
        ) as fn:
            self.assertEqual(search(query=DOI, title="corner.py"), [])
            query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
            self.assertEqual(query["search"], [DOI])
            self.assertEqual(query["filter"], ["title.search:corner.py"])

    def test_lookup_requests_doi_work(self):
        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse(make_work()),
        ) as fn:
            result = lookup("https://doi.org/" + DOI.upper(), timeout=7)
        self.assertEqual(result, expected_candidate())
        call = fn.call_args
        self.assertEqual(call.kwargs["timeout"], 7.0)
        request = call.args[0]
        self.assertEqual(request.get_header("Accept"), "application/json")
        parts = urlsplit(request.full_url)
        self.assertEqual(parts.path, "/works/https://doi.org/" + DOI)
        query = parse_qs(parts.query)
        self.assertNotIn("mailto", query)
        self.assertNotIn("search", query)
        selected = query["select"][0].split(",")
        for field in (
            "id",
            "doi",
            "display_name",
            "publication_year",
            "authorships",
            "primary_location",
            "best_oa_location",
            "locations",
            "open_access",
            "relevance_score",
        ):
            self.assertIn(field, selected)

    def test_lookup_quotes_doi_in_path(self):
        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse(make_work(doi="https://doi.org/10.1234/a%3Fb%23c")),
        ) as fn:
            result = lookup("10.1234/a?b#c")
        self.assertEqual(result["doi"], "10.1234/a?b#c")
        path = urlsplit(fn.call_args.args[0].full_url).path
        self.assertEqual(path, "/works/https://doi.org/10.1234/a%3Fb%23c")

    def test_lookup_missing_and_invalid_doi(self):
        not_found = urllib.error.HTTPError(
            "https://api.openalex.org/works/x", 404, "Not Found", None, None
        )
        with patch("paper_search.urllib.request.urlopen", side_effect=not_found):
            self.assertIsNone(lookup(DOI))

        with patch("paper_search.urllib.request.urlopen") as fn:
            for bad in (
                "",
                "not a doi",
                "10.21105/../bad",
                "https://example.org/not-a-doi",
                None,
                42,
            ):
                with self.subTest(value=bad):
                    with self.assertRaises(ValueError):
                        lookup(bad)
            fn.assert_not_called()

    def test_contact_email_from_env_and_argument(self):
        with patch.dict(
            os.environ, {"SWARMHOLLER_CONTACT_EMAIL": "reader+tag@example.org"}
        ):
            with patch(
                "paper_search.urllib.request.urlopen",
                return_value=FakeResponse(make_work()),
            ) as fn:
                lookup(DOI)
            query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
            self.assertEqual(query["mailto"], ["reader+tag@example.org"])
        with patch.dict(
            os.environ, {"SWARMHOLLER_CONTACT_EMAIL": "env@example.org"}
        ):
            with patch(
                "paper_search.urllib.request.urlopen",
                return_value=FakeResponse({"results": []}),
            ) as fn:
                search(query="x", mailto="explicit@example.org")
            query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
            self.assertEqual(query["mailto"], ["explicit@example.org"])
        with patch.dict(os.environ, {"SWARMHOLLER_CONTACT_EMAIL": "not an email"}):
            with patch(
                "paper_search.urllib.request.urlopen",
                return_value=FakeResponse({"results": []}),
            ) as fn:
                search(query="x")
            query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
            self.assertNotIn("mailto", query)
        with patch.dict(os.environ, {"SWARMHOLLER_CONTACT_EMAIL": "env@example.org"}):
            with patch(
                "paper_search.urllib.request.urlopen",
                return_value=FakeResponse({"results": []}),
            ) as fn:
                search(query="x", mailto="not-an-email")
            query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
            self.assertNotIn("mailto", query)

    def test_malformed_results_are_skipped(self):
        payload = {
            "results": [
                None,
                "nope",
                {"id": "bad"},
                make_work(),
                {"id": "W88", "display_name": "Second"},
            ]
        }
        with patch(
            "paper_search.urllib.request.urlopen", return_value=FakeResponse(payload)
        ):
            results = search(query="papers", limit=5)
        self.assertEqual(
            [result["source_id"] for result in results],
            ["openalex:W2741809807", "openalex:W88"],
        )
        self.assertEqual(results[1]["title"], "Second")
        self.assertIsNone(results[1]["pdf_url"])

    def test_optional_openalex_api_key_env(self):
        with patch.dict(os.environ, {"OPENALEX_API_KEY": "test-key"}, clear=False):
            with patch(
                "paper_search.urllib.request.urlopen",
                return_value=FakeResponse({"results": []}),
            ) as fn:
                search(query="x")
            query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
            self.assertEqual(query["api_key"], ["test-key"])
        with patch.dict(os.environ, {"OPENALEX_API_KEY": ""}, clear=False):
            with patch(
                "paper_search.urllib.request.urlopen",
                return_value=FakeResponse({"results": []}),
            ) as fn:
                search(query="x")
            query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
            self.assertNotIn("api_key", query)

    def test_unexpected_response_shapes(self):
        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse({"results": "nope"}),
        ):
            with self.assertRaisesRegex(ValueError, "unexpected response"):
                search(query="x")
        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse([]),
        ):
            with self.assertRaisesRegex(ValueError, "unexpected response"):
                lookup(DOI)
        with patch(
            "paper_search.urllib.request.urlopen",
            return_value=FakeResponse([]),
        ):
            with self.assertRaisesRegex(ValueError, "unexpected response"):
                search(query="x")

    def test_invalid_json_and_oversize_response(self):
        for call in (
            lambda: search(query="x"),
            lambda: lookup(DOI),
        ):
            with self.subTest(call=call), patch(
                "paper_search.urllib.request.urlopen",
                return_value=FakeResponse(b"<html>oops</html>"),
            ):
                with self.assertRaisesRegex(ValueError, "invalid JSON"):
                    call()
        with (
            patch.object(paper_search, "MAX_RESPONSE", 5),
            patch(
                "paper_search.urllib.request.urlopen",
                return_value=FakeResponse(b'{"results": []}'),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "too large"):
                search(query="x")

    def test_http_errors_and_rate_limit(self):
        for code, fragment in ((500, "HTTP 500"), (503, "HTTP 503"), (429, "rate limit")):
            with self.subTest(code=code):
                error = urllib.error.HTTPError(
                    "https://api.openalex.org/works", code, "error", None, None
                )
                with patch("paper_search.urllib.request.urlopen", side_effect=error):
                    with self.assertRaises(OSError) as raised:
                        search(query="x")
                self.assertIn(fragment, str(raised.exception))
                self.assertTrue(str(raised.exception).startswith("OpenAlex"))
        error = urllib.error.HTTPError(
            "https://api.openalex.org/works", 404, "Not Found", None, None
        )
        with patch("paper_search.urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(OSError, "HTTP 404"):
                search(query="x")

    def test_429_without_retry_after_still_fails_immediately(self):
        for headers in (None, {}, {"Retry-After": "soon"}, {"Retry-After": "-1"}):
            with (
                self.subTest(headers=headers),
                patch(
                    "paper_search.urllib.request.urlopen",
                    side_effect=http_error(429, headers),
                ) as fn,
                patch("paper_search.time.sleep") as sleep,
            ):
                with self.assertRaises(OSError) as raised:
                    search(query="x")
                self.assertEqual(
                    str(raised.exception),
                    "OpenAlex rate limit reached (HTTP 429). Try again later.",
                )
                fn.assert_called_once()
                sleep.assert_not_called()

    def test_429_numeric_retry_after_is_retried(self):
        responses = [
            http_error(429, {"Retry-After": "2"}),
            FakeResponse({"results": [make_work()]}),
        ]
        with (
            patch(
                "paper_search.urllib.request.urlopen", side_effect=responses
            ) as fn,
            patch("paper_search.time.sleep") as sleep,
        ):
            results = search(query="x")
        self.assertEqual(results, [expected_candidate()])
        self.assertEqual(fn.call_count, 2)
        sleep.assert_called_once_with(2.0)

    def test_429_retry_after_is_capped_and_accepts_messages_and_floats(self):
        message = Message()
        message["Retry-After"] = "120.5"
        responses = [http_error(429, message), FakeResponse({"results": []})]
        with (
            patch("paper_search.urllib.request.urlopen", side_effect=responses),
            patch("paper_search.time.sleep") as sleep,
        ):
            self.assertEqual(search(query="x"), [])
        sleep.assert_called_once_with(5.0)

        with (
            patch(
                "paper_search.urllib.request.urlopen",
                side_effect=[
                    http_error(429, {"retry-after": "9"}),
                    FakeResponse({"results": []}),
                ],
            ),
            patch("paper_search.time.sleep") as sleep,
            patch.dict(
                os.environ, {"SWARMHOLLER_OPENALEX_RETRY_AFTER_CAP": "0.25"}
            ),
        ):
            self.assertEqual(search(query="x"), [])
        sleep.assert_called_once_with(0.25)

        with (
            patch(
                "paper_search.urllib.request.urlopen",
                side_effect=[http_error(429, {"Retry-After": "0"}), FakeResponse({"results": []})],
            ),
            patch("paper_search.time.sleep") as sleep,
        ):
            self.assertEqual(search(query="x"), [])
        sleep.assert_called_once_with(0.0)

    def test_429_retries_are_bounded_and_keep_user_safe_message(self):
        errors = [http_error(429, {"Retry-After": "1"}) for _ in range(3)]
        with (
            patch("paper_search.urllib.request.urlopen", side_effect=errors) as fn,
            patch("paper_search.time.sleep") as sleep,
        ):
            with self.assertRaises(OSError) as raised:
                search(query="x")
        self.assertEqual(
            str(raised.exception),
            "OpenAlex rate limit reached (HTTP 429). Try again later.",
        )
        self.assertEqual(fn.call_count, 3)
        self.assertEqual([call.args for call in sleep.call_args_list], [(1.0,), (1.0,)])

        with (
            patch(
                "paper_search.urllib.request.urlopen",
                side_effect=[http_error(429, {"Retry-After": "1"}), http_error(500)],
            ) as fn,
            patch("paper_search.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(OSError, "HTTP 500"):
                search(query="x")
        self.assertEqual(fn.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_429_retry_env_tuning(self):
        def rate_limit_then_success():
            return [
                http_error(429, {"Retry-After": "1"}),
                FakeResponse({"results": []}),
            ]

        with (
            patch.dict(os.environ, {"SWARMHOLLER_OPENALEX_RETRIES": "0"}),
            patch(
                "paper_search.urllib.request.urlopen",
                side_effect=rate_limit_then_success(),
            ) as fn,
            patch("paper_search.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(OSError, "rate limit"):
                search(query="x")
            self.assertEqual(fn.call_count, 1)
            sleep.assert_not_called()

        with (
            patch.dict(os.environ, {"SWARMHOLLER_OPENALEX_RETRIES": "1"}),
            patch(
                "paper_search.urllib.request.urlopen",
                side_effect=[
                    http_error(429, {"Retry-After": "1"}),
                    http_error(429, {"Retry-After": "1"}),
                ],
            ) as fn,
            patch("paper_search.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(OSError, "rate limit"):
                search(query="x")
            self.assertEqual(fn.call_count, 2)
            sleep.assert_called_once_with(1.0)

        for bad in ("lots", "99", "-1", "2.5"):
            with (
                self.subTest(retries_env=bad),
                patch.dict(os.environ, {"SWARMHOLLER_OPENALEX_RETRIES": bad}),
                patch(
                    "paper_search.urllib.request.urlopen",
                    side_effect=[
                        http_error(429, {"Retry-After": "1"}),
                        http_error(429, {"Retry-After": "1"}),
                        http_error(429, {"Retry-After": "1"}),
                    ],
                ) as fn,
                patch("paper_search.time.sleep"),
            ):
                with self.assertRaisesRegex(OSError, "rate limit"):
                    search(query="x")
                self.assertEqual(fn.call_count, 3)

        with patch.dict(
            os.environ, {"SWARMHOLLER_OPENALEX_RETRY_AFTER_CAP": "not-a-number"}
        ):
            self.assertEqual(paper_search._retry_policy(), (2, 5.0))
        with patch.dict(
            os.environ, {"SWARMHOLLER_OPENALEX_RETRY_AFTER_CAP": "999"}
        ):
            self.assertEqual(paper_search._retry_policy(), (2, 5.0))
        with patch.dict(
            os.environ,
            {
                "SWARMHOLLER_OPENALEX_RETRIES": "3",
                "SWARMHOLLER_OPENALEX_RETRY_AFTER_CAP": "0",
            },
        ):
            self.assertEqual(paper_search._retry_policy(), (3, 0.0))

    def test_429_retry_applies_to_lookup_and_doi_search(self):
        responses = [
            http_error(429, {"Retry-After": "3"}),
            FakeResponse(make_work()),
        ]
        with (
            patch("paper_search.urllib.request.urlopen", side_effect=responses) as fn,
            patch("paper_search.time.sleep") as sleep,
        ):
            result = lookup(DOI)
        self.assertEqual(result, expected_candidate())
        self.assertEqual(fn.call_count, 2)
        sleep.assert_called_once_with(3.0)

        responses = [
            http_error(429, {"Retry-After": "2"}),
            FakeResponse(make_work()),
        ]
        with (
            patch("paper_search.urllib.request.urlopen", side_effect=responses) as fn,
            patch("paper_search.time.sleep") as sleep,
        ):
            results = search(query="https://doi.org/" + DOI)
        self.assertEqual(results, [expected_candidate()])
        self.assertEqual(fn.call_count, 2)
        sleep.assert_called_once_with(2.0)

    def test_timeout_and_network_errors(self):
        cases = [
            (TimeoutError("slow"), TimeoutError, "timed out"),
            (
                urllib.error.URLError(TimeoutError("slow")),
                TimeoutError,
                "timed out",
            ),
            (
                urllib.error.URLError("Name or service not known"),
                OSError,
                "Could not reach OpenAlex",
            ),
            (OSError("network down"), OSError, "Could not reach OpenAlex"),
            (IncompleteRead(b""), OSError, "Could not reach OpenAlex"),
        ]
        for error, kind, fragment in cases:
            with self.subTest(error=repr(error)):
                with patch("paper_search.urllib.request.urlopen", side_effect=error):
                    with self.assertRaises(kind) as raised:
                        search(query="x")
                self.assertIn(fragment, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
