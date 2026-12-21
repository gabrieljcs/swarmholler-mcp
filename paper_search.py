"""Discover papers through the OpenAlex works API.

Set OPENALEX_API_KEY (optional) to use a free/paid OpenAlex key when the
unauthenticated daily budget is too small.  Keys are sent only to
api.openalex.org and are never included in error messages.

SWARMHOLLER_CONTACT_EMAIL (or mailto=) is still sent when provided, but
OpenAlex's current API may ignore the legacy polite-pool parameter.

A 429 response that carries a numeric Retry-After header is retried (twice by
default) after sleeping for at most a few seconds.  A 429 without a numeric
Retry-After still fails immediately.  Optional tuning:

    SWARMHOLLER_OPENALEX_RETRIES          retries after a 429 with Retry-After
                                          (0-5, default 2; 0 disables retries)
    SWARMHOLLER_OPENALEX_RETRY_AFTER_CAP  maximum seconds to sleep before a
                                          retry (0-60, default 5)

Out-of-range or malformed env values fall back to those defaults.
``search`` accepts a 1-based ``page`` (1-1000) in addition to ``limit``.
"""

import http.client
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

from open_papers import _check_url, normalize as normalize_doi

OPENALEX_API = "https://api.openalex.org/works"
SOURCE = "openalex"
DEFAULT_LIMIT = 10
DEFAULT_TIMEOUT = 20.0
MAX_LIMIT = 10
MAX_TIMEOUT = 60.0
DEFAULT_PAGE = 1
MAX_PAGE = 1000
DEFAULT_RETRIES = 2
MAX_RETRIES = 5
DEFAULT_RETRY_AFTER_CAP = 5.0
MAX_RETRY_AFTER_CAP = 60.0
ENV_RETRIES = "SWARMHOLLER_OPENALEX_RETRIES"
ENV_RETRY_AFTER_CAP = "SWARMHOLLER_OPENALEX_RETRY_AFTER_CAP"
MAX_RESPONSE = 8 * 1024 * 1024
SELECT = (
    "id,doi,display_name,publication_year,authorships,primary_location,"
    "best_oa_location,locations,open_access,type,cited_by_count,is_retracted,"
    "publication_date,has_fulltext,relevance_score"
)
EMAIL = re.compile(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+")


def _contact(mailto):
    """Return a usable contact email from the argument or the environment."""
    if mailto is None:
        value = os.environ.get("SWARMHOLLER_CONTACT_EMAIL", "")
    elif isinstance(mailto, str):
        value = mailto
    else:
        return None
    value = value.strip()
    return value if EMAIL.fullmatch(value) else None


def _add_api_key(params):
    """Add an optional OpenAlex key; anonymous access works for light use."""
    key = os.environ.get("OPENALEX_API_KEY", "").strip()
    if key:
        params["api_key"] = key
    return params


def _timeout(timeout):
    try:
        value = float(timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError("timeout must be positive and at most 60 seconds") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise ValueError("timeout must be positive and at most 60 seconds")
    return value


def _limit(limit):
    try:
        value = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}") from exc
    if not 1 <= value <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    return value


def _page(page):
    """Validate a 1-based OpenAlex result page."""
    message = f"page must be between 1 and {MAX_PAGE}"
    if isinstance(page, bool):
        raise ValueError(message)
    try:
        value = int(page)
    except (TypeError, ValueError) as exc:
        raise ValueError(message) from exc
    if isinstance(page, float) and page != value:
        raise ValueError(message)
    if not 1 <= value <= MAX_PAGE:
        raise ValueError(message)
    return value


def _env_number(name, default, low, high, cast):
    """Read a bounded numeric env var, falling back to the default on bad input."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = cast(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or not low <= value <= high:
        return default
    return value


def _retry_policy():
    """Return (retries, sleep_cap) for 429 responses with Retry-After."""
    retries = _env_number(ENV_RETRIES, DEFAULT_RETRIES, 0, MAX_RETRIES, int)
    cap = _env_number(
        ENV_RETRY_AFTER_CAP, DEFAULT_RETRY_AFTER_CAP, 0.0, MAX_RETRY_AFTER_CAP, float
    )
    return retries, cap


def _header(headers, name):
    """Look up one header in a Message, dict, or mapping-like object."""
    if headers is None:
        return None
    get = getattr(headers, "get", None)
    if callable(get):
        try:
            value = get(name)
        except (AttributeError, KeyError, TypeError, ValueError):
            value = None
        if value is not None:
            return value
    items = getattr(headers, "items", None)
    if callable(items):
        try:
            for key, value in items():
                if str(key).lower() == name.lower():
                    return value
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
    return None


def _retry_after(exc):
    """Return numeric Retry-After seconds from an HTTPError, or None.

    Only a non-negative finite number is accepted; a missing header, an
    HTTP-date, or garbage means "do not retry", preserving the immediate
    user-safe rate-limit error.
    """
    value = _header(getattr(exc, "headers", None), "Retry-After")
    if value is None:
        value = _header(getattr(exc, "hdrs", None), "Retry-After")
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _fields(query, title, author):
    values = []
    for value in (query, title, author):
        if value is None:
            values.append("")
        elif not isinstance(value, str):
            raise ValueError("Search fields must be text")
        else:
            values.append(value.strip())
    return values


def _request_json(url, timeout, missing_ok=False):
    """Return decoded JSON, or None for a 404, with user-safe failures.

    A 429 with a numeric Retry-After is retried a bounded number of times;
    without that header it fails at once with the usual rate-limit message.
    """
    retries, sleep_cap = _retry_policy()
    attempt = 0
    while True:
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "swarmholler/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = getattr(response, "status", 200)
                data = response.read(MAX_RESPONSE + 1)
            break
        except urllib.error.HTTPError as exc:
            code = exc.code
            retry_after = _retry_after(exc) if code == 429 else None
            close = getattr(exc, "close", None)
            if close is not None:
                close()
            if code == 404 and missing_ok:
                return None
            if code == 429:
                if retry_after is not None and attempt < retries:
                    attempt += 1
                    time.sleep(min(retry_after, sleep_cap))
                    continue
                raise OSError(
                    "OpenAlex rate limit reached (HTTP 429). Try again later."
                ) from exc
            raise OSError(f"OpenAlex returned HTTP {code}") from exc
        except TimeoutError as exc:
            raise TimeoutError("OpenAlex request timed out") from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", "")
            if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
                raise TimeoutError("OpenAlex request timed out") from exc
            raise OSError("Could not reach OpenAlex") from exc
        except http.client.HTTPException as exc:
            raise OSError("Could not reach OpenAlex") from exc
        except OSError as exc:
            raise OSError("Could not reach OpenAlex") from exc
    if status != 200:
        if status == 429:
            raise OSError("OpenAlex rate limit reached (HTTP 429). Try again later.")
        raise OSError(f"OpenAlex returned HTTP {status}")
    if len(data) > MAX_RESPONSE:
        raise ValueError("OpenAlex response was too large")
    try:
        return json.loads(data)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("OpenAlex returned invalid JSON") from exc


def _safe_https(value):
    """Return a trimmed public HTTPS URL, or None for anything unsafe."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    try:
        _check_url(value)
    except ValueError:
        return None
    return value


def _string(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _float(value):
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    ):
        return float(value)
    return None


def _source_id(value):
    if not isinstance(value, str):
        return None
    match = re.search(r"(?:^|/)(W\d+)$", value.strip(), re.IGNORECASE)
    if not match:
        return None
    return SOURCE + ":" + match.group(1).upper()


def _doi(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return normalize_doi(value)
    except ValueError:
        return None


def _authors(authorships):
    names = []
    if not isinstance(authorships, list):
        return names
    for authorship in authorships:
        if not isinstance(authorship, dict):
            continue
        author = authorship.get("author")
        name = author.get("display_name") if isinstance(author, dict) else None
        if not isinstance(name, str) or not name.strip():
            name = authorship.get("raw_author_name")
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


def _venue(primary):
    if not isinstance(primary, dict):
        return None
    source = primary.get("source")
    if isinstance(source, dict):
        return _string(source.get("display_name"))
    return None


def _landing_url(work, doi, source_id):
    if doi:
        return "https://doi.org/" + quote(doi, safe="/")
    for key in ("primary_location", "best_oa_location"):
        location = work.get(key)
        if isinstance(location, dict):
            url = _safe_https(location.get("landing_page_url"))
            if url:
                return url
    return "https://openalex.org/" + source_id.split(":", 1)[1]


def candidate(work):
    """Normalize one OpenAlex work into a candidate dict, or return None."""
    if not isinstance(work, dict):
        return None
    source_id = _source_id(work.get("id"))
    if source_id is None:
        return None
    doi = _doi(work.get("doi"))
    locations = [
        location
        for location in work.get("locations") or []
        if isinstance(location, dict)
    ]
    pdf_urls = []
    for location in [
        work.get("best_oa_location"),
        work.get("primary_location"),
        *locations,
    ]:
        if not isinstance(location, dict) or location.get("is_oa") is not True:
            continue
        url = _safe_https(location.get("pdf_url"))
        if url and url not in pdf_urls:
            pdf_urls.append(url)
    open_access = work.get("open_access")
    open_access = open_access if isinstance(open_access, dict) else {}
    landing = _landing_url(work, doi, source_id)
    return {
        "title": _string(work.get("display_name")) or "",
        "author": "; ".join(_authors(work.get("authorships"))),
        "year": _int(work.get("publication_year")),
        "doi": doi,
        "is_open_access": open_access.get("is_oa") is True or bool(pdf_urls),
        "pdf_url": pdf_urls[0] if pdf_urls else None,
        "pdf_urls": pdf_urls,
        "url": landing,
        "landing_url": landing,
        "source_id": source_id,
        "source": SOURCE,
        "venue": _venue(work.get("primary_location")),
        "type": _string(work.get("type")),
        "publication_date": _string(work.get("publication_date")),
        "cited_by_count": _int(work.get("cited_by_count")) or 0,
        "open_access_status": _string(open_access.get("oa_status")),
        "is_retracted": work.get("is_retracted") is True,
        "has_fulltext": work.get("has_fulltext") is True,
        "relevance_score": _float(work.get("relevance_score")),
    }


def lookup(doi, timeout=DEFAULT_TIMEOUT, mailto=None):
    """Look up one OpenAlex work by DOI. Returns a candidate dict or None."""
    doi = normalize_doi(doi)
    timeout = _timeout(timeout)
    params = {"select": SELECT}
    contact = _contact(mailto)
    if contact:
        params["mailto"] = contact
    _add_api_key(params)
    url = (
        OPENALEX_API
        + "/https://doi.org/"
        + quote(doi, safe="/")
        + "?"
        + urlencode(params)
    )
    work = _request_json(url, timeout, missing_ok=True)
    if work is None:
        return None
    if not isinstance(work, dict):
        raise ValueError("OpenAlex returned an unexpected response")
    return candidate(work)


def search(
    query="",
    title="",
    author="",
    limit=DEFAULT_LIMIT,
    timeout=DEFAULT_TIMEOUT,
    mailto=None,
    page=DEFAULT_PAGE,
):
    """Search OpenAlex works and return normalized candidates.

    ``query`` is free text searched across titles, abstracts and full text.
    ``title`` and ``author`` restrict results with OpenAlex search filters.
    A ``query`` containing only a DOI is treated as an exact DOI lookup.
    ``page`` is 1-based (1-1000); each page holds up to ``limit`` results.
    """
    query, title, author = _fields(query, title, author)
    limit = _limit(limit)
    page = _page(page)
    timeout = _timeout(timeout)
    contact = _contact(mailto)
    if not (query or title or author):
        return []
    if query and not title and not author:
        try:
            doi = normalize_doi(query)
        except ValueError:
            doi = None
        if doi:
            work = lookup(doi, timeout=timeout, mailto=mailto)
            return [work] if work else []
    params = {"per-page": str(limit), "page": str(page), "select": SELECT}
    _add_api_key(params)
    if query:
        params["search"] = query
    filters = []
    if title:
        filters.append("title.search:" + title)
    if author:
        filters.append("raw_author_name.search:" + author)
    if filters:
        params["filter"] = ",".join(filters)
    if contact:
        params["mailto"] = contact
    url = OPENALEX_API + "?" + urlencode(params)
    data = _request_json(url, timeout)
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("OpenAlex returned an unexpected response")
    results = []
    for work in data["results"]:
        normalized = candidate(work)
        if normalized is not None:
            results.append(normalized)
    return results
