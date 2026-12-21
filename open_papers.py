"""Resolve one DOI to a freely accessible PDF through OpenAlex.

Also provides a safe direct-URL fetcher for open-access PDF links.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, unquote, urldefrag, urlencode, urlsplit

import job_control

MAX_PDF = 64 * 1024**2


def normalize(doi):
    if not isinstance(doi, str):
        raise ValueError("Expected a DOI such as 10.21105/joss.00024")
    value = doi.strip()
    if re.match(r"^https?://(?:dx\.)?doi\.org/", value, re.IGNORECASE):
        # DOI links may percent-encode the slash or other suffix characters.
        value = unquote(urlsplit(value).path.lstrip("/"))
    value = re.sub(r"^doi:\s*", "", value, flags=re.IGNORECASE).lower()
    if not re.fullmatch(r"10\.\d{4,9}/[^\s\x00-\x1f]{1,512}", value) or any(
        p in {".", ".."} for p in value.split("/")
    ):
        raise ValueError("Expected a DOI such as 10.21105/joss.00024")
    return value


def _remaining(deadline):
    delay = deadline - time.monotonic()
    if delay <= 0:
        raise TimeoutError("Paper retrieval timed out")
    return delay


def _check_url(url):
    """Return parsed parts for a public HTTPS URL, rejecting anything else."""
    if not isinstance(url, str) or not url or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url
    ):
        raise ValueError("Expected a public HTTPS URL")
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValueError("Expected a public HTTPS URL") from exc
    if (
        parts.scheme != "https"
        or not hostname
        or parts.username is not None
        or port not in (None, 443)
        or not re.fullmatch(r"[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", hostname)
    ):
        raise ValueError("Expected a public HTTPS URL")
    return parts


def _fetch(url, path, limit, deadline):
    path = Path(path)
    for _ in range(5):
        parts = _check_url(url)
        delay = _remaining(deadline)
        command = [
            "curl",
            "-q",
            "-gsS",
            "--proto",
            "=https",
            "--max-time",
            str(round(delay, 3)),
            "--max-filesize",
            str(limit),
            "--output",
            str(path),
            "--write-out",
            "%{http_code} %{redirect_url}",
            url,
        ]
        try:
            job_control.check_cancelled()
            if job_control.cancellation_event() is None:
                # Outside a job keep the exact historical subprocess.run path
                # (tests mock it and synchronous CLI use needs no plumbing).
                result = subprocess.run(command, capture_output=True, timeout=delay)
            else:
                result = job_control.run_cancellable(
                    command, capture_output=True, timeout=delay
                )
            job_control.check_cancelled()
        except subprocess.TimeoutExpired as e:
            path.unlink(missing_ok=True)
            raise TimeoutError("Paper retrieval timed out") from e
        except job_control.JobCancelled:
            # Do not leave a partially written response behind.
            path.unlink(missing_ok=True)
            raise
        if result.returncode:
            raise OSError(
                f"Fetch failed for {parts.hostname} (curl {result.returncode})"
            )
        status, _, url = result.stdout.decode().partition(" ")
        if status == "200":
            if path.stat().st_size <= limit:
                return
            raise OSError(f"Response from {parts.hostname} exceeds {limit} bytes")
        if not status.startswith("3") or not url:
            raise OSError(f"{parts.hostname} returned HTTP {status}")
    raise ValueError("Too many redirects")


def _validate(path, deadline):
    job_control.check_cancelled()
    with path.open("rb") as f:
        if not f.read(8).startswith(b"%PDF-"):
            raise ValueError("Expected a PDF")
        f.seek(max(0, path.stat().st_size - 4096))
        if not re.search(rb"startxref\s+\d+\s+%%EOF\s*$", f.read()):
            raise ValueError("Incomplete PDF")
    job_control.check_cancelled()
    if shutil.which("pdfinfo"):
        try:
            subprocess.run(
                ["pdfinfo", str(path.resolve())],
                check=True,
                timeout=min(10, _remaining(deadline)),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except subprocess.SubprocessError as e:
            raise ValueError("PDF did not pass pdfinfo validation") from e
        job_control.check_cancelled()


def _target(folder, slug, key):
    """Return an unused, deterministic output path and check disk headroom."""
    target = folder / (
        slug + "-" + hashlib.sha256(key.encode()).hexdigest()[:12] + ".pdf"
    )
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Already exists: {target}")
    folder.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(folder).free < MAX_PDF + 128 * 1024**2:
        raise OSError("Low disk space")
    return target


def _publish(pdf, target):
    """Give a validated staging file private permissions and hard-link it in."""
    pdf.chmod(0o600)
    job_control.check_cancelled()
    os.link(pdf, target)
    try:
        # A cancel that raced with publishing must not leave a verified file
        # behind while the job is recorded as cancelled.
        job_control.check_cancelled()
    except job_control.JobCancelled:
        target.unlink(missing_ok=True)
        raise


def _finish_publish(target):
    """Final cancellation checkpoint after publishing; remove target on cancel."""
    try:
        job_control.check_cancelled()
    except job_control.JobCancelled:
        target.unlink(missing_ok=True)
        raise
    return target


def _url_slug(parts):
    label = (parts.hostname or "") + parts.path
    label = re.sub(r"[^a-z0-9.-]+", "_", label.lower()).strip("._-")[:125]
    return label or "paper"


def target_for_doi(doi, folder):
    """Return the deterministic output path for a DOI without touching disk."""
    doi = normalize(doi)
    slug = re.sub(r"[^a-z0-9.-]", "_", doi)[:125]
    return Path(folder) / (
        slug + "-" + hashlib.sha256(doi.encode()).hexdigest()[:12] + ".pdf"
    )


def target_for_url(url, folder):
    """Return the deterministic output path for a validated direct PDF URL."""
    if not isinstance(url, str):
        raise ValueError("Expected a public HTTPS URL")
    url = urldefrag(url.strip())[0]
    parts = _check_url(url)
    return Path(folder) / (
        _url_slug(parts) + "-" + hashlib.sha256(url.encode()).hexdigest()[:12] + ".pdf"
    )


def existing_pdf(path, timeout=10):
    """Return an already-published, validate-able PDF at ``path``, else None."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return None
    try:
        _validate(path, time.monotonic() + timeout)
    except (OSError, ValueError):
        return None
    return path


