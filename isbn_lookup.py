"""Open Library ISBN metadata lookup (metadata only; never a download selector).

``lookup_isbn`` resolves a checksum-valid ISBN-10/ISBN-13 to bibliographic
metadata through the public, keyless Open Library API. The result is for
display and discovery only: it contains no file hash, torrent, download URL or
other download selector, and must never be used to choose or authorise a
download. Downloads must come from indexed, verified local catalog records.

Only public HTTPS Open Library endpoints are contacted. The path is built from
the URL-encoded canonical ISBN-13. Responses are bounded in size and the whole
lookup (including best-effort author-name enrichment) shares one timeout
budget. A missing ISBN (HTTP 404 or an empty record) returns ``None``.
Failures raise user-safe ``OSError``, ``TimeoutError`` or ``ValueError``
messages without credentials or raw URLs.
"""

import http.client
import json
import math
import re
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlsplit

from identifiers import isbn_forms

SOURCE = "openlibrary"
OPEN_LIBRARY = "https://openlibrary.org"
ISBN_URL = OPEN_LIBRARY + "/isbn/{isbn}.json"
DEFAULT_TIMEOUT = 15
MAX_TIMEOUT = 60.0
MAX_RESPONSE = 1024 * 1024
MAX_AUTHORS = 3
USER_AGENT = "swarmholler/0.2 (ISBN metadata lookup)"
BOOK_KEY = re.compile(r"/books/[A-Za-z0-9_]+")
AUTHOR_KEY = re.compile(r"/authors/[A-Za-z0-9_]+")
YEAR = re.compile(r"(?<![0-9])(1[0-9]{3}|20[0-9]{2})(?![0-9])")


