#!/usr/bin/env python3
"""Local stdio MCP server for Swarmholler.

Run directly with ``python3 mcp_server.py`` or through the main executable:

    .venv/bin/python swarmholler --mcp

The server is intentionally local-only: it speaks MCP over stdin/stdout and
never opens a network listener.  ``curl``, ``aria2c`` and SMTP are used only
when a tool explicitly performs a lookup or download.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

import agent_service
import download_jobs

SERVER_NAME = "swarmholler"
SERVER_VERSION = "0.2.0"

INSTRUCTIONS = """\
Swarmholler searches local book and paper catalogs, resolves a user's request
to a concrete file, verifies it, and downloads it in the background.

Recommended flow:

Books
- If the user names a book (title, author, or ISBN), call get_book directly.
  It auto-starts only when the result is unambiguous (or ISBN-exact); if it
  returns needs_selection, show the candidates to the user and ask which one
  they want before calling download_book with that candidate's md5 and
  download_id. A format preference such as "epub" can be passed as format.
- Use search_books when the user wants to browse or when get_book asks for a
  selection. Both local-only search and Scry online search are available;
  online=true sends the query to Scry and needs SCRY_API_KEY or ~/.scry-key.
  Use offset with limit to page through book results.
- Local ISBN lookup is exact in zlib3.db and in native shards built with
  ISBN support. With online=true and no exact hit, Open Library may supply
  title/author metadata; those matches are marked isbn_metadata and always
  require the user to confirm an edition (get_book returns needs_selection).
- can_fetch=true means a verified local release mapping exists. Never invent
  an md5, download_id, or URL; only use values returned by a tool.

Papers
- Use get_paper for a DOI, arXiv ID, IACR ePrint ID, paper title, or author.
  DOI requests try an open-access copy through OpenAlex, Crossref direct PDF
  links when available, then locally indexed SciMag/native copies. arXiv and
  IACR IDs have direct PDF routes. Title search uses local arXiv/IACR indexes,
  OpenAlex, a Crossref fallback when OpenAlex yields nothing, and Scry journals
  when a key is configured. A title alone starts a download only when one work
  is clearly selected.
- search_papers is the read-only browsing variant. online controls discovery
  (default true for papers); set online=false for offline-only. Use page with
  limit to page through paper results.

Downloads
- get_book, get_paper, and download_book start background jobs and return
  quickly. A BitTorrent transfer can take minutes.
- Poll get_download(job_id) until state is done or failed; list_downloads
  shows recent jobs. A done job includes the verified local file path.
  wait_seconds (0-30) holds one poll for a fast job; progress fields show the
  current phase. A cancelled job ends in state cancelled.
- State is persisted under the local state directory. Jobs that were active
  when the server stopped are requeued automatically on the next start when
  they have enough resume attempts; other interrupted jobs can simply be
  requested again.
- cancel_download stops queued jobs before they start or asks a running
  transfer to stop at its next safe checkpoint. Only cancel when the user asks.

Kindle
- Only call send_to_kindle when the user explicitly asks to send a document
  to their Kindle. It accepts a completed job_id, never a path or email
  address. Delivery uses the user's own SMTP configuration and their
  approved @kindle.com address by email; there is no Amazon Send-to-Kindle
  API. If it is not configured, show the user the kindle fields from
  library_status; do not ask for passwords in chat.
- Supported email formats are sent directly. Calibre's ebook-convert is used
  automatically for other convertible formats when available; otherwise the
  tool explains what is missing. Amazon's web uploader handles >50 MB files.
- A successful send means SMTP accepted the message, not that Amazon has
  already delivered it. Do not resend unless the user asks; pass resend=true
  only for an explicit second copy.

Privacy and limits
- Local search is offline. Scry (books via online=true, configured journal
  searches, and DOI lookups with no other route), OpenAlex, Crossref and Open
  Library (enabled online paths) receive the relevant query text. Successful
  discovery responses are cached locally under the state directory. Torrent
  downloads expose your IP to peers.
- The catalog hash verifies file consistency with a catalog record; it does
  not establish authorship or safety. Use files you have permission to
  download. Online/closed-access results may have no downloadable copy.
