"""Agent-facing operations shared by the MCP server and its tests.

The CLI and browser UI already expose individual commands.  This module adds
the missing decision layer: turn a natural request (a title, ISBN, DOI or
paper title) into a concrete, verified download plan, start it without
blocking an MCP tool call, and report progress later.

Safety rules enforced here:

* Catalog metadata never becomes a download selector unless an exact MD5
  mapping exists in local data.
* User input never becomes a filesystem path for reading or writing.
* A request with several genuinely different works asks for a selection
  instead of guessing.
* Online lookup is opt-in for books and uses only the existing Scry/OpenAlex
  clients.  Download URLs are not accepted from the model.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import quote

import arxiv_index
import book_search
import crossref
from discovery_cache import DiscoveryCache
import download_jobs
import federation
import inventory
import job_control
import open_papers
import paper_search
import papers
import retrieval
import scimag
import scry_lookup
import scimag_fetch
import zlib3
from identifiers import isbn_forms
from releases import cached_manifest

ROOT = Path(__file__).resolve().parent
MAX_RESULTS = 10
BOOK_FORMATS = (
    "epub",
    "pdf",
    "azw3",
    "mobi",
    "azw",
    "fb2",
    "djvu",
    "djv",
    "txt",
    "rtf",
    "docx",
    "doc",
    "odt",
    "lit",
    "zip",
    "cbz",
    "cbr",
    "chm",
)
FORMAT_RANK = {name: rank for rank, name in enumerate(BOOK_FORMATS)}
DEFAULT_TIMEOUT = 600
OPEN_ACCESS_TIMEOUT = 60

# arXiv IDs as accepted by arxiv_index.search, plus arXiv URLs.
_ARXIV = re.compile(
    r"(?:arxiv:\s*|https?://arxiv\.org/(?:abs|pdf)/)?"
    r"([0-9]{4}\.[0-9]{4,5}|[a-z.-]+/[0-9]{7})(?:v[0-9]+)?(?:\.pdf)?",
    re.IGNORECASE,
)
_IACR = re.compile(
    r"(?:iacr:\s*|https?://eprint\.iacr\.org/)?([0-9]{4})/([0-9]{1,4})(?:\.pdf)?",
    re.IGNORECASE,
)


class ServiceError(ValueError):
    """A request problem that should be shown to the agent as plain text."""


def _now():
    return download_jobs._now()


def _clean(value: Any, limit: int = 500) -> str:
    return " ".join(str(value or "").replace("\x1b", "").split())[:limit]


def _normal_text(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join(re.findall(r"[a-z0-9]+", text))


def _first_author(value: Any) -> str:
    text = str(value or "")
    return re.split(r"[;,&]|\band\b", text, maxsplit=1, flags=re.IGNORECASE)[0].strip()


def _author_key(value: Any) -> str:
    return _normal_text(_first_author(value))


def _format(value: Any) -> str:
    return str(value or "").strip().lower().lstrip(".")


def _int_in_range(value: Any, low: int, high: int, name: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ServiceError(f"{name} must be an integer") from exc
    if not low <= number <= high:
        raise ServiceError(f"{name} must be between {low} and {high}")
    return number


def _source_label(source_id: Any) -> str:
    sid = str(source_id or "")
    prefixes = (
        ("zlib3:", "Z-Library 3"),
        ("libgenrs:", "LibGen"),
        ("native:", "Anna's Archive"),
        ("file:", "Anna's Archive manifest"),
        ("scimag:", "SciMag"),
        ("scihub:", "Sci-Hub DOI index"),
        ("arxiv:", "arXiv"),
        ("iacr:", "IACR ePrint"),
        ("openalex:", "OpenAlex"),
    )
    for prefix, label in prefixes:
        if sid.startswith(prefix):
            return label
    if sid.startswith("md5:") or sid == "Scry":
        return "Anna's Archive" if sid.startswith("md5:") else "Scry"
    if re.fullmatch(r"-\d+", sid):
        return "Project Gutenberg"
    if re.fullmatch(r"\d+", sid):
        return "Z-Library"
    return "local catalog"


def _download_mapping(row: dict[str, Any]) -> tuple[str, str] | None:
    """Return (md5, download_id) only for a verified-looking local mapping.

    A reported hash alone is never enough.  Either enrichment found an exact
    source mapping, or a catalog search attached a release infohash.
    """
    md5 = str(row.get("md5") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        return None
    download_id = row.get("download_id")
    if download_id is None and row.get("btih"):
        download_id = row.get("source_id")
    if download_id is None or str(download_id) == "":
        return None
    return md5, str(download_id)


def _book_candidate(row: dict[str, Any], *, match: str, isbn: str | None = None) -> dict[str, Any]:
    mapping = _download_mapping(row)
    md5 = str(row.get("md5") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        md5 = ""
    sid = row.get("source_id")
    isbns = row.get("isbns") or []
    if not isinstance(isbns, list):
        isbns = []
    note = None
    if not mapping:
        if not md5:
            note = "No file hash is stored in this catalog record."
        else:
            note = "A file hash is known, but no verified local release mapping was found."
    candidate = {
        "title": _clean(row.get("title")),
        "author": _clean(row.get("author")),
        "year": row.get("year") if row.get("year") not in ("", None) else None,
        "format": _format(row.get("format") or row.get("extension")) or None,
        "lang": _clean(row.get("lang")),
        "md5": md5 or None,
        "isbn": isbn,
        "isbns": isbns,
        "source": _source_label(sid),
        "source_id": str(sid) if sid is not None else None,
        "download_id": mapping[1] if mapping else None,
        "can_fetch": bool(mapping),
        "match": match,
        "note": note,
    }
    if isbn and isbn not in candidate["isbns"]:
        candidate["isbns"] = [*candidate["isbns"], isbn]
    return candidate


def _add_note(notes: list[str], text: str) -> None:
    text = _clean(text)
    if text and text not in notes:
        notes.append(text)


def _isbn_query(value: str) -> tuple[tuple[str, ...], str | None]:
    """Return canonical ISBN forms (empty if not one) and an error if malformed."""
    forms = isbn_forms(value)
    if forms:
        return forms, None
    compact = re.sub(
        r"^isbn(?:[-\s]?(?:10|13))?\s*:?\s*", "", value.strip(), flags=re.IGNORECASE
    )
    compact = re.sub(r"[-\u2010-\u2015\s]+", "", compact).upper()
    if re.fullmatch(r"[0-9]{9}[0-9X]|97[89][0-9]{10}", compact):
        return (), "That looks like an ISBN, but its check digit is not valid."
    return (), None


class AgentService:
    """Implement the MCP tools without depending on the MCP protocol layer."""

    def __init__(self, store: download_jobs.JobStore) -> None:
        self.store = store
        self.downloads = Path(store.download_dir)
        self._local_override: set[str] | None = None
        self._kindle_lock = threading.RLock()
        cache_override = os.environ.get("SWARMHOLLER_DISCOVERY_CACHE_DIR", "").strip()
        cache_dir = (
            Path(cache_override).expanduser()
            if cache_override
            else self.store.state_dir / "discovery-cache"
        )
        self._cache = DiscoveryCache.from_env(cache_dir)

    # -- small discovery cache wrappers ---------------------------------
    def _cache_get(self, namespace: str, *parts: Any, **params: Any) -> Any:
        if not self._cache.enabled:
            return None
        try:
            key = self._cache.make_key(namespace, *parts, **params)
            return self._cache.get(key)
        except (OSError, TypeError, ValueError):
            return None

    def _cache_set(self, namespace: str, value: Any, *parts: Any, **params: Any) -> None:
        if not self._cache.enabled:
            return
        try:
            key = self._cache.make_key(namespace, *parts, **params)
            self._cache.set(key, value)
        except (OSError, TypeError, ValueError):
            pass

    def _openalex_lookup(self, doi: str) -> dict[str, Any] | None:
        key = {"doi": doi}
        cached = self._cache_get("openalex.lookup", **key)
        if cached is not None:
            return cached
        result = paper_search.lookup(doi)
        if result is not None:
            self._cache_set("openalex.lookup", result, **key)
        return result

    @staticmethod
    def _crossref_enabled() -> bool:
        value = os.environ.get("SWARMHOLLER_CROSSREF", "1").strip().lower()
        return value not in {"0", "false", "off", "no"}

    def _crossref_lookup(self, doi: str) -> dict[str, Any] | None:
        key = {"doi": doi}
        cached = self._cache_get("crossref.lookup", **key)
        if cached is not None:
            return cached
        result = crossref.lookup(doi)
        if result is not None:
            self._cache_set("crossref.lookup", result, **key)
        return result

    def _crossref_search(self, **params: Any) -> list[dict[str, Any]]:
        cached = self._cache_get("crossref.search", **params)
        if cached is not None:
            return cached
        rows = crossref.search(**params)
        self._cache_set("crossref.search", rows, **params)
        return rows

    @property
    def _local_available(self) -> set[str]:
        # Read the database files on each lookup so an index built while the
        # server is running is picked up. Tests may set an explicit override.
        if self._local_override is not None:
            return set(self._local_override)
        return set(federation.installed())

    @_local_available.setter
    def _local_available(self, value: set[str] | None) -> None:
        self._local_override = set(value) if value is not None else None

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------
    def library_status(self) -> dict[str, Any]:
        notes: list[str] = []
        try:
            coverage = inventory.report()
        except Exception as exc:  # Status must still be useful if one catalog is broken.
            coverage = {}
            notes.append(f"Could not read the local catalog summary: {_clean(exc)}")
        try:
            from kindle_convert import find_ebook_converter

            converter_available = bool(find_ebook_converter())
        except Exception:
            converter_available = False
        scry_key = bool(
            os.environ.get("SCRY_API_KEY", "").strip()
            or (Path.home() / ".scry-key").is_file()
        )
        readiness = {
            "aria2c": bool(shutil.which("aria2c")),
            "curl": bool(shutil.which("curl")),
            "pdfinfo": bool(shutil.which("pdfinfo")),
            "ebook_convert": converter_available,
            "manifest_inventory": (ROOT / "aa-index/torrents.json").is_file(),
            "release_mapping": (ROOT / "releases.db").is_file(),
        }
        result: dict[str, Any] = {
            "status": "ok",
            "catalogs": coverage.get("catalogs", {}),
            "coverage": coverage,
            "readiness": readiness,
            "online": {
                "scry_configured": scry_key,
                "openalex_available": True,
                "openalex_key_configured": bool(
                    os.environ.get("OPENALEX_API_KEY", "").strip()
                ),
                "crossref_enabled": self._crossref_enabled(),
                "discovery_cache_enabled": self._cache.enabled,
            },
            "downloads": {
                "directory": str(self.downloads),
                "state_directory": str(self.store.state_dir),
                "active_jobs": sum(
                    1
                    for job in self.store.list(100)
                    if job["state"] in download_jobs.ACTIVE_STATES
                ),
            },
            "notes": notes + self._readiness_notes(readiness),
        }
        try:
            import kindle

            result["kindle"] = kindle.kindle_status()
        except Exception as exc:  # Optional delivery must never break status.
            result["kindle"] = {"configured": False, "error": _clean(exc)}
        return result

    @staticmethod
    def _readiness_notes(readiness: dict[str, bool]) -> list[str]:
        notes = []
        if not readiness["curl"]:
            notes.append(
                "curl is required for PDF downloads; Scry and OpenAlex metadata lookups use Python's HTTP client."
            )
        if not readiness["aria2c"]:
            notes.append(
                "aria2c is not installed; torrent-based book and SciMag downloads cannot run."
            )
        if not readiness["manifest_inventory"]:
            notes.append(
                "aa-index/torrents.json is missing; build the inventory (aa_sync.py bootstrap) before downloading books."
            )
        if not readiness["release_mapping"]:
            notes.append(
                "releases.db is missing; book-to-release links may be unavailable."
            )
        if not readiness["ebook_convert"]:
            notes.append(
                "ebook-convert (Calibre) is not installed; Kindle email can send supported formats, but other formats cannot be auto-converted."
            )
        return notes

    # ------------------------------------------------------------------
    # Downloads
    # ------------------------------------------------------------------
    def get_download(self, job_id: str, wait_seconds: int = 0) -> dict[str, Any]:
        wait_seconds = _int_in_range(wait_seconds, 0, 30, "wait_seconds")
        job = self.store.get(job_id)
        if not job:
            return {
                "status": "not_found",
                "message": "No download with that job_id. Use list_downloads to see recent jobs.",
            }
        if wait_seconds and job["state"] in download_jobs.ACTIVE_STATES:
            self.store.wait(job_id, wait_seconds)
            job = self.store.get(job_id) or job
        if job.get("path"):
            job["file_exists"] = Path(job["path"]).is_file()
        status = job["state"]
        if status == "running" and job.get("cancel_requested"):
            status = "cancelling"
        result: dict[str, Any] = {"status": status, "job": job}
        if job.get("progress_message"):
            result["progress"] = {
                "message": job["progress_message"],
                "percent": job.get("progress_percent"),
            }
        if job["state"] in download_jobs.ACTIVE_STATES:
            if job.get("cancel_requested"):
                result["message"] = (
                    "Cancellation requested. The transfer stops at the next safe checkpoint."
                )
            else:
                progress = (
                    f" Progress: {job['progress_message']}."
                    if job.get("progress_message")
                    else ""
                )
                result["message"] = (
                    "The download is still in progress. Call get_download again in a few seconds."
                    + progress
                )
        elif job["state"] == "done":
            if job["file_exists"]:
                result["message"] = (
                    "The verified file is ready. Use its job_id with send_to_kindle if delivery was requested."
                )
            else:
                result["message"] = (
                    "The job is marked done, but its file is no longer on disk. Request the item again."
                )
        elif job["state"] == "cancelled":
            result["message"] = "The download was cancelled."
        elif job.get("error"):
            result["message"] = job["error"]
        return result

    def cancel_download(self, job_id: str) -> dict[str, Any]:
        """Cancel a queued job or ask a running job to stop cooperatively."""
        job = self.store.get(job_id)
        if not job:
            return {
                "status": "not_found",
                "message": "No download with that job_id. Use list_downloads to see recent jobs.",
            }
        updated = self.store.cancel(job_id)
        if not updated:
            return {
                "status": "not_found",
                "message": "No download with that job_id. Use list_downloads to see recent jobs.",
            }
        if updated["state"] == "cancelled":
            return {
                "status": "cancelled",
                "job": updated,
                "message": "The download is cancelled.",
            }
        if updated["state"] in download_jobs.ACTIVE_STATES and updated.get(
            "cancel_requested"
        ):
            return {
                "status": "cancelling",
                "job": updated,
                "message": "Cancellation requested. The transfer stops at the next safe checkpoint; poll get_download.",
            }
        return {
            "status": updated["state"],
            "job": updated,
            "message": f"The job is already {updated['state']}; it cannot be cancelled now.",
        }

    def list_downloads(self, limit: int = 20) -> dict[str, Any]:
        limit = _int_in_range(limit, 1, 100, "limit")
        jobs = self.store.list(limit)
        for job in jobs:
            if job.get("path"):
                job["file_exists"] = Path(job["path"]).is_file()
        return {"status": "ok", "count": len(jobs), "jobs": jobs}

    # ------------------------------------------------------------------
    # Book search and retrieval
    # ------------------------------------------------------------------
    def _remote_books(self, query: str, title: str, author: str, limit: int, notes: list[str]):
        try:
            rows = federation.remote(query, title, author, limit)
            return rows
        except (scry_lookup.ScryNotConfigured, SystemExit):
            _add_note(
                notes,
                "Online search is not configured. Set SCRY_API_KEY or create ~/.scry-key, or use online=false.",
            )
        except (OSError, ValueError, sqlite3.Error, TimeoutError) as exc:
            _add_note(notes, f"Online search failed: {_clean(exc)}")
        except Exception as exc:  # A malformed Scry response must not break the tool.
            _add_note(notes, f"Online search failed: {_clean(exc) or type(exc).__name__}")
        return []

    def _local_book_rows(
        self,
        query: str,
        title: str,
        author: str,
        limit: int,
        notes: list[str],
    ) -> list[dict[str, Any]]:
        book_catalogs = [
            key
            for key in ("native", "books", "libgen", "zlib3")
            if key in self._local_available
        ]
        if not book_catalogs:
            _add_note(notes, "No local book catalogs are installed.")
            return []
        groups: list[list[dict[str, Any]]] = []
        for key in book_catalogs:
            try:
                groups.append(
                    federation.local(
                        book_search.search,
                        key,
                        query,
                        title,
                        author,
                        0,
                        limit,
                    )
                )
            except (OSError, ValueError, sqlite3.Error) as exc:
                _add_note(notes, f"Local {key} search failed: {_clean(exc)}")
        return list(federation.merge(groups))[:limit]

    def _search_books_internal(
        self,
        *,
        query: str = "",
        isbn: str = "",
        title: str = "",
        author: str = "",
        limit: int = 5,
        offset: int = 0,
        online: bool = False,
        format: str = "",
    ) -> tuple[list[dict[str, Any]], list[str], str | None]:
        """Return (candidates, notes, isbn_canonical)."""
        query = str(query or "").strip()
        isbn = str(isbn or "").strip()
        title = str(title or "").strip()
        author = str(author or "").strip()
        wanted_format = _format(format)
        notes: list[str] = []
        if not (query or isbn or title or author):
            raise ServiceError("Provide a query, isbn, title or author.")
        if isbn and (query or title or author):
            raise ServiceError("Use either isbn or query/title/author, not both.")
        if not isbn and not title and not author:
            forms, problem = _isbn_query(query)
            if problem:
                raise ServiceError(problem)
            if forms:
                isbn = query
                query = ""
        canonical_isbn: str | None = None
        if isbn:
            forms, problem = _isbn_query(isbn)
            if problem:
                raise ServiceError(problem)
            if not forms:
                raise ServiceError("Expected a valid ISBN-10 or ISBN-13.")
            canonical_isbn = forms[0]

        # Format is a post-filter across catalogs, so over-fetch when it is
        # requested; otherwise a valid EPUB could sit just past a page of PDFs.
        fetch_limit = max(limit * 5, 100) if wanted_format else limit
        total_limit = offset + fetch_limit

        rows: list[dict[str, Any]] = []
        local_isbn_ids: set[int] = set()
        if canonical_isbn:
            # Avoid sending an ISBN through unrelated full-text FTS catalogs.
            if "zlib3" in self._local_available:
                try:
                    rows = zlib3.search(isbn, limit=total_limit)
                except sqlite3.Error as exc:
                    _add_note(notes, f"Z-Library 3 lookup failed: {_clean(exc)}")
            if "native" in self._local_available:
                try:
                    native_rows = federation.local(
                        book_search.search, "native", isbn, "", "", 0, total_limit
                    )
                    rows = self._merge_rows(rows, native_rows)
                except (OSError, ValueError, sqlite3.Error) as exc:
                    _add_note(notes, f"Native ISBN lookup failed: {_clean(exc)}")
            local_isbn_ids = {id(row) for row in rows}
            if not rows and not online:
                _add_note(
                    notes,
                    "No local ISBN index matched. Build zlib3.db (or rebuild native shards), or use online=true.",
                )
            if online:
                remote_rows = self._remote_books(
                    canonical_isbn, "", "", total_limit, notes
                )
                if not remote_rows and len(forms) > 1:
                    remote_rows = self._remote_books(
                        forms[1], "", "", total_limit, notes
                    )
                rows = self._merge_rows(rows, remote_rows)
            match = "isbn"
            if not rows and online:
                # Open Library is metadata only: use it to search local
                # title/author records, never as an ISBN-to-download proof.
                try:
                    from isbn_lookup import lookup_isbn

                    meta = lookup_isbn(canonical_isbn)
                except (OSError, ValueError, TimeoutError) as exc:
                    meta = None
                    _add_note(notes, f"Open Library ISBN lookup failed: {_clean(exc)}")
                except Exception as exc:
                    meta = None
                    _add_note(
                        notes,
                        "Open Library ISBN lookup failed: "
                        + (_clean(exc) or type(exc).__name__),
                    )
                if meta and meta.get("title"):
                    fallback_rows = self._local_book_rows(
                        "",
                        str(meta["title"]),
                        str(meta.get("author") or ""),
                        total_limit,
                        notes,
                    )
                    if fallback_rows:
                        rows = fallback_rows
                        match = "isbn_metadata"
                        _add_note(
                            notes,
                            "No exact ISBN record matched; these are title/author matches from Open Library metadata. Confirm the edition before downloading.",
                        )
            if rows:
                try:
                    federation.enrich(rows, book_search.search)
                except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    _add_note(notes, f"Local release enrichment failed: {_clean(exc)}")
        else:
            rows = self._local_book_rows(
                query, title, author, total_limit, notes
            )
            if online:
                remote_rows = self._remote_books(
                    query, title, author, total_limit, notes
                )
                rows = self._merge_rows(rows, remote_rows)
                rows = rows[:total_limit]
            if rows:
                try:
                    federation.enrich(rows, book_search.search)
                except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    _add_note(notes, f"Local release enrichment failed: {_clean(exc)}")
            match = "title_author"

        candidates: list[dict[str, Any]] = []
        for row in rows:
            if canonical_isbn and match == "isbn":
                exact = id(row) in local_isbn_ids
                candidate = _book_candidate(
                    row,
                    match="isbn" if exact else "isbn_scry",
                    isbn=canonical_isbn if exact else None,
                )
            else:
                candidate = _book_candidate(row, match=match, isbn=None)
            if canonical_isbn and candidate["match"] != "isbn":
                candidate["requested_isbn"] = canonical_isbn
            candidates.append(candidate)
        if match == "isbn_metadata":
            for candidate in candidates:
                suffix = "Matched via Open Library ISBN metadata; not an exact ISBN index match."
                candidate["note"] = (
                    f"{candidate['note']} {suffix}" if candidate["note"] else suffix
                )
        return candidates, notes, canonical_isbn

    @staticmethod
    def _merge_rows(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        merged: list[dict[str, Any]] = []
        for group in groups:
            for row in group:
                key = str(row.get("md5") or row.get("record_id") or row.get("source_id"))
                if key in seen:
                    continue
                seen.add(key)
                merged.append(row)
        return merged

    def search_books(
        self,
        query: str = "",
        isbn: str = "",
        title: str = "",
        author: str = "",
        format: str = "",
        limit: int = 5,
        offset: int = 0,
        online: bool = False,
    ) -> dict[str, Any]:
        wanted_format = _format(format)
        limit = _int_in_range(limit, 1, MAX_RESULTS, "limit")
        offset = _int_in_range(offset, 0, 10000, "offset")
        try:
            candidates, notes, _ = self._search_books_internal(
                query=query,
                isbn=isbn,
                title=title,
                author=author,
                format=format,
                limit=limit,
                offset=offset,
                online=bool(online),
            )
        except ServiceError as exc:
            return {"status": "error", "message": str(exc)}
        unfiltered = candidates
        matched_before_offset = False
        if wanted_format:
            candidates = [c for c in candidates if c["format"] == wanted_format]
            if not candidates and unfiltered:
                available = sorted({c["format"] for c in unfiltered if c["format"]})
                _add_note(notes, f"No result in format {wanted_format!r}.")
                return {
                    "status": "format_unavailable",
                    "candidates": [],
                    "available_formats": available,
                    "notes": notes,
                    "message": "No book matched in format "
                    + wanted_format
                    + "; available formats: "
                    + (", ".join(available) or "unknown"),
                }
            matched_before_offset = bool(candidates)
        candidates = candidates[offset : offset + limit]
        if not candidates:
            message = "No matching book records found."
            if wanted_format:
                if matched_before_offset:
                    message = (
                        f"No more results in format {wanted_format!r} at offset {offset}."
                    )
                else:
                    message = f"No matching book records found in format {wanted_format!r}."
            if not online:
                message += " Retry with online=true to search Scry if you have a key."
            return {
                "status": "no_results",
                "candidates": [],
                "notes": notes,
                "message": message,
            }
        return {
            "status": "ok",
            "candidates": candidates,
            "notes": notes,
            "offset": offset,
            "limit": limit,
            "message": "can_fetch means a verified local download mapping exists; download_id is what download_book expects.",
        }

    @staticmethod
    def _book_group(candidate: dict[str, Any]) -> tuple[str, str]:
        return (_normal_text(candidate["title"]), _author_key(candidate["author"]))

    def get_book(
        self,
        query: str = "",
        isbn: str = "",
        title: str = "",
        author: str = "",
        format: str = "",
        online: bool = False,
    ) -> dict[str, Any]:
        wanted_format = _format(format)
        try:
            candidates, notes, canonical_isbn = self._search_books_internal(
                query=query,
                isbn=isbn,
                title=title,
                author=author,
                format=wanted_format,
                limit=MAX_RESULTS,
                online=bool(online),
            )
        except ServiceError as exc:
            return {"status": "error", "message": str(exc)}
        fetchable = [c for c in candidates if c["can_fetch"]]
        if wanted_format:
            fetchable = [c for c in fetchable if c["format"] == wanted_format]
        if not fetchable:
            if not candidates:
                message = "No matching book records found."
                if not online:
                    message += " Retry with online=true to search Scry if you have a key."
                result: dict[str, Any] = {
                    "status": "not_found",
                    "candidates": [],
                    "notes": notes,
                    "message": message,
                }
            elif wanted_format:
                available = sorted({c["format"] for c in candidates if c["format"]})
                result = {
                    "status": "format_unavailable",
                    "candidates": candidates,
                    "notes": notes,
                    "message": "No fetchable copy in format "
                    + wanted_format
                    + "; available formats: "
                    + (", ".join(available) or "unknown"),
                }
            else:
                result = {
                    "status": "no_fetchable_copy",
                    "candidates": candidates,
                    "notes": notes,
                    "message": "Records were found, but none has a verified local download mapping. Ask the user to choose or build the missing index.",
                }
            return result

        metadata_fallback = any(
            candidate.get("match") == "isbn_metadata" for candidate in candidates
        )
        if metadata_fallback:
            return {
                "status": "needs_selection",
                "candidates": candidates,
                "notes": notes,
                "message": "The ISBN was not found in a local ISBN index. These possible editions come from Open Library title/author metadata; ask the user to confirm one, then call download_book with its md5 and download_id.",
            }

        # ISBN identifies an edition, so format preference is enough.  For a
        # name query, only auto-pick when all fetchable results are one work.
        if canonical_isbn:
            exact_fetchable = [
                candidate
                for candidate in fetchable
                if candidate.get("match") == "isbn"
            ]
            if not exact_fetchable:
                return {
                    "status": "needs_selection",
                    "candidates": candidates,
                    "notes": notes,
                    "message": "Scry ISBN matches come from merged upstream identifiers and can disagree about the edition. Ask the user to confirm one, then call download_book with its md5 and download_id.",
                }
            groups = {canonical_isbn: exact_fetchable}
        else:
            groups = defaultdict(list)
            for candidate in fetchable:
                groups[self._book_group(candidate)].append(candidate)
        if len(groups) > 1:
            return {
                "status": "needs_selection",
                "candidates": candidates,
                "notes": notes,
                "message": "Several different books match. Ask the user to choose, then call download_book with that candidate's md5 and download_id.",
            }
        group = next(iter(groups.values()))
        ordered = sorted(
            enumerate(group),
            key=lambda pair: (
                FORMAT_RANK.get(pair[1]["format"], 99),
                pair[0],
            ),
        )
        chosen = ordered[0][1]
        return self._start_book_job(chosen, request_context="book")

    def download_book(self, md5: str, download_id: str) -> dict[str, Any]:
        md5 = str(md5 or "").strip().lower()
        download_id = str(download_id or "").strip()
        if not re.fullmatch(r"[0-9a-f]{32}", md5):
            return {"status": "error", "message": "Expected a 32-digit catalog MD5."}
        if not download_id:
            return {"status": "error", "message": "download_id is required."}
        try:
            hit = self._resolve_book_hit(md5, download_id)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
            return {"status": "error", "message": _clean(exc)}
        candidate = _book_candidate(hit, match="selection")
        candidate["download_id"] = download_id
        candidate["source_id"] = download_id
        candidate["can_fetch"] = True
        return self._start_book_job(candidate, request_context="download_book")

    def _resolve_book_hit(self, md5: str, download_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9a-f]{32}", md5):
            raise ValueError("Invalid catalog MD5")
        matches = [
            row
            for row in federation.sources(book_search.search, md5)
            if str(row.get("source_id")) == download_id
        ]
        if not matches:
            raise ValueError(
                "No unique local mapping for this candidate. Re-run search_books and use its md5/download_id pair."
            )
        # The same record can exist in several native shards.  Identical
        # mappings with the same source id are safe to collapse; genuinely
        # different releases for the same source id still require a rethink.
        identities = {
            (
                str(row.get("md5") or "").lower(),
                str(row.get("btih") or ""),
                str(row.get("name") or ""),
            )
            for row in matches
        }
        if len(identities) != 1:
            raise ValueError(
                "Ambiguous local mapping for this candidate. Re-run search_books and choose a candidate again."
            )
        hit = matches[0]
        if str(hit.get("md5") or "").lower() != md5:
            raise ValueError("Catalog mapping hash mismatch")
        return hit

    def _start_book_job(self, candidate: dict[str, Any], *, request_context: str) -> dict[str, Any]:
        md5 = candidate["md5"]
        download_id = candidate["download_id"]
        if not shutil.which("aria2c"):
            return {
                "status": "error",
                "candidate": candidate,
                "message": "aria2c is not installed. Install it before downloading torrent-backed books.",
            }
        try:
            hit = self._resolve_book_hit(md5, download_id)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
            return {
                "status": "error",
                "candidate": candidate,
                "message": _clean(exc),
            }
        title = candidate["title"] or f"Book {md5[:12]}"
        timeout = self._torrent_timeout()

        job = self.store.submit(
            kind="book",
            title=title,
            key=f"book:{md5}:{download_id}",
            run=lambda: self._run_book_job(md5, download_id, timeout),
            spec={
                "type": "book",
                "md5": md5,
                "download_id": download_id,
                "timeout": timeout,
            },
            request={
                "md5": md5,
                "download_id": download_id,
                "format": candidate.get("format"),
                "via": request_context,
            },
            result={
                "md5": md5,
                "source_id": candidate.get("source_id"),
                "download_id": download_id,
                "source": candidate.get("source"),
                "release": hit.get("name"),
                "btih": hit.get("btih"),
                "format": candidate.get("format"),
            },
        )
        return self._job_result(job, candidate, "Book download")

    def _run_book_job(self, md5: str, download_id: str, timeout: int) -> Path:
        job_control.check_cancelled()
        job_control.report_progress("Resolving the release manifest", 2)
        hit = self._resolve_book_hit(md5, download_id)
        existing = self._existing_book_path(hit)
        if existing is not None:
            job_control.report_progress("A verified file already exists; reusing it", 95)
            return existing
        path = cached_manifest(hit)
        job_control.check_cancelled()
        job_control.report_progress("Downloading the selected file over BitTorrent", 10)
        return retrieval.download(path, hit, self.downloads, timeout)

    @staticmethod
    def _md5_file(path: Path) -> str | None:
        if path.is_symlink() or not path.is_file():
            return None
        try:
            digest = hashlib.md5()
            with path.open("rb") as stream:
                while block := stream.read(1024 * 1024):
                    digest.update(block)
            return digest.hexdigest()
        except OSError:
            return None

    def _existing_book_path(self, hit: dict[str, Any]) -> Path | None:
        try:
            path = retrieval.destination(hit, self.downloads)
        except (KeyError, TypeError, ValueError):
            return None
        if self._md5_file(path) == str(hit.get("md5") or "").lower():
            return path
        return None

    def _existing_scimag_path(self, doi: str) -> Path | None:
        try:
            hits = [
                hit
                for hit in scimag.lookup(doi)
                if re.fullmatch(r"[a-f0-9]{32}", str(hit.get("md5") or ""))
            ]
        except (OSError, ValueError, sqlite3.Error):
            return None
        if len(hits) != 1:
            return None
        path = self.downloads / (hits[0]["md5"] + ".pdf")
        return path if self._md5_file(path) == hits[0]["md5"] else None

    def _existing_url_path(self, url: str) -> Path | None:
        try:
            path = open_papers.target_for_url(url, self.downloads)
        except ValueError:
            return None
        return open_papers.existing_pdf(path)

    def _existing_doi_path(self, doi: str) -> Path | None:
        try:
            path = open_papers.target_for_doi(doi, self.downloads)
        except ValueError:
            return None
        return open_papers.existing_pdf(path)

    def _existing_doi_route(self, doi: str, plan: dict[str, Any]) -> Path | None:
        """Adopt a verified target left by a crash/cancel before re-downloading."""
        existing = self._existing_doi_path(doi)
        if existing is not None:
            return existing
        for url in plan.get("direct_urls") or []:
            existing = self._existing_url_path(url)
            if existing is not None:
                return existing
        if plan.get("scimag"):
            existing = self._existing_scimag_path(doi)
            if existing is not None:
                return existing
        for md5, download_id in plan.get("mappings") or []:
            try:
                hit = self._resolve_book_hit(md5, download_id)
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
                continue
            existing = self._existing_book_path(hit)
            if existing is not None:
                return existing
        return None

    def _job_result(
        self, job: dict[str, Any], candidate: dict[str, Any] | None, what: str
    ) -> dict[str, Any]:
        if job["state"] in download_jobs.ACTIVE_STATES:
            message = (
                f"{what} started. Poll get_download with job_id {job['id']} until it is done or failed."
            )
        elif job["state"] == "done":
            message = f"{what} is already complete. The verified file is ready."
        else:
            message = job.get("error") or "The download could not be started."
        result: dict[str, Any] = {
            "status": job["state"],
            "job": job,
            "message": message,
        }
        if candidate is not None:
            result["candidate"] = candidate
        return result

    # ------------------------------------------------------------------
    # Paper discovery and retrieval
    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_doi(value: str) -> str | None:
        try:
            return paper_search.normalize_doi(str(value).strip())
        except (ValueError, AttributeError):
            return None

    @staticmethod
    def _arxiv_from(value: str) -> str | None:
        value = str(value or "").strip()
        if not value:
            return None
        match = _ARXIV.fullmatch(value)
        return match.group(1) if match else None

    @staticmethod
    def _iacr_from(value: str) -> str | None:
        value = str(value or "").strip()
        if not value:
            return None
        match = _IACR.fullmatch(value)
        if not match:
            return None
        return f"{match.group(1)}/{int(match.group(2)):03d}"

    def _direct_arxiv_candidate(self, arxiv_id: str) -> dict[str, Any]:
        title = f"arXiv:{arxiv_id}"
        author = ""
        year = None
        local = False
        if "arxiv" in self._local_available:
            try:
                rows = arxiv_index.search(arxiv_id, limit=5)
            except (OSError, ValueError, sqlite3.Error):
                rows = []
            for row in rows:
                if row.get("source_id") == "arxiv:" + arxiv_id:
                    title = row.get("title") or title
                    author = row.get("author") or ""
                    year = row.get("year")
                    local = True
                    break
        url = "https://arxiv.org/abs/" + arxiv_id
        pdf_url = "https://arxiv.org/pdf/" + arxiv_id
        return {
            "title": _clean(title),
            "author": _clean(author),
            "year": year,
            "doi": None,
            "format": "pdf",
            "source": "arXiv",
            "source_id": "arxiv:" + arxiv_id,
            "url": url,
            "pdf_url": pdf_url,
            "pdf_urls": [pdf_url],
            "is_open_access": True,
            "can_fetch": True,
            "local": local,
            "arxiv_id": arxiv_id,
            "iacr_id": None,
            "methods": ["arxiv"],
            "match": "identifier",
            "note": None,
        }

    def _direct_iacr_candidate(self, key: str) -> dict[str, Any]:
        row = None
        try:
            row = papers.by_id("iacr:" + key)
        except (OSError, sqlite3.Error):
            row = None
        title = (row or {}).get("title") or f"IACR ePrint {key}"
        author = (row or {}).get("author") or ""
        year = (row or {}).get("year") or key[:4]
        url = "https://eprint.iacr.org/" + key
        pdf_url = url + ".pdf"
        local_path = (row or {}).get("local_path")
        return {
            "title": _clean(title),
            "author": _clean(author),
            "year": year,
            "doi": None,
            "format": "pdf",
            "source": "IACR ePrint",
            "source_id": "iacr:" + key,
            "url": url,
            "pdf_url": pdf_url,
            "pdf_urls": [pdf_url],
            "is_open_access": True,
            "can_fetch": True,
            "local": bool(local_path),
            "local_path": local_path,
            "arxiv_id": None,
            "iacr_id": key,
            "methods": ["iacr"],
            "match": "identifier",
            "note": None,
        }

    @staticmethod
    def _openalex_candidate(
        row: dict[str, Any],
        *,
        match: str = "title_author",
        source: str = "OpenAlex",
    ) -> dict[str, Any]:
        pdf_urls = [
            url
            for url in row.get("pdf_urls") or []
            if isinstance(url, str) and url.startswith("https://")
        ]
        pdf_url = row.get("pdf_url")
        if pdf_url and pdf_url not in pdf_urls:
            pdf_urls.insert(0, pdf_url)
        doi = row.get("doi") if isinstance(row.get("doi"), str) else None
        open_access = bool(row.get("is_open_access"))
        can_fetch = bool(open_access and (pdf_urls or doi))
        methods = ["open_access"] if can_fetch else []
        note = None
        if row.get("is_retracted") is True:
            note = f"{source} marks this work as retracted."
        elif not open_access:
            note = f"{source} reports no open-access copy."
            if source == "OpenAlex":
                note += " A local indexed copy may still exist for a DOI lookup."
        return {
            "title": _clean(row.get("title")),
            "author": _clean(row.get("author")),
            "year": row.get("year"),
            "doi": doi,
            "format": "pdf",
            "source": source,
            "source_id": row.get("source_id"),
            "url": row.get("url"),
            "pdf_url": pdf_url,
            "pdf_urls": pdf_urls,
            "is_open_access": open_access,
            "can_fetch": can_fetch,
            "local": False,
            "arxiv_id": None,
            "iacr_id": None,
            "methods": methods,
            "match": match,
            "note": note,
        }

    @staticmethod
    def _local_paper_candidate(row: dict[str, Any]) -> dict[str, Any] | None:
        sid = str(row.get("source_id") or "")
        if sid.startswith("arxiv:"):
            arxiv_id = sid.removeprefix("arxiv:")
            url = row.get("url") or ("https://arxiv.org/abs/" + arxiv_id)
            pdf_url = row.get("pdf_url") or ("https://arxiv.org/pdf/" + arxiv_id)
            return {
                "title": _clean(row.get("title")),
                "author": _clean(row.get("author")),
                "year": row.get("year"),
                "doi": row.get("doi") or None,
                "format": "pdf",
                "source": "arXiv",
                "source_id": sid,
                "url": url,
                "pdf_url": pdf_url,
                "pdf_urls": [pdf_url],
                "is_open_access": True,
                "can_fetch": True,
                "local": True,
                "arxiv_id": arxiv_id,
                "iacr_id": None,
                "methods": ["arxiv"],
                "match": "title_author",
                "note": None,
            }
        if sid.startswith("iacr:"):
            key = sid.removeprefix("iacr:")
            url = row.get("url") or ("https://eprint.iacr.org/" + key)
            pdf_url = url.rstrip("/") + ".pdf"
            return {
                "title": _clean(row.get("title")),
                "author": _clean(row.get("author")),
                "year": row.get("year"),
                "doi": row.get("doi") or None,
                "format": "pdf",
                "source": "IACR ePrint",
                "source_id": sid,
                "url": url,
                "pdf_url": pdf_url,
                "pdf_urls": [pdf_url],
                "is_open_access": True,
                "can_fetch": True,
                "local": True,
                "local_path": row.get("local_path"),
                "arxiv_id": None,
                "iacr_id": key,
                "methods": ["iacr"],
                "match": "title_author",
                "note": None,
            }
        return None

    def _local_paper_candidates(
        self,
        query: str,
        title: str,
        author: str,
        limit: int,
        notes: list[str],
        *,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        for key in ("arxiv", "iacr"):
            if key not in self._local_available:
                continue
            try:
                rows = federation.local(
                    book_search.search, key, query, title, author, offset, limit
                )
                if rows:
                    federation.enrich(rows, book_search.search)
            except (OSError, ValueError, sqlite3.Error) as exc:
                _add_note(notes, f"Local {key} search failed: {_clean(exc)}")
                continue
            for row in rows:
                candidate = self._local_paper_candidate(row)
                if candidate is not None:
                    candidates.append(candidate)
        return candidates

    def _crossref_search_candidates(
        self, query: str, title: str, author: str, limit: int, page: int, notes: list[str]
    ) -> list[dict[str, Any]]:
        if not self._crossref_enabled():
            return []
        params = {
            "query": query,
            "title": title,
            "author": author,
            "limit": limit,
            "page": page,
        }
        try:
            rows = self._crossref_search(**params)
        except (OSError, TimeoutError, ValueError, subprocess.SubprocessError) as exc:
            _add_note(notes, f"Crossref search failed: {_clean(exc)}")
            return []
        candidates = []
        for row in rows:
            candidate = self._openalex_candidate(
                row, match="title_author", source="Crossref"
            )
            candidate["methods"] = (
                ["direct_pdf"] if candidate.get("can_fetch") else []
            )
            candidates.append(candidate)
        return candidates

    @staticmethod
    def _scry_configured() -> bool:
        return bool(
            os.environ.get("SCRY_API_KEY", "").strip()
            or (Path.home() / ".scry-key").is_file()
        )

    def _scry_journal_candidates(
        self,
        query: str,
        title: str,
        author: str,
        limit: int,
        notes: list[str],
    ) -> list[dict[str, Any]]:
        """Search Scry's journal family for metadata/local mappings, if configured."""
        if not self._scry_configured():
            return []
        try:
            rows = scry_lookup.lookup(query, title, author, limit, "journals")
        except scry_lookup.ScryNotConfigured:
            return []
        except (OSError, ValueError, sqlite3.Error, TimeoutError) as exc:
            _add_note(notes, f"Scry journal search failed: {_clean(exc)}")
            return []
        except Exception as exc:
            _add_note(
                notes,
                "Scry journal search failed: " + (_clean(exc) or type(exc).__name__),
            )
            return []
        if rows:
            try:
                federation.enrich(rows, book_search.search)
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
                _add_note(notes, f"Scry result enrichment failed: {_clean(exc)}")
        candidates = []
        for row in rows:
            candidate = self._scry_paper_candidate(row)
            if candidate is not None:
                candidates.append(candidate)
        return candidates

    @staticmethod
    def _scry_paper_candidate(row: dict[str, Any]) -> dict[str, Any] | None:
        doi = row.get("doi") if isinstance(row.get("doi"), str) else None
        mapping = _download_mapping(row)
        scimag_match = bool(row.get("scimag_match"))
        has_local = bool(mapping or scimag_match)
        # get_paper can route a metadata result only when it has a DOI,
        # arXiv ID, or IACR ID. A Scry journal mapping without a DOI is not
        # enough to fetch safely through that route.
        can_fetch = bool(has_local and doi)
        methods: list[str] = []
        if scimag_match:
            methods.append("scimag")
        if mapping:
            methods.append("local_index")
        record_id = str(row.get("record_id") or row.get("source_id") or "")
        title = _clean(row.get("title") or "")
        if not title and not doi:
            return None
        note = None
        if not can_fetch:
            if doi and has_local:
                note = "Scry found a local mapping, but a DOI is needed to route get_paper."
            elif doi:
                note = "Scry metadata only; get_paper(doi=...) can still check OpenAlex/local routes."
            else:
                note = "Scry metadata without a DOI; not directly routable."
        return {
            "title": title or doi,
            "author": _clean(row.get("author")),
            "year": row.get("year") if row.get("year") not in ("", None) else None,
            "doi": doi,
            "format": "pdf",
            "source": "Scry",
            "source_id": "scry:" + (record_id or doi or title)[:250],
            "url": row.get("url")
            or (("https://doi.org/" + quote(doi, safe="/")) if doi else None),
            "pdf_url": None,
            "pdf_urls": [],
            "is_open_access": False,
            "can_fetch": can_fetch,
            "local": has_local,
            "arxiv_id": None,
            "iacr_id": None,
            "methods": methods,
            "match": "title_author",
            "note": note,
        }

    @staticmethod
    def _paper_group(candidate: dict[str, Any]) -> tuple[str, str]:
        title = _normal_text(candidate.get("title"))
        author = _author_key(candidate.get("author"))
        if title:
            return (title, author)
        return (
            str(candidate.get("doi") or candidate.get("source_id") or ""),
            author,
        )

    @staticmethod
    def _paper_priority(candidate: dict[str, Any]) -> int:
        if candidate.get("arxiv_id"):
            return 0
        if candidate.get("iacr_id"):
            return 1
        if candidate.get("doi"):
            return 2
        return 3

    @staticmethod
    def _merge_paper_fields(target: dict[str, Any], other: dict[str, Any]) -> None:
        for key in (
            "doi",
            "year",
            "author",
            "url",
            "pdf_url",
            "is_open_access",
            "openalex_source_id",
        ):
            if not target.get(key) and other.get(key):
                target[key] = other[key]
        pdf_urls = list(target.get("pdf_urls") or [])
        for url in other.get("pdf_urls") or []:
            if url not in pdf_urls:
                pdf_urls.append(url)
        if pdf_urls:
            target["pdf_urls"] = pdf_urls
            if not target.get("pdf_url"):
                target["pdf_url"] = pdf_urls[0]
        methods = list(target.get("methods") or [])
        for method in other.get("methods") or []:
            if method not in methods:
                methods.append(method)
        target["methods"] = methods
        target["can_fetch"] = bool(target.get("can_fetch") or other.get("can_fetch"))
        target["is_open_access"] = bool(
            target.get("is_open_access") or other.get("is_open_access")
        )
        target["local"] = bool(target.get("local") or other.get("local"))
        if target.get("note") and other.get("note") is None:
            target["note"] = None

    def _merge_paper_candidates(
        self,
        local: list[dict[str, Any]],
        online: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Collapse a local arXiv/IACR hit and its OpenAlex twin."""
        merged = [dict(candidate, methods=list(candidate.get("methods") or [])) for candidate in local]
        for candidate in online:
            target = None
            for existing in merged:
                if (
                    existing.get("doi")
                    and candidate.get("doi")
                    and existing["doi"].lower() == candidate["doi"].lower()
                ):
                    target = existing
                    break
                if (
                    existing.get("source_id") == candidate.get("source_id")
                    and existing.get("source_id")
                ):
                    target = existing
                    break
                same_title = _normal_text(existing.get("title")) and (
                    _normal_text(existing.get("title"))
                    == _normal_text(candidate.get("title"))
                )
                existing_year, year = existing.get("year"), candidate.get("year")
                same_year = (
                    existing_year in (None, "")
                    or year in (None, "")
                    or str(existing_year) == str(year)
                )
                same_author = bool(_author_key(existing.get("author"))) and (
                    _author_key(existing.get("author"))
                    == _author_key(candidate.get("author"))
                )
                local_identity = bool(
                    existing.get("arxiv_id") or existing.get("iacr_id")
                )
                # Preprint and publication years often differ.  A local
                # arXiv/IACR record is still the same work when its title and
                # first author match OpenAlex; year is a weak signal there.
                # Online-only twins also need the same first author so a
                # title/year collision cannot absorb an unrelated record.
                same_work = same_author and (local_identity or same_year)
                if same_title and same_work:
                    target = existing
                    break
            if target is None:
                merged.append(
                    dict(candidate, methods=list(candidate.get("methods") or []))
                )
            else:
                if candidate.get("source_id") and not target.get("openalex_source_id"):
                    target["openalex_source_id"] = candidate["source_id"]
                self._merge_paper_fields(target, candidate)
        return merged

    # -- DOI route -------------------------------------------------------
    def _torrent_timeout(self) -> int:
        try:
            value = int(os.environ.get("SWARMHOLLER_TIMEOUT", DEFAULT_TIMEOUT))
        except (TypeError, ValueError):
            return DEFAULT_TIMEOUT
        return value if value > 0 else DEFAULT_TIMEOUT

    def _local_doi_info(self, doi: str, notes: list[str]) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        try:
            # The DOI branch of federation.local also checks the standalone
            # SciMag and Sci-Hub membership indexes, so call it even when no
            # full-text catalog is installed.
            rows = federation.local(
                book_search.search, "all", doi, "", "", 0, MAX_RESULTS
            )
            if rows:
                federation.enrich(rows, book_search.search)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
            _add_note(notes, f"Local DOI lookup failed: {_clean(exc)}")
        candidates = [_book_candidate(row, match="doi") for row in rows]
        scimag_match = any(row.get("scimag_match") for row in rows)
        mappings: list[tuple[str, str]] = []
        for candidate in candidates:
            if candidate["can_fetch"] and candidate["md5"] and candidate["download_id"]:
                pair = (candidate["md5"], candidate["download_id"])
                if pair not in mappings:
                    mappings.append(pair)
        methods = []
        if scimag_match:
            methods.append("scimag")
        if mappings:
            methods.append("local_index")
        return {
            "rows": rows,
            "candidates": candidates,
            "scimag": scimag_match,
            "mappings": mappings,
            "methods": methods,
            "can_fetch": bool(scimag_match or mappings),
        }

    @staticmethod
    def _merge_doi_info_rows(info: dict[str, Any], rows: list[dict[str, Any]]) -> None:
        """Fold extra (Scry) DOI rows into local route/mapping discovery."""
        if not rows:
            return
        candidates = [_book_candidate(row, match="doi") for row in rows]
        info["rows"].extend(rows)
        info["candidates"].extend(candidates)
        if any(row.get("scimag_match") for row in rows):
            info["scimag"] = True
        for candidate in candidates:
            if candidate["can_fetch"] and candidate["md5"] and candidate["download_id"]:
                pair = (candidate["md5"], candidate["download_id"])
                if pair not in info["mappings"]:
                    info["mappings"].append(pair)
        info["methods"] = [
            method
            for method, enabled in (
                ("scimag", info["scimag"]),
                ("local_index", bool(info["mappings"])),
            )
            if enabled
        ]
        info["can_fetch"] = bool(info["scimag"] or info["mappings"])

    @staticmethod
    def _local_doi_candidate(
        doi: str, info: dict[str, Any], *, match: str = "doi"
    ) -> dict[str, Any] | None:
        rows = info["rows"]
        if not rows:
            return None
        base = next(
            (
                candidate
                for candidate in info["candidates"]
                if candidate["title"] and candidate["title"].lower() != doi
            ),
            info["candidates"][0],
        )
        title = base["title"] if base["title"] and base["title"].lower() != doi else doi
        return {
            "title": title,
            "author": base["author"],
            "year": base["year"],
            "doi": doi,
            "format": "pdf",
            "source": base["source"],
            "source_id": base["source_id"],
            "url": "https://doi.org/" + quote(doi, safe="/"),
            "pdf_url": None,
            "pdf_urls": [],
            "is_open_access": False,
            "can_fetch": info["can_fetch"],
            "local": True,
            "arxiv_id": None,
            "iacr_id": None,
            "methods": list(info["methods"]),
            "match": match,
            "note": base["note"],
            "md5": base["md5"],
            "download_id": base["download_id"] if info["mappings"] else None,
        }

    @staticmethod
    def _merge_local_doi_metadata(
        candidate: dict[str, Any],
        doi: str,
        local_info: dict[str, Any],
        methods: list[str],
    ) -> None:
        if not local_info["can_fetch"]:
            return
        candidate["can_fetch"] = True
        candidate["local"] = True
        for method in local_info["methods"]:
            if method not in methods:
                methods.append(method)
        base = next(
            (
                row
                for row in local_info["candidates"]
                if row["title"] and row["title"].lower() != doi
            ),
            None,
        )
        if base:
            if not candidate.get("author"):
                candidate["author"] = base["author"]
            if candidate.get("year") in (None, ""):
                candidate["year"] = base["year"]
            if local_info["mappings"] and not candidate.get("md5"):
                candidate["md5"] = local_info["mappings"][0][0]
                candidate["download_id"] = local_info["mappings"][0][1]
        candidate["note"] = None

    def _prepare_doi(self, doi: str, online: bool) -> dict[str, Any]:
        notes: list[str] = []
        online_candidate: dict[str, Any] | None = None
        online_error: str | None = None
        if online:
            try:
                online_candidate = self._openalex_lookup(doi)
            except (OSError, TimeoutError, ValueError, subprocess.SubprocessError) as exc:
                online_error = _clean(exc)
                _add_note(notes, f"OpenAlex lookup failed: {online_error}")
        crossref_candidate: dict[str, Any] | None = None
        if (
            online
            and self._crossref_enabled()
            and (
                online_candidate is None
                or not online_candidate.get("is_open_access")
            )
        ):
            try:
                crossref_candidate = self._crossref_lookup(doi)
            except (OSError, TimeoutError, ValueError, subprocess.SubprocessError) as exc:
                _add_note(notes, f"Crossref lookup failed: {_clean(exc)}")
        local_info = self._local_doi_info(doi, notes)
        preliminary_route = bool(
            local_info["can_fetch"]
            or (online_candidate and online_candidate.get("is_open_access"))
            or (crossref_candidate and crossref_candidate.get("pdf_urls"))
        )
        if online and self._scry_configured() and not preliminary_route:
            try:
                scry_rows = scry_lookup.lookup(
                    doi, "", "", MAX_RESULTS, "journals"
                )
                if scry_rows:
                    federation.enrich(scry_rows, book_search.search)
                    self._merge_doi_info_rows(local_info, scry_rows)
            except scry_lookup.ScryNotConfigured:
                pass
            except (OSError, ValueError, sqlite3.Error, TimeoutError) as exc:
                _add_note(notes, f"Scry journal lookup failed: {_clean(exc)}")
            except Exception as exc:
                _add_note(
                    notes,
                    "Scry journal lookup failed: "
                    + (_clean(exc) or type(exc).__name__),
                )
        candidate: dict[str, Any] | None = None
        methods: list[str] = []
        try_open_access = False
        if online_candidate:
            candidate = self._openalex_candidate(online_candidate, match="doi")
            # We looked this record up by DOI, so it is the requested work even
            # if an upstream metadata record reports an alternate DOI.
            candidate["doi"] = doi
            candidate["url"] = "https://doi.org/" + quote(doi, safe="/")
            candidate["title"] = candidate.get("title") or doi
            try_open_access = bool(online_candidate.get("is_open_access"))
            methods.extend(candidate.get("methods") or [])
            self._merge_local_doi_metadata(candidate, doi, local_info, methods)
        elif crossref_candidate:
            candidate = self._openalex_candidate(
                crossref_candidate, match="doi", source="Crossref"
            )
            candidate["doi"] = doi
            candidate["url"] = "https://doi.org/" + quote(doi, safe="/")
            candidate["title"] = candidate.get("title") or doi
            self._merge_local_doi_metadata(candidate, doi, local_info, methods)
        elif local_info["can_fetch"]:
            candidate = self._local_doi_candidate(doi, local_info)
            methods.extend(local_info["methods"])
            try_open_access = False
        if candidate is None and local_info["rows"]:
            candidate = self._local_doi_candidate(doi, local_info)
            methods.extend(local_info["methods"])
        direct_urls: list[str] = []
        if crossref_candidate:
            for url in crossref_candidate.get("pdf_urls") or []:
                if (
                    isinstance(url, str)
                    and url.startswith("https://")
                    and url not in direct_urls
                ):
                    direct_urls.append(url)
        if candidate is not None and direct_urls:
            candidate["can_fetch"] = True
            pdf_urls = list(candidate.get("pdf_urls") or [])
            for url in direct_urls:
                if url not in pdf_urls:
                    pdf_urls.append(url)
            candidate["pdf_urls"] = pdf_urls
            candidate["pdf_url"] = candidate.get("pdf_url") or pdf_urls[0]
            if "direct_pdf" not in methods:
                methods.append("direct_pdf")
            if not candidate.get("is_open_access"):
                candidate["note"] = (
                    "OpenAlex reports no open-access copy; Crossref provides a "
                    "direct PDF link to try."
                )
        if online_error and local_info["can_fetch"]:
            # The metadata lookup failed, but retrying the OA download in the
            # background may still succeed; keep the local fallback as well.
            try_open_access = True
            if "open_access" not in methods:
                methods.append("open_access")
        can_fetch = bool(
            (candidate and candidate.get("can_fetch"))
            or local_info["can_fetch"]
            or try_open_access
            or bool(direct_urls)
        )
        if candidate is not None:
            candidate["can_fetch"] = can_fetch
            candidate["methods"] = methods
        return {
            "candidate": candidate,
            "notes": notes,
            "online_error": online_error,
            "plan": {
                "can_fetch": can_fetch,
                "open_access": bool(try_open_access),
                "direct_urls": direct_urls,
                "scimag": bool(local_info["scimag"]),
                "mappings": list(local_info["mappings"]),
            },
        }

    def _run_doi_job(self, doi: str, plan: dict[str, Any]) -> Path:
        job_control.check_cancelled()
        existing = self._existing_doi_route(doi, plan)
        if existing is not None:
            job_control.report_progress("A verified file already exists; reusing it", 95)
            return existing
        errors: list[str] = []
        if plan.get("open_access"):
            job_control.report_progress("Trying OpenAlex open-access locations", 5)
            try:
                return open_papers.download(
                    doi, self.downloads, timeout=OPEN_ACCESS_TIMEOUT
                )
            except (OSError, ValueError, subprocess.SubprocessError, TimeoutError) as exc:
                errors.append("open access: " + download_jobs.failure_message(exc))
        for url in plan.get("direct_urls") or []:
            job_control.check_cancelled()
            job_control.report_progress("Trying a direct PDF location", 15)
            try:
                return open_papers.download_url(
                    url, self.downloads, timeout=OPEN_ACCESS_TIMEOUT
                )
            except (OSError, ValueError, subprocess.SubprocessError, TimeoutError) as exc:
                errors.append("direct PDF: " + download_jobs.failure_message(exc))
        if plan.get("scimag"):
            job_control.check_cancelled()
            job_control.report_progress("Trying the SciMag torrent route", 25)
            try:
                return scimag_fetch.download(doi, self.downloads, self._torrent_timeout())
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                errors.append("SciMag: " + download_jobs.failure_message(exc))
        for md5, download_id in plan.get("mappings") or []:
            job_control.check_cancelled()
            job_control.report_progress("Trying a locally indexed copy", 35)
            try:
                hit = self._resolve_book_hit(md5, download_id)
                path = cached_manifest(hit)
                job_control.check_cancelled()
                job_control.report_progress(
                    "Downloading the indexed paper via BitTorrent", 45
                )
                return retrieval.download(
                    path, hit, self.downloads, self._torrent_timeout()
                )
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                errors.append("indexed copy: " + download_jobs.failure_message(exc))
        if not errors:
            errors.append("No usable download route was found.")
        raise ValueError("Could not retrieve this paper. " + " | ".join(errors[:4]))

    def _request_doi(self, doi: str, online: bool) -> dict[str, Any]:
        prepared = self._prepare_doi(doi, online)
        candidate = prepared["candidate"]
        notes = prepared["notes"]
        plan = prepared["plan"]
        if not plan["can_fetch"]:
            if prepared["online_error"]:
                return {
                    "status": "error",
                    "candidate": candidate,
                    "notes": notes,
                    "message": "Could not check OpenAlex for an open copy: "
                    + prepared["online_error"],
                }
            return {
                "status": "unavailable",
                "candidate": candidate,
                "notes": notes,
                "message": "No open-access copy was found and no fetchable local copy is indexed for this DOI. A local SciMag/native mapping or building the index may be required.",
            }

        title = (
            candidate["title"]
            if candidate and candidate.get("title") and candidate["title"] != doi
            else f"Paper {doi}"
        )
        job = self.store.submit(
            kind="paper",
            title=title,
            key=f"paper:doi:{doi}",
            run=lambda: self._run_doi_job(doi, plan),
            spec={"type": "doi", "doi": doi, "plan": plan},
            request={"doi": doi, "online": bool(online)},
            result={
                "doi": doi,
                "methods": [
                    method
                    for method, enabled in (
                        ("open_access", plan.get("open_access")),
                        ("direct_pdf", bool(plan.get("direct_urls"))),
                        ("scimag", plan.get("scimag")),
                        ("local_index", bool(plan.get("mappings"))),
                    )
                    if enabled
                ],
            },
        )
        result = self._job_result(job, candidate, "Paper download")
        if notes:
            result["notes"] = notes
        return result

    # -- arXiv / IACR direct routes -------------------------------------
    def _copy_local_pdf(self, source: Path, stem: str) -> Path:
        job_control.check_cancelled()
        source = source.resolve()
        if not source.is_file() or source.suffix.lower() != ".pdf":
            raise ValueError("Local paper is not a PDF")
        target = self.downloads / (stem + ".pdf")
        if target.exists() or target.is_symlink():
            raise FileExistsError(f"Already exists: {target}")
        self.downloads.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(self.downloads).free < source.stat().st_size + 128 * 1024**2:
            raise OSError("Low disk space")
        with tempfile.TemporaryDirectory(
            dir=self.downloads, prefix=".swarmholler-"
        ) as temp:
            payload = Path(temp) / "paper.pdf"
            shutil.copyfile(source, payload)
            job_control.check_cancelled()
            open_papers._validate(payload, time.monotonic() + 15)
            payload.chmod(0o600)
            os.link(payload, target)
        return target

    def _request_arxiv(self, arxiv_id: str, candidate: dict[str, Any] | None = None) -> dict[str, Any]:
        candidate = candidate or self._direct_arxiv_candidate(arxiv_id)
        title = candidate["title"] or f"arXiv:{arxiv_id}"
        url = "https://arxiv.org/pdf/" + arxiv_id
        job = self.store.submit(
            kind="paper",
            title=title,
            key=f"paper:arxiv:{arxiv_id}",
            run=lambda: self._run_arxiv_job(url),
            spec={"type": "arxiv", "arxiv_id": arxiv_id, "url": url},
            request={"arxiv_id": arxiv_id},
            result={"arxiv_id": arxiv_id, "methods": ["arxiv"], "url": url},
        )
        return self._job_result(job, candidate, "Paper download")

    def _run_arxiv_job(self, url: str) -> Path:
        job_control.check_cancelled()
        existing = self._existing_url_path(url)
        if existing is not None:
            job_control.report_progress("A verified file already exists; reusing it", 95)
            return existing
        job_control.report_progress("Downloading the arXiv PDF", 10)
        return open_papers.download_url(
            url, self.downloads, timeout=OPEN_ACCESS_TIMEOUT
        )

    def _request_iacr(self, iacr_id: str, candidate: dict[str, Any] | None = None) -> dict[str, Any]:
        candidate = candidate or self._direct_iacr_candidate(iacr_id)
        title = candidate["title"] or f"IACR ePrint {iacr_id}"
        url = "https://eprint.iacr.org/" + iacr_id + ".pdf"
        stem = "iacr-" + iacr_id.replace("/", "-")

        job = self.store.submit(
            kind="paper",
            title=title,
            key=f"paper:iacr:{iacr_id}",
            run=lambda: self._run_iacr_job(iacr_id, url, stem),
            spec={"type": "iacr", "iacr_id": iacr_id, "url": url, "stem": stem},
            request={"iacr_id": iacr_id},
            result={"iacr_id": iacr_id, "methods": ["iacr"], "url": url},
        )
        return self._job_result(job, candidate, "Paper download")

    def _run_iacr_job(self, iacr_id: str, url: str, stem: str) -> Path:
        job_control.check_cancelled()
        existing = open_papers.existing_pdf(self.downloads / (stem + ".pdf"))
        if existing is not None:
            job_control.report_progress("A verified file already exists; reusing it", 95)
            return existing
        existing = self._existing_url_path(url)
        if existing is not None:
            job_control.report_progress("A verified file already exists; reusing it", 95)
            return existing
        row = papers.by_id("iacr:" + iacr_id)
        local = row.get("local_path") if row else None
        if local and Path(local).is_file():
            job_control.report_progress("Copying the local IACR mirror PDF", 10)
            try:
                return self._copy_local_pdf(Path(local), stem)
            except job_control.JobCancelled:
                raise
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        job_control.check_cancelled()
        job_control.report_progress("Downloading the IACR ePrint PDF", 10)
        return open_papers.download_url(
            url, self.downloads, timeout=OPEN_ACCESS_TIMEOUT
        )

    def _run_from_spec(self, spec: Any):
        """Rebuild a job's callable from its persisted, server-created spec."""
        if not isinstance(spec, dict):
            raise ValueError("Job has no resumable specification")
        kind = spec.get("type")
        if kind == "book":
            md5 = str(spec["md5"])
            download_id = str(spec["download_id"])
            timeout = int(spec.get("timeout") or self._torrent_timeout())
            return lambda: self._run_book_job(md5, download_id, timeout)
        if kind == "doi":
            doi = str(spec["doi"])
            plan = spec["plan"]
            if not isinstance(plan, dict):
                raise ValueError("Invalid DOI resume plan")
            return lambda: self._run_doi_job(doi, plan)
        if kind == "arxiv":
            arxiv_id = str(spec["arxiv_id"])
            url = str(spec["url"])
            if not re.fullmatch(
                r"https://arxiv\.org/pdf/[0-9]{4}\.[0-9]{4,5}|"
                r"https://arxiv\.org/pdf/[a-z.-]+/[0-9]{7}",
                url,
                re.IGNORECASE,
            ):
                raise ValueError("Invalid arXiv resume URL")
            if not url.endswith(arxiv_id) and not _ARXIV.fullmatch(arxiv_id):
                raise ValueError("Invalid arXiv resume ID")
            return lambda: self._run_arxiv_job(url)
        if kind == "iacr":
            iacr_id = str(spec["iacr_id"])
            url = str(spec["url"])
            stem = str(spec["stem"])
            if not re.fullmatch(r"https://eprint\.iacr\.org/[0-9]{4}/[0-9]{1,4}\.pdf", url):
                raise ValueError("Invalid IACR resume URL")
            if not re.fullmatch(r"iacr-[0-9]{4}-[0-9]{1,4}", stem):
                raise ValueError("Invalid IACR resume filename stem")
            return lambda: self._run_iacr_job(iacr_id, url, stem)
        raise ValueError("Unknown resumable job type")

    def recover_interrupted(self, *, max_attempts: int = 3) -> dict[str, Any]:
        """Requeue server-restart interruptions that have a persisted spec.

        Called once when the MCP service starts. A job that has already used
        its resume budget stays ``interrupted`` for a manual re-request.
        """
        recovered: list[str] = []
        skipped: list[str] = []
        for job in self.store.recoverable(max_attempts=max_attempts):
            try:
                run = self._run_from_spec(job.get("spec"))
                requeued = self.store.requeue(
                    job["id"], run, max_attempts=max_attempts
                )
            except (KeyError, TypeError, ValueError, RuntimeError):
                requeued = None
            if requeued:
                recovered.append(job["id"])
            else:
                skipped.append(job["id"])
        return {"status": "ok", "recovered": recovered, "skipped": skipped}

    # -- public paper tools ---------------------------------------------
    @staticmethod
    def _paper_direct_mode(
        query: str,
        title: str,
        author: str,
        doi: str,
        arxiv_id: str,
        iacr_id: str,
    ) -> tuple[str | None, str | None, str | None, str | None]:
        """Return (kind, value, error, query) for direct lookup or text search."""
        explicit = [
            ("doi", doi.strip()),
            ("arxiv", arxiv_id.strip()),
            ("iacr", iacr_id.strip()),
        ]
        provided = [(kind, value) for kind, value in explicit if value]
        other = bool(query.strip() or title.strip() or author.strip())
        if len(provided) > 1 or (provided and other):
            return (
                None,
                None,
                "Use one lookup method at a time: a DOI, arXiv ID, IACR ID, or text search.",
                None,
            )
        if provided:
            kind, value = provided[0]
            if kind == "doi":
                doi_value = AgentService._normalize_doi(value)
                if not doi_value:
                    return None, None, "Expected a DOI such as 10.21105/joss.00024.", None
                return "doi", doi_value, None, None
            if kind == "arxiv":
                value = AgentService._arxiv_from(value)
                if not value:
                    return None, None, "Expected an arXiv ID such as 1706.03762.", None
                return "arxiv", value, None, None
            value = AgentService._iacr_from(value)
            if not value:
                return None, None, "Expected an IACR ePrint ID such as 2024/123.", None
            return "iacr", value, None, None
        query = query.strip()
        if query and not title.strip() and not author.strip():
            doi_value = AgentService._normalize_doi(query)
            if doi_value:
                return "doi", doi_value, None, None
            arxiv = AgentService._arxiv_from(query)
            if arxiv:
                return "arxiv", arxiv, None, None
            iacr = AgentService._iacr_from(query)
            if iacr:
                return "iacr", iacr, None, None
        if not (query or title.strip() or author.strip()):
            return None, None, "Provide a paper query, DOI, arXiv ID or IACR ID.", None
        return "text", None, None, query

    def search_papers(
        self,
        query: str = "",
        title: str = "",
        author: str = "",
        doi: str = "",
        arxiv_id: str = "",
        iacr_id: str = "",
        limit: int = 5,
        page: int = 1,
        online: bool = True,
    ) -> dict[str, Any]:
        limit = _int_in_range(limit, 1, MAX_RESULTS, "limit")
        page = _int_in_range(page, 1, 1000, "page")
        kind, value, error, text_query = self._paper_direct_mode(
            str(query or ""),
            str(title or ""),
            str(author or ""),
            str(doi or ""),
            str(arxiv_id or ""),
            str(iacr_id or ""),
        )
        if error:
            return {"status": "error", "message": error}
        if kind == "doi":
            prepared = self._prepare_doi(value, bool(online))
            candidate = prepared["candidate"]
            if candidate is None:
                if prepared["online_error"]:
                    return {
                        "status": "error",
                        "notes": prepared["notes"],
                        "message": "Could not check OpenAlex for this DOI: "
                        + prepared["online_error"],
                    }
                return {
                    "status": "no_results",
                    "candidates": [],
                    "notes": prepared["notes"],
                    "message": "No OpenAlex or local record found for this DOI.",
                }
            candidate["match"] = "doi"
            return {
                "status": "ok",
                "candidates": [candidate],
                "notes": prepared["notes"],
                "message": "can_fetch and methods describe routes get_paper may try for this DOI.",
            }
        if kind == "arxiv":
            candidate = self._direct_arxiv_candidate(value)
            candidate["match"] = "identifier"
            return {"status": "ok", "candidates": [candidate], "notes": []}
        if kind == "iacr":
            candidate = self._direct_iacr_candidate(value)
            candidate["match"] = "identifier"
            return {"status": "ok", "candidates": [candidate], "notes": []}

        notes: list[str] = []
        local = self._local_paper_candidates(
            text_query,
            str(title or "").strip(),
            str(author or "").strip(),
            limit,
            notes,
            offset=(page - 1) * limit,
        )
        online_rows: list[dict[str, Any]] = []
        online_error: str | None = None
        if online:
            try:
                search_args = {
                    "query": text_query,
                    "title": str(title or "").strip(),
                    "author": str(author or "").strip(),
                    "limit": limit,
                    "page": page,
                }
                rows = self._cache_get("openalex.search", **search_args)
                if rows is None:
                    rows = paper_search.search(**search_args)
                    self._cache_set("openalex.search", rows, **search_args)
                online_rows = [
                    self._openalex_candidate(row, match="title_author") for row in rows
                ]
            except (OSError, TimeoutError, ValueError, subprocess.SubprocessError) as exc:
                online_error = _clean(exc)
                _add_note(notes, f"OpenAlex search failed: {online_error}")
            if (not online_rows or online_error) and self._crossref_enabled():
                online_rows.extend(
                    self._crossref_search_candidates(
                        text_query,
                        str(title or "").strip(),
                        str(author or "").strip(),
                        limit,
                        page,
                        notes,
                    )
                )
            online_rows.extend(
                self._scry_journal_candidates(
                    text_query,
                    str(title or "").strip(),
                    str(author or "").strip(),
                    limit,
                    notes,
                )
            )
        if online_error and not local and not online_rows:
            return {
                "status": "error",
                "candidates": [],
                "notes": notes,
                "message": online_error or "Paper search failed.",
            }
        candidates = self._merge_paper_candidates(local, online_rows)[:limit]
        if not candidates:
            message = "No matching papers found."
            if not online:
                message += " Set online=true to search OpenAlex."
            return {"status": "no_results", "candidates": [], "notes": notes, "message": message}
        return {
            "status": "ok",
            "candidates": candidates,
            "notes": notes,
            "page": page,
            "message": "can_fetch marks papers with a downloadable open or indexed route. To fetch a chosen result, pass its doi, arxiv_id or iacr_id to get_paper.",
        }

    def get_paper(
        self,
        query: str = "",
        title: str = "",
        author: str = "",
        doi: str = "",
        arxiv_id: str = "",
        iacr_id: str = "",
        online: bool = True,
    ) -> dict[str, Any]:
        kind, value, error, text_query = self._paper_direct_mode(
            str(query or ""),
            str(title or ""),
            str(author or ""),
            str(doi or ""),
            str(arxiv_id or ""),
            str(iacr_id or ""),
        )
        if error:
            return {"status": "error", "message": error}
        if kind == "doi":
            return self._request_doi(value, bool(online))
        if kind == "arxiv":
            return self._request_arxiv(value)
        if kind == "iacr":
            return self._request_iacr(value)

        result = self.search_papers(
            query=text_query,
            title=str(title or ""),
            author=str(author or ""),
            limit=MAX_RESULTS,
            online=bool(online),
        )
        if result["status"] != "ok":
            return result
        candidates = result["candidates"]
        fetchable = [candidate for candidate in candidates if candidate["can_fetch"]]
        if not fetchable:
            return {
                "status": "no_fetchable_copy",
                "candidates": candidates,
                "notes": result.get("notes", []),
                "message": "Paper records were found, but none has a downloadable open or locally indexed copy. Ask the user whether to build an index or provide a DOI with local coverage.",
            }
        groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for candidate in fetchable:
            groups[self._paper_group(candidate)].append(candidate)
        if len(groups) > 1:
            return {
                "status": "needs_selection",
                "candidates": candidates,
                "notes": result.get("notes", []),
                "message": "Several different papers match. Ask the user to choose, then call get_paper with the chosen doi, arxiv_id or iacr_id.",
            }
        group = next(iter(groups.values()))
        chosen = min(
            enumerate(group), key=lambda pair: (self._paper_priority(pair[1]), pair[0])
        )[1]
        if chosen.get("arxiv_id"):
            return self._request_arxiv(chosen["arxiv_id"], chosen)
        if chosen.get("iacr_id"):
            return self._request_iacr(chosen["iacr_id"], chosen)
        if chosen.get("doi"):
            routed = self._request_doi(chosen["doi"], bool(online))
            if not routed.get("candidate"):
                routed["candidate"] = chosen
            return routed
        return {
            "status": "unavailable",
            "candidate": chosen,
            "message": "This result has no DOI, arXiv ID or IACR ID that get_paper can route.",
        }

    # ------------------------------------------------------------------
    # Optional Kindle delivery
    # ------------------------------------------------------------------
    def send_to_kindle(self, job_id: str, resend: bool = False) -> dict[str, Any]:
        # Serialise check -> send -> record so two concurrent calls cannot
        # both observe "not sent" and email the same file twice.
        with self._kindle_lock:
            return self._send_to_kindle(job_id, resend)

    def _send_to_kindle(self, job_id: str, resend: bool = False) -> dict[str, Any]:
        """Send the file from one completed job to the configured Kindle address.

        Only a server-held job id is accepted, never a path or address.  The
        completed file must stay inside the configured downloads directory.
        """
        job = self.store.get(job_id)
        if not job:
            return {
                "status": "not_found",
                "message": "No download with that job_id. Use list_downloads to find a completed download.",
            }
        if job["state"] != "done":
            return {
                "status": "not_ready",
                "job": job,
                "message": "This download is not complete yet. Poll get_download until its state is done.",
            }
        stored_path = job.get("path")
        if not stored_path:
            return {"status": "error", "message": "This completed job has no file path."}
        try:
            path = Path(stored_path).resolve()
            download_root = self.downloads.resolve()
            if not path.is_relative_to(download_root):
                raise ValueError("Completed file is outside the downloads directory")
            if not path.is_file():
                raise ValueError("The downloaded file no longer exists on disk")
        except (OSError, ValueError) as exc:
            return {"status": "error", "job": job, "message": _clean(exc)}

        previous = job.get("delivery") or {}
        if previous.get("state") == "sent" and not resend:
            return {
                "status": "already_sent",
                "job": job,
                "delivery": previous,
                "message": "This file was already sent to Kindle. Pass resend=true only if the user wants another copy.",
            }

        try:
            import kindle
        except ImportError as exc:
            return {
                "status": "error",
                "message": "Kindle delivery is unavailable: " + _clean(exc),
            }
        title = job.get("title") or path.stem
        try:
            sent = kindle.send_to_kindle(str(path), title)
        except kindle.KindleError as exc:
            delivery = {
                "method": "kindle",
                "state": "failed",
                "attempted_at": _now(),
                "error": _clean(exc),
            }
            updated = self.store.set_delivery(job_id, delivery)
            return {
                "status": "error",
                "job": updated or job,
                "delivery": delivery,
                "message": _clean(exc),
            }
        except (TypeError, ValueError, OSError) as exc:
            delivery = {
                "method": "kindle",
                "state": "failed",
                "attempted_at": _now(),
                "error": _clean(exc),
            }
            updated = self.store.set_delivery(job_id, delivery)
            return {
                "status": "error",
                "job": updated or job,
                "delivery": delivery,
                "message": _clean(exc),
            }
        delivery = {"method": "kindle", "state": "sent", "sent_at": _now(), **sent}
        updated = self.store.set_delivery(job_id, delivery)
        if sent.get("converted"):
            message = (
                f"Converted {sent.get('converted_from', 'the source file')} to "
                f"{sent.get('attachment_format', 'a supported format')} and sent it to Kindle. "
                "Amazon may take a few minutes to deliver it."
            )
        else:
            message = "Sent to Kindle. Amazon may take a few minutes to deliver it."
        return {
            "status": "sent",
            "job": updated or job,
            "delivery": delivery,
            "message": message,
        }
