"""Public Crossref metadata fallback for paper discovery.

No API key is used.  Requests go to https://api.crossref.org and include a
``mailto`` polite-pool parameter (explicit argument or
``SWARMHOLLER_CONTACT_EMAIL``) and a descriptive ``User-Agent`` when a contact
address is available.

Crossref is metadata-only: it does not host PDFs.  A candidate's ``pdf_urls``
are populated only from Crossref ``link`` entries whose content-type is
``application/pdf`` and whose URL is a safe public HTTPS URL; otherwise
``pdf_urls`` is empty, ``pdf_url`` is None and ``is_open_access`` is False.
Treat a Crossref hit without a PDF link as a metadata pointer, not proof of an
open-access download.
"""

import html
import http.client
import json
import math
import os
import re
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode

from open_papers import _check_url, normalize as normalize_doi

CROSSREF_API = "https://api.crossref.org/works"
SOURCE = "crossref"
DEFAULT_LIMIT = 10
DEFAULT_TIMEOUT = 20.0
MAX_LIMIT = 100
MAX_TIMEOUT = 60.0
DEFAULT_PAGE = 1
MAX_PAGE = 1000
MAX_RESPONSE = 8 * 1024 * 1024
USER_AGENT = "swarmholler/1.0"
EMAIL = re.compile(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+")
_TAG = re.compile(r"<[^>]+>")
_DATE_FIELDS = ("issued", "published", "published-print", "published-online", "created")
_RETRACTED_BY = {"retraction", "withdrawal"}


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


def _timeout(timeout):
    try:
        value = float(timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError("timeout must be positive and at most 60 seconds") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise ValueError("timeout must be positive and at most 60 seconds")
    return value


def _limit(limit):
    message = f"limit must be between 1 and {MAX_LIMIT}"
    if isinstance(limit, bool):
        raise ValueError(message)
    try:
        value = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(message) from exc
    if isinstance(limit, float) and limit != value:
        raise ValueError(message)
    if not 1 <= value <= MAX_LIMIT:
        raise ValueError(message)
    return value


def _page(page):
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


def _request_json(url, timeout, contact=None, missing_ok=False):
    """Return decoded JSON, or None for a 404, with user-safe failures."""
    agent = USER_AGENT + (f" (mailto:{contact})" if contact else "")
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": agent,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            data = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        close = getattr(exc, "close", None)
        if close is not None:
            close()
        if code == 404 and missing_ok:
            return None
        if code == 429:
            raise OSError(
                "Crossref rate limit reached (HTTP 429). Try again later."
            ) from exc
        raise OSError(f"Crossref returned HTTP {code}") from exc
    except TimeoutError as exc:
        raise TimeoutError("Crossref request timed out") from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", "")
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            raise TimeoutError("Crossref request timed out") from exc
        raise OSError("Could not reach Crossref") from exc
    except http.client.HTTPException as exc:
        raise OSError("Could not reach Crossref") from exc
    except OSError as exc:
        raise OSError("Could not reach Crossref") from exc
    if status != 200:
        if status == 429:
            raise OSError("Crossref rate limit reached (HTTP 429). Try again later.")
        raise OSError(f"Crossref returned HTTP {status}")
    if len(data) > MAX_RESPONSE:
        raise ValueError("Crossref response was too large")
    try:
        return json.loads(data)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("Crossref returned invalid JSON") from exc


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


def _clean(value):
    """Strip JATS/HTML markup and collapse whitespace in a Crossref text field."""
    if not isinstance(value, str):
        return None
    value = html.unescape(value)
    value = _TAG.sub(" ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value or None


def _first_text(value):
    if isinstance(value, str):
        return _clean(value)
    if isinstance(value, list):
        for item in value:
            cleaned = _clean(item)
            if cleaned:
                return cleaned
    return None


def _text_list(value):
    if not isinstance(value, list):
        return []
    texts = []
    for item in value:
        cleaned = _clean(item)
        if cleaned and cleaned not in texts:
            texts.append(cleaned)
    return texts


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


def _doi(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return normalize_doi(value)
    except ValueError:
        return None


def _authors(authors):
    names = []
    if not isinstance(authors, list):
        return names
    for author in authors:
        if not isinstance(author, dict):
            continue
        given = _clean(author.get("given"))
        family = _clean(author.get("family"))
        name = " ".join(part for part in (given, family) if part)
        if not name:
            name = _clean(author.get("name"))
        if name:
            names.append(name)
    return names


def _date_parts(value):
    """Return [year, month?, day?] from a Crossref date object, or []."""
    if not isinstance(value, dict):
        return []
    blocks = value.get("date-parts")
    if not isinstance(blocks, list):
        return []
    for block in blocks:
        if not isinstance(block, list):
            continue
        parts = []
        for item in block[:3]:
            if isinstance(item, bool):
                break
            if isinstance(item, int):
                parts.append(item)
            elif isinstance(item, str) and item.strip().isdigit():
                parts.append(int(item.strip()))
            else:
                break
        if parts and 1 <= parts[0] <= 9999:
            return parts
    return []


def _publication(work):
    """Return (year, 'YYYY[-MM[-DD]]') from the first usable Crossref date."""
    for field in _DATE_FIELDS:
        parts = _date_parts(work.get(field))
        if not parts:
            continue
        year = parts[0]
        month = parts[1] if len(parts) > 1 and 1 <= parts[1] <= 12 else None
        day = (
            parts[2]
            if len(parts) > 2 and month is not None and 1 <= parts[2] <= 31
            else None
        )
        date = f"{year:04d}"
        if month is not None:
            date += f"-{month:02d}"
            if day is not None:
                date += f"-{day:02d}"
        return year, date
    return None, None


def _venue(work):
    return _first_text(work.get("container-title")) or _first_text(
        work.get("short-container-title")
    )


def _pdf_urls(work):
    """Return safe HTTPS PDF links from Crossref ``link`` entries only.

    Only entries whose content-type is application/pdf qualify; Crossref link
    URLs for text mining, XML, landing pages, subscriptions and unsafe hosts
    are ignored.
    """
    urls = []
    links = work.get("link")
    if not isinstance(links, list):
        return urls
    for link in links:
        if not isinstance(link, dict):
            continue
        content_type = link.get("content-type")
        if not isinstance(content_type, str):
            continue
        if content_type.split(";", 1)[0].strip().lower() != "application/pdf":
            continue
        url = _safe_https(link.get("URL"))
        if url and url not in urls:
            urls.append(url)
    return urls


def _license_urls(work):
    urls = []
    licenses = work.get("license")
    if not isinstance(licenses, list):
        return urls
    for entry in licenses:
        if not isinstance(entry, dict):
            continue
        url = _safe_https(entry.get("URL"))
        if url and url not in urls:
            urls.append(url)
    return urls


def _is_retracted(work):
    if work.get("is-retracted") is True or work.get("is_retracted") is True:
        return True
    updated_by = work.get("updated-by")
    if isinstance(updated_by, list):
        for update in updated_by:
            if not isinstance(update, dict):
                continue
            if str(update.get("type", "")).strip().lower() in _RETRACTED_BY:
                return True
    return False


def candidate(work, fallback_doi=None):
    """Normalize one Crossref work dict into a candidate dict, or return None.

    The candidate shares the core keys used by ``paper_search.candidate`` so
    callers can treat both sources alike.  ``fallback_doi`` lets a DOI lookup
    keep the requested DOI when the returned record omits it.  Works without a
    usable DOI are skipped (None), because ``source_id`` is ``crossref:<DOI>``.
    """
    if not isinstance(work, dict):
        return None
    doi = _doi(work.get("DOI"))
    if doi is None and fallback_doi is not None:
        doi = _doi(fallback_doi)
    if doi is None:
        return None
    pdf_urls = _pdf_urls(work)
    year, publication_date = _publication(work)
    title = _first_text(work.get("title")) or _first_text(work.get("short-title")) or ""
    abstract = _clean(work.get("abstract"))
    if abstract and len(abstract) > 2000:
        abstract = abstract[:2000].rstrip()
    cited = _int(work.get("is-referenced-by-count"))
    landing = "https://doi.org/" + quote(doi, safe="/")
    return {
        "title": title,
        "author": "; ".join(_authors(work.get("author"))),
        "year": year,
        "doi": doi,
        "is_open_access": bool(pdf_urls),
        "pdf_url": pdf_urls[0] if pdf_urls else None,
        "pdf_urls": pdf_urls,
        "url": landing,
        "landing_url": landing,
        "source_id": SOURCE + ":" + doi,
        "source": SOURCE,
        "venue": _venue(work),
        "type": _clean(work.get("type")),
        "publication_date": publication_date,
        "cited_by_count": max(0, cited) if cited is not None else 0,
        "open_access_status": None,
        "is_retracted": _is_retracted(work),
        "has_fulltext": bool(pdf_urls),
        "relevance_score": _float(work.get("score")),
        # Extra Crossref metadata for ranking/display; callers may ignore it.
        "publisher": _clean(work.get("publisher")),
        "volume": _clean(work.get("volume")),
        "issue": _clean(work.get("issue")),
        "pages": _clean(work.get("page")),
        "issn": _text_list(work.get("ISSN")),
        "subjects": _text_list(work.get("subject")),
        "license_urls": _license_urls(work),
        "abstract": abstract,
    }


def lookup(doi, timeout=DEFAULT_TIMEOUT, mailto=None):
    """Look up one Crossref work by DOI. Returns a candidate dict or None.

    A missing DOI (HTTP 404) returns None.  Raises ValueError for an invalid
    DOI, timeout, or malformed response, TimeoutError on timeouts, and
    user-safe OSError for other network/HTTP failures.
    """
    doi = normalize_doi(doi)
    timeout = _timeout(timeout)
    contact = _contact(mailto)
    params = {}
    if contact:
        params["mailto"] = contact
    url = CROSSREF_API + "/" + quote(doi, safe="")
    if params:
        url += "?" + urlencode(params)
    data = _request_json(url, timeout, contact=contact, missing_ok=True)
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("Crossref returned an unexpected response")
    message = data.get("message")
    if not isinstance(message, dict):
        raise ValueError("Crossref returned an unexpected response")
    return candidate(message, fallback_doi=doi)


def search(
    query="",
    title="",
    author="",
    limit=DEFAULT_LIMIT,
    timeout=DEFAULT_TIMEOUT,
    mailto=None,
    page=DEFAULT_PAGE,
):
    """Search Crossref works and return normalized candidates.

    ``query`` is free text; ``title`` and ``author`` add Crossref's
    ``query.title`` / ``query.author`` fields.  ``page`` is 1-based and is
    translated to Crossref's ``offset = (page - 1) * limit`` (``rows=limit``).
    Validation and text encoding mirror ``paper_search.search``; an empty
    search returns [] without a network request, and a 404 returns [].
    """
    query, title, author = _fields(query, title, author)
    limit = _limit(limit)
    page = _page(page)
    timeout = _timeout(timeout)
    contact = _contact(mailto)
    if not (query or title or author):
        return []
    params = {
        "rows": str(limit),
        "offset": str((page - 1) * limit),
    }
    if query:
        params["query"] = query
    if title:
        params["query.title"] = title
    if author:
        params["query.author"] = author
    if contact:
        params["mailto"] = contact
    url = CROSSREF_API + "?" + urlencode(params)
    data = _request_json(url, timeout, contact=contact, missing_ok=True)
    if data is None:
        return []
    if not isinstance(data, dict):
        raise ValueError("Crossref returned an unexpected response")
    message = data.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("items"), list):
        raise ValueError("Crossref returned an unexpected response")
    results = []
    for work in message["items"]:
        normalized = candidate(work)
        if normalized is not None:
            results.append(normalized)
    return results