def download(doi, folder, timeout=60):
    """Download the first working OpenAlex OA copy, returning its local path."""
    job_control.check_cancelled()
    deadline = time.monotonic() + timeout
    doi = normalize(doi)
    folder = Path(folder)
    slug = re.sub(r"[^a-z0-9.-]", "_", doi)[:125]
    target = _target(folder, slug, doi)
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        meta = Path(temp) / "metadata"
        params = {"select": "doi,locations"}
        api_key = os.environ.get("OPENALEX_API_KEY", "").strip()
        if api_key:
            params["api_key"] = api_key
        _fetch(
            "https://api.openalex.org/works/https://doi.org/"
            + quote(doi, safe="/")
            + "?"
            + urlencode(params),
            meta,
            2 * 1024**2,
            deadline,
        )
        job_control.check_cancelled()
        record = json.loads(meta.read_bytes())
        if not isinstance(record, dict) or normalize(record.get("doi") or "") != doi:
            raise ValueError("OpenAlex DOI mismatch")
        urls = dict.fromkeys(
            l["pdf_url"]
            for l in record.get("locations") or []
            if isinstance(l, dict)
            and l.get("is_oa") is True
            and isinstance(l.get("pdf_url"), str)
            and l["pdf_url"].startswith("https://")
        )
        if not urls:
            raise ValueError(f"No open PDF location in OpenAlex for {doi}")
        for url in list(urls)[:4]:
            job_control.check_cancelled()
            pdf = Path(temp) / "paper"
            pdf.unlink(missing_ok=True)
            try:
                _fetch(url, pdf, MAX_PDF, deadline)
                _validate(pdf, deadline)
            except (OSError, ValueError) as exc:
                problem = str(exc)
                continue
            _publish(pdf, target)
            return _finish_publish(target)
        raise OSError(f"No usable open PDF for {doi}. Last error: {problem}")


def download_url(url, folder, timeout=60):
    """Download a direct HTTPS PDF URL into folder, returning its local path.

    Only public HTTPS URLs are accepted. The output filename is derived from
    the URL, so callers cannot choose an arbitrary local path.
    """
    job_control.check_cancelled()
    if not isinstance(url, str):
        raise ValueError("Expected a public HTTPS URL")
    url = urldefrag(url.strip())[0]
    parts = _check_url(url)
    deadline = time.monotonic() + timeout
    folder = Path(folder)
    target = _target(folder, _url_slug(parts), url)
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        pdf = Path(temp) / "paper"
        _fetch(url, pdf, MAX_PDF, deadline)
        _validate(pdf, deadline)
        _publish(pdf, target)
    return _finish_publish(target)
