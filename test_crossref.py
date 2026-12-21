import json
import os
import unittest
import urllib.error
from http.client import IncompleteRead
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import crossref
from crossref import candidate, lookup, search

DOI = "10.21105/joss.00024"
UA = "swarmholler/1.0"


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
        "DOI": "10.21105/JOSS.00024",
        "title": ["The state of OA: a large-scale analysis"],
        "author": [
            {"given": "Heather", "family": "Piwowar"},
            {"given": "Jason", "family": "Priem"},
            {"name": "Open Access Consortium"},
            {"given": "OnlyGiven"},
            {"family": "OnlyFamily"},
            {"given": " ", "family": " "},
            "not an author",
        ],
        "issued": {"date-parts": [[2018, 2, 13]]},
        "published": {"date-parts": [[2018, 2]]},
        "container-title": ["PeerJ"],
        "type": "journal-article",
        "is-referenced-by-count": 123,
        "link": [
            {
                "URL": "https://example.org/best.pdf",
                "content-type": "application/pdf",
                "content-version": "vor",
            },
            {"URL": "https://example.org/text.xml", "content-type": "application/xml"},
            {
                "URL": "http://example.org/insecure.pdf",
                "content-type": "application/pdf",
            },
            {
                "URL": "https://user:pass@example.org/secret.pdf",
                "content-type": "application/pdf",
            },
            {"URL": "https://localhost/private.pdf", "content-type": "application/pdf"},
            {
                "URL": "https://example.org/primary.pdf",
                "content-type": "application/pdf; charset=binary",
            },
            {"URL": "https://example.org/best.pdf", "content-type": "application/pdf"},
            {"URL": "https://example.org/other.pdf", "content-type": "APPLICATION/PDF"},
            "not a link",
            None,
            {"URL": "https://example.org/no-type.pdf"},
            {"URL": "https://example.org/wrong.pdf", "content-type": "application/pdfx"},
            {"content-type": "application/pdf"},
            {"URL": 42, "content-type": "application/pdf"},
        ],
        "URL": "https://doi.org/10.21105/joss.00024",
        "publisher": "The Open Journal",
        "volume": "3",
        "issue": "25",
        "page": "e00024",
        "ISSN": ["1234-5678"],
        "subject": ["Open access", "Scholarly publishing"],
        "license": [
            {
                "URL": "https://creativecommons.org/licenses/by/4.0/",
                "content-version": "vor",
            },
            {"URL": "http://creativecommons.org/licenses/by/4.0/"},
            {"URL": "https://creativecommons.org/licenses/by/4.0/"},
            "not a license",
        ],
        "abstract": (
            "<jats:p>An <jats:italic>open</jats:italic> analysis &amp; review."
            "</jats:p>"
        ),
        "score": 42.5,
    }
    work.update(overrides)
    return work


def expected_candidate():
    return {
        "title": "The state of OA: a large-scale analysis",
        "author": (
            "Heather Piwowar; Jason Priem; Open Access Consortium; "
            "OnlyGiven; OnlyFamily"
        ),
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
        "source_id": "crossref:" + DOI,
        "source": "crossref",
        "venue": "PeerJ",
        "type": "journal-article",
        "publication_date": "2018-02-13",
        "cited_by_count": 123,
        "open_access_status": None,
        "is_retracted": False,
        "has_fulltext": True,
        "relevance_score": 42.5,
        "publisher": "The Open Journal",
        "volume": "3",
        "issue": "25",
        "pages": "e00024",
        "issn": ["1234-5678"],
        "subjects": ["Open access", "Scholarly publishing"],
        "license_urls": ["https://creativecommons.org/licenses/by/4.0/"],
        "abstract": "An open analysis & review.",
    }


def http_error(code, headers=None):
    return urllib.error.HTTPError(
        "https://api.crossref.org/works", code, "error", headers, None
    )


def work_payload(work=None):
    return {"status": "ok", "message-type": "work", "message": make_work() if work is None else work}