def _timeout(timeout):
    try:
        value = float(timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError("timeout must be positive and at most 60 seconds") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise ValueError("timeout must be positive and at most 60 seconds")
    return value


def _text(value):
    if isinstance(value, str):
        value = value.strip()
        return value or None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _request_json(url, timeout):
    """Fetch one Open Library JSON document; return None on HTTP 404."""
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            try:
                data = response.read(MAX_RESPONSE + 1)
            except TypeError:
                data = response.read()
            final_url = (
                response.geturl() if hasattr(response, "geturl") else None
            )
    except urllib.error.HTTPError as exc:
        code = exc.code
        close = getattr(exc, "close", None)
        if close is not None:
            close()
        if code == 404:
            return None
        if code == 429:
            raise OSError(
                "Open Library rate limit reached (HTTP 429). Try again later."
            ) from exc
        raise OSError(f"Open Library returned HTTP {code}") from exc
    except TimeoutError as exc:
        raise TimeoutError("Open Library request timed out") from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", "")
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            raise TimeoutError("Open Library request timed out") from exc
        raise OSError("Could not reach Open Library") from exc
    except http.client.HTTPException as exc:
        raise OSError("Could not reach Open Library") from exc
    except OSError as exc:
        raise OSError("Could not reach Open Library") from exc
    if status != 200:
        raise OSError(f"Open Library returned HTTP {status}")
    if isinstance(final_url, str) and final_url:
        parts = urlsplit(final_url)
        host = parts.hostname or ""
        if parts.scheme != "https" or not (
            host == "openlibrary.org" or host.endswith(".openlibrary.org")
        ):
            raise OSError("Open Library returned an unsafe redirect")
    try:
        too_large = len(data) > MAX_RESPONSE
    except TypeError as exc:
        raise ValueError("Open Library returned an unexpected response") from exc
    if too_large:
        raise ValueError("Open Library response was too large")
    try:
        return json.loads(data)
    except (UnicodeDecodeError, TypeError, ValueError) as exc:
        raise ValueError("Open Library returned invalid JSON") from exc


def _author_name(key, deadline):
    """Best-effort author name lookup; failures never fail the ISBN lookup."""
    if not isinstance(key, str) or not AUTHOR_KEY.fullmatch(key):
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0.05:
        return None
    try:
        author = _request_json(OPEN_LIBRARY + key + ".json", remaining)
    except Exception:  # noqa: BLE001 - author enrichment is best effort
        return None
    if not isinstance(author, dict):
        return None
    return _text(author.get("name")) or _text(author.get("personal_name"))


def _authors(data, deadline):
    """Join up to a few author names, falling back to the by-statement."""
    names = []
    attempts = 0
    authors = data.get("authors")
    if isinstance(authors, (list, tuple)):
        for entry in authors:
            if len(names) >= MAX_AUTHORS or attempts >= MAX_AUTHORS:
                break
            name = None
            if isinstance(entry, str):
                name = _text(entry)
            elif isinstance(entry, dict):
                name = _text(entry.get("name"))
                if not name and entry.get("key"):
                    attempts += 1
                    name = _author_name(entry["key"], deadline)
            if name and name not in names:
                names.append(name)
    if not names:
        for key in ("by_statement", "author"):
            name = _text(data.get(key))
            if name:
                names.append(name)
                break
    if not names:
        contributions = data.get("contributions") or data.get("contributors")
        if isinstance(contributions, (list, tuple)):
            names = [
                name
                for name in (_text(entry) for entry in contributions)
                if name
            ][:MAX_AUTHORS]
        else:
            name = _text(contributions)
            if name:
                names = [name]
    return ", ".join(names)


def _year(data):
    for key in ("publish_year", "year"):
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            if 1000 <= value <= 2999:
                return str(value)
        else:
            text = _text(value)
            if text:
                match = YEAR.search(text)
                if match:
                    return match.group(1)
    date = _text(data.get("publish_date"))
    if date:
        match = YEAR.search(date)
        if match:
            return match.group(1)
    return None


def _record_url(data, isbn13):
    key = _text(data.get("key"))
    if key and BOOK_KEY.fullmatch(key):
        return OPEN_LIBRARY + key
    return ISBN_URL.format(isbn=quote(isbn13, safe=""))


def lookup_isbn(value, timeout=DEFAULT_TIMEOUT):
    """Look up one ISBN on Open Library and return metadata or ``None``.

    Accepts an ISBN-10 or ISBN-13 (hyphens/spaces and ``isbn:``, ``isbn-10:``
    or ``isbn-13:`` prefixes allowed). Returns a dict with ``title``,
    ``author``, ``year``, ``publish_date``, ``isbn`` (canonical ISBN-13),
    ``isbn10``, ``isbns``, ``url``, ``source`` (``"openlibrary"``),
    ``source_id`` and ``metadata_only`` (``True``), or ``None`` when Open
    Library has no record for the ISBN. Metadata only: the result never
    identifies a downloadable file and must not be used as a download
    selector.

    Raises ``ValueError`` for an invalid ISBN or malformed response,
    ``TimeoutError`` when the shared timeout budget expires, and ``OSError``
    for other HTTP/network failures. Messages are safe to show to the user.
    """
    forms = isbn_forms(value)
    if not forms:
        raise ValueError("Expected a valid ISBN-10 or ISBN-13")
    timeout = _timeout(timeout)
    deadline = time.monotonic() + timeout
    isbn13 = forms[0]
    isbn10 = forms[1] if len(forms) > 1 else None
    url = ISBN_URL.format(isbn=quote(isbn13, safe=""))
    data = _request_json(url, timeout)
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("Open Library returned an unexpected response")
    if not data:
        return None
    title = _text(data.get("title"))
    if not title:
        return None
    author = _authors(data, deadline)
    year = _year(data)
    publish_date = _text(data.get("publish_date"))
    key = _text(data.get("key"))
    source_id = "openlibrary:" + isbn13
    if key and BOOK_KEY.fullmatch(key):
        source_id = "openlibrary:" + key.rsplit("/", 1)[-1]
    return {
        "title": title,
        "author": author,
        "year": year,
        "publish_date": publish_date,
        "isbn": isbn13,
        "isbn10": isbn10,
        "isbns": list(forms),
        "url": _record_url(data, isbn13),
        "source": SOURCE,
        "source_id": source_id,
        "metadata_only": True,
    }