- library_status explains missing clients, catalog coverage, and delivery
  configuration. Do not claim a capability is available unless that status
  or a tool result shows it.
"""


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name, "").strip()
    return Path(value).expanduser() if value else default


def create_service() -> agent_service.AgentService:
    """Build the service from the local environment (used by the stdio entry)."""
    downloads = _env_path("SWARMHOLLER_DOWNLOAD_DIR", download_jobs.DEFAULT_DOWNLOAD_DIR)
    state = _env_path("SWARMHOLLER_STATE_DIR", download_jobs.DEFAULT_STATE_DIR)
    try:
        workers = int(os.environ.get("SWARMHOLLER_MAX_DOWNLOADS", "2"))
    except ValueError:
        workers = 2
    store = download_jobs.JobStore(
        state_dir=state,
        download_dir=downloads,
        max_workers=max(1, min(workers, 8)),
    )
    service = agent_service.AgentService(store)
    service.recover_interrupted()
    return service


def build_server(service: agent_service.AgentService | None = None) -> MCPServer:
    """Create the MCPServer wiring. Tests may inject a service."""
    service = service or create_service()
    server = MCPServer(
        name=SERVER_NAME,
        version=SERVER_VERSION,
        instructions=INSTRUCTIONS,
    )

    read_only = dict(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
    read_only_online = {**read_only, "open_world_hint": True}
    starts_job = dict(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )

    @server.tool(
        title="Library status",
        annotations=ToolAnnotations(**read_only),
        structured_output=True,
    )
    def library_status() -> dict[str, Any]:
        """Check installed catalogs, retrieval tools, online search, and Kindle configuration.

        Call this first when a request may need a missing catalog, aria2c, curl,
        a Scry key, or Send-to-Kindle settings. Local only; makes no requests.
        """
        return service.library_status()

    @server.tool(
        title="Search books",
        annotations=ToolAnnotations(**read_only_online),
        structured_output=True,
    )
    def search_books(
        query: Annotated[
            str,
            Field(
                description="Free-text title/author query, or a bare ISBN-10/ISBN-13. Leave empty when using isbn/title/author."
            ),
        ] = "",
        isbn: Annotated[
            str,
            Field(description="ISBN-10 or ISBN-13, with or without hyphens. Cannot be combined with query/title/author."),
        ] = "",
        title: Annotated[str, Field(description="Words that must appear in the title.")] = "",
        author: Annotated[str, Field(description="Words that must appear in the author field.")] = "",
        format: Annotated[
            str,
            Field(description="Optional exact format filter, e.g. epub or pdf."),
        ] = "",
        limit: Annotated[int, Field(description="Maximum results (1-10).", ge=1, le=10)] = 5,
        offset: Annotated[
            int,
            Field(description="Number of matching book results to skip (pagination).", ge=0, le=10000),
        ] = 0,
        online: Annotated[
            bool,
            Field(description="Also search Scry online (needs SCRY_API_KEY; sends the query to Scry)."),
        ] = False,
    ) -> dict[str, Any]:
        """Search books and return normalized candidates without downloading anything.

        Use get_book for a direct request. Each candidate includes title, author,
        format, md5, source_id, download_id, and can_fetch. can_fetch=true means
        a verified local release mapping exists; only then can download_book
        fetch it. Online Scry results may be metadata-only or need a local index.
        """
        return service.search_books(
            query=query,
            isbn=isbn,
            title=title,
            author=author,
            format=format,
            limit=limit,
            offset=offset,
            online=online,
        )

    @server.tool(
        title="Get a book",
        annotations=ToolAnnotations(**starts_job),
        structured_output=True,
    )
    def get_book(
        query: Annotated[
            str,
            Field(
                description="Book title/author request or a bare ISBN. Leave empty when using isbn/title/author."
            ),
        ] = "",
        isbn: Annotated[
            str,
            Field(description="ISBN-10 or ISBN-13, with or without hyphens."),
        ] = "",
        title: Annotated[str, Field(description="Words that must appear in the title.")] = "",
        author: Annotated[str, Field(description="Words that must appear in the author field.")] = "",
        format: Annotated[
            str,
            Field(description="Optional preferred format, e.g. epub or pdf."),
        ] = "",
        online: Annotated[
            bool,
            Field(description="Also search Scry online (needs SCRY_API_KEY; sends the query to Scry)."),
        ] = False,
    ) -> dict[str, Any]:
        """Resolve a book request by name or ISBN and start the download if unambiguous.

        An exact local-index ISBN auto-selects using the format preference.
        Scry ISBN matches and Open Library metadata matches always return
        needs_selection for user confirmation. A title/author request
        auto-starts only when the fetchable results are one work; if several
        books match, this returns needs_selection with candidates and asks you
        to choose (then call download_book with md5 and download_id).
        Returns a background job; poll get_download. Does not email Kindle.
        """
        return service.get_book(
            query=query,
            isbn=isbn,
            title=title,
            author=author,
            format=format,
            online=online,
        )

    @server.tool(
        title="Download a selected book",
        annotations=ToolAnnotations(**starts_job),
        structured_output=True,
    )
    def download_book(
        md5: Annotated[
            str,
            Field(description="The 32-hex catalog MD5 from a can_fetch=true search candidate."),
        ],
        download_id: Annotated[
            str,
            Field(description="The download_id from that same candidate; identifies the local release mapping."),
        ],
    ) -> dict[str, Any]:
        """Start a verified BitTorrent download for an exact search candidate.

        Use this after the user chooses among candidates. The server re-checks
        that md5/download_id is a unique local mapping before transferring; it
        never accepts a torrent URL or output path. Returns a pollable job.
        """
        return service.download_book(md5=md5, download_id=download_id)

    @server.tool(
        title="Search papers",
        annotations=ToolAnnotations(**read_only_online),
        structured_output=True,
    )
    def search_papers(
        query: Annotated[
            str,
            Field(
                description="Paper title/author keywords, or a bare DOI, arXiv ID, or IACR ePrint ID."
            ),
        ] = "",
        title: Annotated[str, Field(description="Words that must appear in the title.")] = "",
        author: Annotated[str, Field(description="Words that must appear in the author field.")] = "",
        doi: Annotated[
            str,
            Field(description="Exact DOI, e.g. 10.21105/joss.00024. Use one lookup method at a time."),
        ] = "",
        arxiv_id: Annotated[
            str,
            Field(description="Exact arXiv ID, e.g. 1706.03762."),
        ] = "",
        iacr_id: Annotated[
            str,
            Field(description="Exact IACR ePrint ID, e.g. 2024/123."),
        ] = "",
        limit: Annotated[int, Field(description="Maximum results (1-10).", ge=1, le=10)] = 5,
        page: Annotated[
            int,
            Field(description="1-based result page for title/author search.", ge=1, le=1000),
        ] = 1,
        online: Annotated[
            bool,
            Field(description="Use OpenAlex discovery as well as local arXiv/IACR indexes. Sends the query to OpenAlex."),
        ] = True,
    ) -> dict[str, Any]:
        """Find papers by title, author, DOI, arXiv ID, or IACR ePrint ID.

        Read-only; does not download. Each candidate has can_fetch, methods, and
        when available doi/arxiv_id/iacr_id. To fetch a chosen result, call
        get_paper with that identifier (or its title). Closed-access results
        with no local indexed copy have can_fetch=false.
        """
        return service.search_papers(
            query=query,
            title=title,
            author=author,
            doi=doi,
            arxiv_id=arxiv_id,
            iacr_id=iacr_id,
            limit=limit,
            page=page,
            online=online,
        )

    @server.tool(
        title="Get a paper",
        annotations=ToolAnnotations(**starts_job),
        structured_output=True,
    )
    def get_paper(
        query: Annotated[
            str,
            Field(
                description="Paper title/author request, or a bare DOI, arXiv ID, or IACR ePrint ID."
            ),
        ] = "",
        title: Annotated[str, Field(description="Words that must appear in the title.")] = "",
        author: Annotated[str, Field(description="Words that must appear in the author field.")] = "",
        doi: Annotated[
            str,
            Field(description="Exact DOI, e.g. 10.21105/joss.00024."),
        ] = "",
        arxiv_id: Annotated[
            str,
            Field(description="Exact arXiv ID, e.g. 1706.03762."),
        ] = "",
        iacr_id: Annotated[
            str,
            Field(description="Exact IACR ePrint ID, e.g. 2024/123."),
        ] = "",
        online: Annotated[
            bool,
            Field(description="Use OpenAlex for discovery/open-access lookup (default true). Set false for local-only."),
        ] = True,
    ) -> dict[str, Any]:
        """Resolve and start downloading a paper by DOI, arXiv/IACR ID, title, or author.

        DOI requests try an open-access copy through OpenAlex first and local
        SciMag/native copies next. arXiv/IACR IDs fetch directly. A title or
        author request auto-starts only when one work is selected; otherwise
        this returns needs_selection and you should ask the user, then call
        get_paper with the chosen DOI/arXiv/IACR ID. Returns a pollable job.
        """
        return service.get_paper(
            query=query,
            title=title,
            author=author,
            doi=doi,
            arxiv_id=arxiv_id,
            iacr_id=iacr_id,
            online=online,
        )

    @server.tool(
        title="Download status",
        annotations=ToolAnnotations(**read_only),
        structured_output=True,
    )
    def get_download(
        job_id: Annotated[
            str,
            Field(description="The job id returned by get_book, get_paper, or download_book."),
        ],
        wait_seconds: Annotated[
            int,
            Field(
                description="Optionally wait up to this many seconds (0-30) for the job to finish before returning.",
                ge=0,
                le=30,
            ),
        ] = 0,
    ) -> dict[str, Any]:
        """Check one background download job.

        Poll until state is done or failed. Done jobs include the verified local
        file path; failed jobs include a short error. A queued/running job is
        still in progress. wait_seconds holds the poll briefly for a fast job.
        A running job with cancel_requested reports status "cancelling".
        """
        return service.get_download(job_id, wait_seconds=wait_seconds)

    @server.tool(
        title="Cancel a download",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        structured_output=True,
    )
    def cancel_download(
        job_id: Annotated[
            str,
            Field(description="The job id to cancel."),
        ],
    ) -> dict[str, Any]:
        """Cancel a queued download or request cancellation of a running one.

        Queued jobs stop before starting. Running jobs stop at the next safe
        checkpoint (active network/subprocess work is interrupted cooperatively);
        poll get_download until state is cancelled. Finished jobs cannot be
        cancelled. Use this only when the user wants to stop that download.
        """
        return service.cancel_download(job_id)

    @server.tool(
        title="Recent downloads",
        annotations=ToolAnnotations(**read_only),
        structured_output=True,
    )
    def list_downloads(
        limit: Annotated[int, Field(description="Maximum recent jobs (1-100).", ge=1, le=100)] = 20,
    ) -> dict[str, Any]:
        """List recent download jobs, newest first, including any Kindle delivery state."""
        return service.list_downloads(limit=limit)

    @server.tool(
        title="Send to Kindle",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=True,
        ),
        structured_output=True,
    )
    def send_to_kindle(
        job_id: Annotated[
            str,
            Field(description="A completed download's job id."),
        ],
        resend: Annotated[
            bool,
            Field(description="Allow a second copy after a successful send. Only with explicit user request."),
        ] = False,
    ) -> dict[str, Any]:
        """Email a completed download to the configured Kindle address as an attachment.

        Call only when the user explicitly asks to send that document to Kindle.
        Accepts a completed job_id, not a file path or email address. Uses the
        user's SMTP settings and approved sender address from configuration.
        Supported formats are sent directly; when Calibre's ebook-convert is
        installed, other convertible formats (MOBI, AZW3, FB2, DJVU, etc.) are
        converted to EPUB/PDF in a temporary directory first. Calibre is optional.
        Returns sent, already_sent, not_ready, not_found, or error. Success means
        the SMTP server accepted the message, not that Amazon delivered it.
        """
        return service.send_to_kindle(job_id=job_id, resend=resend)

    return server


def main() -> None:
    server = build_server()
    server.run("stdio")


if __name__ == "__main__":
    main()