def search_payload(items):
    return {
        "status": "ok",
        "message-type": "work-list",
        "message": {"total-results": len(items), "items": items},
    }


def request_mailto(request):
    return parse_qs(urlsplit(request.full_url).query).get("mailto")


class CrossrefCandidateTests(unittest.TestCase):
    def test_candidate_shape(self):
        self.assertEqual(candidate(make_work()), expected_candidate())

    def test_candidate_minimal_defaults(self):
        bare = candidate({"DOI": "10.5555/ABC"})
        self.assertEqual(
            bare,
            {
                "title": "",
                "author": "",
                "year": None,
                "doi": "10.5555/abc",
                "is_open_access": False,
                "pdf_url": None,
                "pdf_urls": [],
                "url": "https://doi.org/10.5555/abc",
                "landing_url": "https://doi.org/10.5555/abc",
                "source_id": "crossref:10.5555/abc",
                "source": "crossref",
                "venue": None,
                "type": None,
                "publication_date": None,
                "cited_by_count": 0,
                "open_access_status": None,
                "is_retracted": False,
                "has_fulltext": False,
                "relevance_score": None,
                "publisher": None,
                "volume": None,
                "issue": None,
                "pages": None,
                "issn": [],
                "subjects": [],
                "license_urls": [],
                "abstract": None,
            },
        )

    def test_candidate_requires_usable_doi_and_supports_fallback(self):
        for bad in (
            None,
            "not a dict",
            [],
            {},
            {"title": ["No DOI"]},
            {"DOI": "not a doi", "title": ["Bad DOI"]},
            {"DOI": 42},
        ):
            with self.subTest(value=bad):
                self.assertIsNone(candidate(bad))

        fallback = candidate(
            {"title": ["No DOI returned"]},
            fallback_doi="https://doi.org/10.5555/ABC",
        )
        self.assertEqual(fallback["doi"], "10.5555/abc")
        self.assertEqual(fallback["source_id"], "crossref:10.5555/abc")
        self.assertEqual(fallback["url"], "https://doi.org/10.5555/abc")
        self.assertEqual(fallback["title"], "No DOI returned")

        # A usable DOI from the record wins over the fallback.
        work = candidate({"DOI": "10.1234/real"}, fallback_doi="10.5555/other")
        self.assertEqual(work["doi"], "10.1234/real")
        # An unusable fallback does not rescue a work without a DOI.
        self.assertIsNone(candidate({}, fallback_doi="bad"))

    def test_candidate_doi_normalization(self):
        for raw in (
            "https://doi.org/10.21105/JOSS.00024",
            "http://dx.doi.org/10.21105/joss.00024",
            "doi: 10.21105/JOSS.00024",
            "10.21105/JOSS.00024",
        ):
            with self.subTest(raw=raw):
                result = candidate(make_work(DOI=raw))
                self.assertEqual(result["doi"], DOI)
                self.assertEqual(result["source_id"], "crossref:" + DOI)
                self.assertEqual(result["url"], "https://doi.org/" + DOI)

    def test_candidate_title_cleaning_and_fallbacks(self):
        result = candidate(
            make_work(
                title=["<i>Open</i> &amp; reproducible: a study", "Ignored second"],
                **{"short-title": ["Short"]},
            )
        )
        self.assertEqual(result["title"], "Open & reproducible: a study")

        self.assertEqual(
            candidate(make_work(title=[], **{"short-title": ["Short"]}))["title"],
            "Short",
        )
        self.assertEqual(
            candidate(make_work(title=[" ", "<b>  </b>"], **{"short-title": "  "}))["title"],
            "",
        )
        self.assertEqual(
            candidate(make_work(title="Plain string title"))["title"],
            "Plain string title",
        )

    def test_candidate_authors_tolerate_malformed_entries(self):
        result = candidate(
            make_work(
                author=[
                    None,
                    "x",
                    {},
                    {"given": "  Ada  ", "family": " Lovelace "},
                    {"given": "Grace"},
                    {"family": "Hopper"},
                    {"given": "", "family": "", "name": "The Consortium"},
                    {"name": "   "},
                    {"given": "  ", "family": " "},
                ]
            )
        )
        self.assertEqual(
            result["author"],
            "Ada Lovelace; Grace; Hopper; The Consortium",
        )
        self.assertEqual(candidate(make_work(author="not a list"))["author"], "")

    def test_candidate_date_fallbacks(self):
        work = make_work(issued=None, published=None, **{"published-print": {"date-parts": [["2019", "7"]]}})
        result = candidate(work)
        self.assertEqual(result["year"], 2019)
        self.assertEqual(result["publication_date"], "2019-07")

        work = make_work(
            issued={"date-parts": [[]]},
            published={"date-parts": [[None]]},
            **{"published-online": {"date-parts": [[2020, 13, 40]]}},
        )
        result = candidate(work)
        self.assertEqual(result["year"], 2020)
        self.assertEqual(result["publication_date"], "2020")

        work = make_work(
            issued=None,
            published=None,
            **{
                "published-print": None,
                "published-online": {"date-parts": "bad"},
                "created": {"date-parts": [[2021, 4, 5]]},
            },
        )
        result = candidate(work)
        self.assertEqual(result["year"], 2021)
        self.assertEqual(result["publication_date"], "2021-04-05")

        work = make_work(
            issued=None,
            published=None,
            **{
                "published-print": None,
                "published-online": None,
                "created": {"date-parts": [[0]]},
            },
        )
        result = candidate(work)
        self.assertIsNone(result["year"])
        self.assertIsNone(result["publication_date"])

    def test_candidate_pdf_links_are_strict_https_pdf_only(self):
        result = candidate(
            make_work(
                link=[
                    {"URL": "http://example.org/http.pdf", "content-type": "application/pdf"},
                    {"URL": "https://127.0.0.1/local.pdf", "content-type": "application/pdf"},
                    {"URL": "https://example.org:8443/port.pdf", "content-type": "application/pdf"},
                    {"URL": "javascript:alert(1)", "content-type": "application/pdf"},
                    {"URL": "https://example.org/landing", "content-type": "text/html"},
                    {"URL": "https://example.org/a.xml", "content-type": "application/xml"},
                ]
            )
        )
        self.assertEqual(result["pdf_urls"], [])
        self.assertIsNone(result["pdf_url"])
        self.assertFalse(result["is_open_access"])
        self.assertFalse(result["has_fulltext"])

        # A safe public HTTPS PDF link is the only thing that counts as OA here,
        # even when its URL says "closed" in the filename.
        result = candidate(
            make_work(
                link=[
                    {
                        "URL": "https://example.org/closed.pdf",
                        "content-type": "application/pdf",
                    }
                ]
            )
        )
        self.assertEqual(result["pdf_urls"], ["https://example.org/closed.pdf"])
        self.assertEqual(result["pdf_url"], "https://example.org/closed.pdf")
        self.assertTrue(result["is_open_access"])

        for bad_link in (None, "nope", {}, [1, 2], [{"content-type": "application/pdf"}]):
            with self.subTest(link=bad_link):
                self.assertEqual(candidate(make_work(link=bad_link))["pdf_urls"], [])

    def test_candidate_retraction_and_metadata_coercion(self):
        self.assertFalse(candidate(make_work())["is_retracted"])
        self.assertTrue(candidate(make_work(**{"is-retracted": True}))["is_retracted"])
        self.assertTrue(candidate(make_work(is_retracted=True))["is_retracted"])
        self.assertTrue(
            candidate(make_work(**{"updated-by": [{"type": "retraction", "DOI": "x"}]}))[
                "is_retracted"
            ]
        )
        self.assertFalse(
            candidate(
                make_work(**{"updated-by": [{"type": "correction"}, "nope", None]})
            )["is_retracted"]
        )
        self.assertFalse(
            candidate(make_work(**{"update-to": [{"type": "retraction"}]}))[
                "is_retracted"
            ]
        )

        result = candidate(
            make_work(
                **{
                    "is-referenced-by-count": -5,
                    "score": "high",
                    "ISSN": ["1234-5678", "1234-5678", " ", 5],
                    "subject": ["A", "A", None, {"x": 1}],
                    "license": "not a list",
                }
            )
        )
        self.assertEqual(result["cited_by_count"], 0)
        self.assertIsNone(result["relevance_score"])
        self.assertEqual(result["issn"], ["1234-5678"])
        self.assertEqual(result["subjects"], ["A"])
        self.assertEqual(result["license_urls"], [])

        result = candidate(
            make_work(
                **{
                    "is-referenced-by-count": True,
                    "score": 3,
                    "volume": " 1 ",
                    "issue": None,
                    "page": " 1-10 ",
                }
            )
        )
        self.assertEqual(result["cited_by_count"], 0)
        self.assertEqual(result["relevance_score"], 3.0)
        self.assertEqual(result["volume"], "1")
        self.assertIsNone(result["issue"])
        self.assertEqual(result["pages"], "1-10")

        long_abstract = "word " * 1000
        result = candidate(make_work(abstract=long_abstract))
        self.assertLessEqual(len(result["abstract"]), 2000)
        self.assertFalse(result["abstract"].endswith(" "))


class CrossrefLookupTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_lookup_request_and_result(self):
        with patch(
            "crossref.urllib.request.urlopen",
            return_value=FakeResponse(work_payload()),
        ) as fn:
            result = lookup("https://doi.org/10.21105/JOSS.00024", timeout=7)
        self.assertEqual(result, expected_candidate())
        call = fn.call_args
        self.assertEqual(call.kwargs["timeout"], 7.0)
        request = call.args[0]
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(request.get_header("User-agent"), UA)
        parts = urlsplit(request.full_url)
        self.assertEqual(parts.scheme, "https")
        self.assertEqual(parts.netloc, "api.crossref.org")
        self.assertEqual(parts.path, "/works/10.21105%2Fjoss.00024")
        self.assertEqual(parse_qs(parts.query), {})
        self.assertNotIn("api_key", request.full_url)

    def test_lookup_quotes_special_doi_characters_in_path(self):
        doi = "10.1234/a?b#c"
        with patch(
            "crossref.urllib.request.urlopen",
            return_value=FakeResponse(work_payload(make_work(DOI=doi))),
        ) as fn:
            result = lookup(doi)
        self.assertEqual(result["doi"], doi)
        path = urlsplit(fn.call_args.args[0].full_url).path
        self.assertEqual(path, "/works/10.1234%2Fa%3Fb%23c")
        self.assertNotIn("?", path)
        self.assertNotIn("#", path)

    def test_lookup_mailto_and_user_agent(self):
        with patch.dict(
            os.environ, {"SWARMHOLLER_CONTACT_EMAIL": "reader+tag@example.org"}
        ):
            with patch(
                "crossref.urllib.request.urlopen",
                return_value=FakeResponse(work_payload()),
            ) as fn:
                lookup(DOI)
            request = fn.call_args.args[0]
            self.assertEqual(request_mailto(request), ["reader+tag@example.org"])
            self.assertEqual(
                request.get_header("User-agent"), UA + " (mailto:reader+tag@example.org)"
            )

        with patch.dict(os.environ, {"SWARMHOLLER_CONTACT_EMAIL": "env@example.org"}):
            with patch(
                "crossref.urllib.request.urlopen",
                return_value=FakeResponse(work_payload()),
            ) as fn:
                lookup(DOI, mailto="explicit@example.org")
            request = fn.call_args.args[0]
            self.assertEqual(request_mailto(request), ["explicit@example.org"])
            self.assertEqual(
                request.get_header("User-agent"), UA + " (mailto:explicit@example.org)"
            )

        for bad in ("not-an-email", "a@b", 42, ["x@example.org"]):
            with (
                self.subTest(mailto=bad),
                patch.dict(
                    os.environ, {"SWARMHOLLER_CONTACT_EMAIL": "env@example.org"}
                ),
                patch(
                    "crossref.urllib.request.urlopen",
                    return_value=FakeResponse(work_payload()),
                ) as fn,
            ):
                lookup(DOI, mailto=bad)
            request = fn.call_args.args[0]
            self.assertIsNone(request_mailto(request))
            self.assertEqual(request.get_header("User-agent"), UA)

        with patch.dict(os.environ, {"SWARMHOLLER_CONTACT_EMAIL": "not an email"}):
            with patch(
                "crossref.urllib.request.urlopen",
                return_value=FakeResponse(work_payload()),
            ) as fn:
                lookup(DOI)
            request = fn.call_args.args[0]
            self.assertIsNone(request_mailto(request))
            self.assertEqual(request.get_header("User-agent"), UA)

    def test_lookup_missing_doi_is_none(self):
        with patch(
            "crossref.urllib.request.urlopen", side_effect=http_error(404)
        ) as fn:
            self.assertIsNone(lookup(DOI))
        fn.assert_called_once()

    def test_lookup_invalid_doi_does_not_hit_network(self):
        with patch("crossref.urllib.request.urlopen") as fn:
            for bad in (
                "",
                "not a doi",
                "10.21105/../bad",
                "https://example.org/not-a-doi",
                "10.21105/with spaces",
                None,
                42,
            ):
                with self.subTest(value=bad):
                    with self.assertRaises(ValueError):
                        lookup(bad)
            fn.assert_not_called()

    def test_lookup_uses_fallback_doi_when_record_omits_it(self):
        payload = {"status": "ok", "message": {"title": ["Fallback title"]}}
        with patch(
            "crossref.urllib.request.urlopen", return_value=FakeResponse(payload)
        ):
            result = lookup("https://doi.org/10.5555/ABC")
        self.assertEqual(result["doi"], "10.5555/abc")
        self.assertEqual(result["source_id"], "crossref:10.5555/abc")
        self.assertEqual(result["title"], "Fallback title")
        self.assertFalse(result["is_open_access"])

    def test_lookup_unexpected_response_shapes(self):
        for payload in (
            [],
            "text",
            {"status": "ok"},
            {"status": "ok", "message": "nope"},
            {"status": "ok", "message": []},
            {"status": "ok", "message": None},
        ):
            with self.subTest(payload=payload), patch(
                "crossref.urllib.request.urlopen",
                return_value=FakeResponse(payload),
            ):
                with self.assertRaisesRegex(ValueError, "unexpected response"):
                    lookup(DOI)

    def test_lookup_http_errors(self):
        for code, fragment in (
            (500, "HTTP 500"),
            (503, "HTTP 503"),
            (429, "rate limit"),
            (403, "HTTP 403"),
        ):
            with self.subTest(code=code):
                with patch(
                    "crossref.urllib.request.urlopen", side_effect=http_error(code)
                ):
                    with self.assertRaises(OSError) as raised:
                        lookup(DOI)
                self.assertIn(fragment, str(raised.exception))
                self.assertTrue(str(raised.exception).startswith("Crossref"))

        for status, fragment in ((503, "HTTP 503"), (429, "rate limit")):
            with self.subTest(status=status):
                with patch(
                    "crossref.urllib.request.urlopen",
                    return_value=FakeResponse({}, status=status),
                ):
                    with self.assertRaises(OSError) as raised:
                        lookup(DOI)
                self.assertIn(fragment, str(raised.exception))

    def test_lookup_timeout_and_network_errors(self):
        cases = [
            (TimeoutError("slow"), TimeoutError, "timed out"),
            (urllib.error.URLError(TimeoutError("slow")), TimeoutError, "timed out"),
            (urllib.error.URLError("Name or service not known"), OSError, "Could not reach Crossref"),
            (OSError("network down"), OSError, "Could not reach Crossref"),
            (IncompleteRead(b""), OSError, "Could not reach Crossref"),
        ]
        for error, kind, fragment in cases:
            with self.subTest(error=repr(error)):
                with patch("crossref.urllib.request.urlopen", side_effect=error):
                    with self.assertRaises(kind) as raised:
                        lookup(DOI)
                self.assertIn(fragment, str(raised.exception))

    def test_lookup_malformed_json_and_oversize(self):
        with patch(
            "crossref.urllib.request.urlopen",
            return_value=FakeResponse(b"<html>oops</html>"),
        ):
            with self.assertRaisesRegex(ValueError, "invalid JSON"):
                lookup(DOI)
        with (
            patch.object(crossref, "MAX_RESPONSE", 5),
            patch(
                "crossref.urllib.request.urlopen",
                return_value=FakeResponse(work_payload()),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "too large"):
                lookup(DOI)

    def test_lookup_timeout_validation(self):
        with patch("crossref.urllib.request.urlopen") as fn:
            for bad in (0, -1, 61, float("inf"), "slow", None):
                with self.subTest(timeout=bad):
                    with self.assertRaises(ValueError):
                        lookup(DOI, timeout=bad)
            fn.assert_not_called()


class CrossrefSearchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_search_request_parameters_and_result(self):
        with patch(
            "crossref.urllib.request.urlopen",
            return_value=FakeResponse(search_payload([make_work()])),
        ) as fn:
            results = search(
                query="open, access: PDF",
                title="The state of OA",
                author="Piwowar",
                limit=3,
                timeout=12,
                page=2,
            )
        self.assertEqual(results, [expected_candidate()])
        call = fn.call_args
        self.assertEqual(call.kwargs["timeout"], 12.0)
        request = call.args[0]
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(request.get_header("User-agent"), UA)
        parts = urlsplit(request.full_url)
        self.assertEqual(parts.scheme, "https")
        self.assertEqual(parts.netloc, "api.crossref.org")
        self.assertEqual(parts.path, "/works")
        query = parse_qs(parts.query)
        self.assertEqual(query["query"], ["open, access: PDF"])
        self.assertEqual(query["query.title"], ["The state of OA"])
        self.assertEqual(query["query.author"], ["Piwowar"])
        self.assertEqual(query["rows"], ["3"])
        self.assertEqual(query["offset"], ["3"])
        self.assertNotIn("mailto", query)

    def test_search_pagination_offset(self):
        for page, limit, expected_offset in (
            (1, 10, "0"),
            (2, 3, "3"),
            (3, 2, "4"),
            (1000, 1, "999"),
        ):
            with (
                self.subTest(page=page, limit=limit),
                patch(
                    "crossref.urllib.request.urlopen",
                    return_value=FakeResponse(search_payload([])),
                ) as fn,
            ):
                self.assertEqual(search(query="x", limit=limit, page=page), [])
                query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
                self.assertEqual(query["rows"], [str(limit)])
                self.assertEqual(query["offset"], [expected_offset])

    def test_search_field_combinations(self):
        cases = [
            ({"query": "graph neural networks"}, {"query": ["graph neural networks"]}),
            ({"title": "Attention, memory, and learning"}, {"query.title": ["Attention, memory, and learning"]}),
            ({"author": "Le Guin"}, {"query.author": ["Le Guin"]}),
            (
                {"title": "A", "author": "B"},
                {"query.title": ["A"], "query.author": ["B"]},
            ),
            (
                {"query": "Q", "title": "T", "author": "A"},
                {"query": ["Q"], "query.title": ["T"], "query.author": ["A"]},
            ),
        ]
        for kwargs, expected in cases:
            with (
                self.subTest(kwargs=kwargs),
                patch(
                    "crossref.urllib.request.urlopen",
                    return_value=FakeResponse(search_payload([])),
                ) as fn,
            ):
                self.assertEqual(search(limit=2, **kwargs), [])
                query = parse_qs(urlsplit(fn.call_args.args[0].full_url).query)
                for key, values in expected.items():
                    self.assertEqual(query[key], values)
                all_field_keys = {"query", "query.title", "query.author"}
                self.assertEqual(
                    all_field_keys & set(query), all_field_keys & set(expected)
                )

    def test_search_user_text_is_query_encoded(self):
        with patch(
            "crossref.urllib.request.urlopen",
            return_value=FakeResponse(search_payload([])),
        ) as fn:
            search(query="a&b?c#d", title="x&y: z", author="O'Neil & Sons")
        parts = urlsplit(fn.call_args.args[0].full_url)
        self.assertNotIn("a&b", parts.query)
        query = parse_qs(parts.query)
        self.assertEqual(query["query"], ["a&b?c#d"])
        self.assertEqual(query["query.title"], ["x&y: z"])
        self.assertEqual(query["query.author"], ["O'Neil & Sons"])

    def test_search_empty_and_invalid_parameters(self):
        with patch("crossref.urllib.request.urlopen") as fn:
            for kwargs in (
                {},
                {"query": "  "},
                {"title": " "},
                {"author": ""},
                {"query": None, "title": None, "author": None},
            ):
                with self.subTest(kwargs=kwargs):
                    self.assertEqual(search(**kwargs), [])
            for bad in (0, 101, -1, None, "many", 2.5, True):
                with self.subTest(limit=bad):
                    with self.assertRaisesRegex(ValueError, "limit"):
                        search(query="x", limit=bad)
            for bad in (0, -1, 1001, None, "many", 2.5, True, "2.5"):
                with self.subTest(page=bad):
                    with self.assertRaisesRegex(ValueError, "page"):
                        search(query="x", page=bad)
            for bad in (0, -1, 61, float("inf"), "slow", None):
                with self.subTest(timeout=bad):
                    with self.assertRaisesRegex(ValueError, "timeout"):
                        search(query="x", timeout=bad)
            with self.assertRaises(ValueError):
                search(query=42)
            with self.assertRaises(ValueError):
                search(title=["x"])
            with self.assertRaises(ValueError):
                search(author={"name": "x"})
            fn.assert_not_called()

        with patch(
            "crossref.urllib.request.urlopen",
            return_value=FakeResponse(search_payload([])),
        ) as fn:
            search(query="x", limit=100, timeout=60)
            self.assertEqual(fn.call_args.kwargs["timeout"], 60.0)
            search(query="x", limit=1, timeout=0.5)
            self.assertEqual(fn.call_args.kwargs["timeout"], 0.5)

    def test_search_empty_fields_do_not_validate_page_or_call_network(self):
        with patch("crossref.urllib.request.urlopen") as fn:
            # Fields are validated first; with no search terms there is no request.
            self.assertEqual(search(page=1000), [])
            self.assertEqual(search(limit=100), [])
            fn.assert_not_called()
            with self.assertRaisesRegex(ValueError, "page"):
                search(page=0)
            with self.assertRaisesRegex(ValueError, "limit"):
                search(limit=0)

    def test_search_mailto_from_env_and_argument(self):
        with patch.dict(
            os.environ, {"SWARMHOLLER_CONTACT_EMAIL": "reader+tag@example.org"}
        ):
            with patch(
                "crossref.urllib.request.urlopen",
                return_value=FakeResponse(search_payload([])),
            ) as fn:
                search(query="x")
            request = fn.call_args.args[0]
            self.assertEqual(request_mailto(request), ["reader+tag@example.org"])
            self.assertEqual(
                request.get_header("User-agent"), UA + " (mailto:reader+tag@example.org)"
            )
        with patch.dict(os.environ, {"SWARMHOLLER_CONTACT_EMAIL": "env@example.org"}):
            with patch(
                "crossref.urllib.request.urlopen",
                return_value=FakeResponse(search_payload([])),
            ) as fn:
                search(query="x", mailto="explicit@example.org")
            request = fn.call_args.args[0]
            self.assertEqual(request_mailto(request), ["explicit@example.org"])
            self.assertEqual(
                request.get_header("User-agent"), UA + " (mailto:explicit@example.org)"
            )
        with patch.dict(os.environ, {"SWARMHOLLER_CONTACT_EMAIL": "not an email"}):
            with patch(
                "crossref.urllib.request.urlopen",
                return_value=FakeResponse(search_payload([])),
            ) as fn:
                search(query="x")
            request = fn.call_args.args[0]
            self.assertIsNone(request_mailto(request))
            self.assertEqual(request.get_header("User-agent"), UA)

    def test_search_404_returns_empty_and_other_http_errors_raise(self):
        with patch("crossref.urllib.request.urlopen", side_effect=http_error(404)):
            self.assertEqual(search(query="x"), [])
        for code, fragment in ((500, "HTTP 500"), (429, "rate limit")):
            with self.subTest(code=code):
                with patch(
                    "crossref.urllib.request.urlopen", side_effect=http_error(code)
                ):
                    with self.assertRaises(OSError) as raised:
                        search(query="x")
                self.assertIn(fragment, str(raised.exception))
                self.assertTrue(str(raised.exception).startswith("Crossref"))

    def test_search_non_200_status_and_timeouts(self):
        with patch(
            "crossref.urllib.request.urlopen",
            return_value=FakeResponse({}, status=503),
        ):
            with self.assertRaisesRegex(OSError, "HTTP 503"):
                search(query="x")
        cases = [
            (TimeoutError("slow"), TimeoutError, "timed out"),
            (urllib.error.URLError(TimeoutError("slow")), TimeoutError, "timed out"),
            (urllib.error.URLError("Name or service not known"), OSError, "Could not reach Crossref"),
            (OSError("network down"), OSError, "Could not reach Crossref"),
            (IncompleteRead(b""), OSError, "Could not reach Crossref"),
        ]
        for error, kind, fragment in cases:
            with self.subTest(error=repr(error)):
                with patch("crossref.urllib.request.urlopen", side_effect=error):
                    with self.assertRaises(kind) as raised:
                        search(query="x")
                self.assertIn(fragment, str(raised.exception))

    def test_search_malformed_response_shapes(self):
        for payload in (
            [],
            "text",
            {"status": "ok"},
            {"status": "ok", "message": "nope"},
            {"status": "ok", "message": {}},
            {"status": "ok", "message": {"items": "nope"}},
            {"status": "ok", "message": {"items": {}}},
            {"status": "ok", "message": {"items": None}},
        ):
            with self.subTest(payload=payload), patch(
                "crossref.urllib.request.urlopen",
                return_value=FakeResponse(payload),
            ):
                with self.assertRaisesRegex(ValueError, "unexpected response"):
                    search(query="x")

        with patch(
            "crossref.urllib.request.urlopen",
            return_value=FakeResponse(b"not json"),
        ):
            with self.assertRaisesRegex(ValueError, "invalid JSON"):
                search(query="x")
        with (
            patch.object(crossref, "MAX_RESPONSE", 5),
            patch(
                "crossref.urllib.request.urlopen",
                return_value=FakeResponse(search_payload([])),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "too large"):
                search(query="x")

    def test_search_skips_malformed_items(self):
        payload = search_payload(
            [
                None,
                "nope",
                {"title": ["No DOI"]},
                {"DOI": "not a doi", "title": ["Bad DOI"]},
                make_work(),
                {"DOI": "10.5555/XYZ", "title": ["Second paper"]},
            ]
        )
        with patch(
            "crossref.urllib.request.urlopen", return_value=FakeResponse(payload)
        ):
            results = search(query="papers", limit=5)
        self.assertEqual(
            [result["source_id"] for result in results],
            ["crossref:" + DOI, "crossref:10.5555/xyz"],
        )
        self.assertEqual(results[1]["title"], "Second paper")
        self.assertIsNone(results[1]["pdf_url"])
        self.assertFalse(results[1]["is_open_access"])

    def test_search_empty_items(self):
        with patch(
            "crossref.urllib.request.urlopen",
            return_value=FakeResponse(search_payload([])),
        ):
            self.assertEqual(search(query="nothing"), [])


if __name__ == "__main__":
    unittest.main()
