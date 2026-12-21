---
name: swarmholler
description: Find and download books or papers with the local Swarmholler MCP server, resolve ambiguous editions, and optionally send a completed file to Kindle.
---

# Swarmholler

Use the `swarmholler` MCP server when the user asks to find, download, or send
a book or paper. It works on the user's machine and catalog coverage varies.

1. Call `library_status` if you are unsure whether the needed catalog,
   `aria2c`, `ebook-convert`, Scry key, discovery cache, or Kindle settings are
   available. Do not promise a capability that the status does not show.
2. For a book by title/author or ISBN, call `get_book`.
   - If it returns `needs_selection`, show the distinct candidates and ask the
     user which one they want. Then call `download_book` with that candidate's
     `md5` and `download_id`.
   - If it returns `no_fetchable_copy`, explain that a record exists but no
     verified local copy is mapped. Do not invent a download id.
   - Pass `format` when the user cares (for example `epub` or `pdf`).
   - Candidates marked `match="isbn_metadata"` came from Open Library
     title/author metadata, not an exact ISBN index. Always ask the user to
     confirm an edition before downloading one. `match="isbn_scry"` matches
     also need confirmation because Scry's merged identifiers can disagree.
   - Use `search_books` with `limit` and `offset` to show more results.
3. For a paper, call `get_paper` with a DOI, arXiv ID, IACR ID, or title/author.
   If it returns `needs_selection`, ask the user and call `get_paper` again
   with the chosen identifier. A closed-access paper with no indexed copy is
   not downloadable through Swarmholler. `search_papers` supports `page` and
   `limit`; OpenAlex can fall back to Crossref, and configured Scry accounts
   may add journal metadata.
4. A download is asynchronous. Poll `get_download(job_id)` until its state is
   `done`, `failed`, or `cancelled`; do not claim a file is ready before then.
   A short `wait_seconds` (0–30) can hold one poll. Progress fields show the
   current phase. Interrupted jobs with a saved spec are retried on server
   startup; otherwise ask again.
5. Call `cancel_download(job_id)` only when the user wants to stop a job.
   Cancelling a running transfer is cooperative and stops at the next safe
   checkpoint; poll until state is `cancelled`.
6. Call `send_to_kindle(job_id)` only after the user explicitly asks to send
   that document to their Kindle and the job is `done`. Never pass a path,
   email address, or password to the tool. If Kindle is not configured, relay
   the missing fields from `library_status` and let the user configure them;
   do not ask for a password in chat. Delivery is email through the user's
   SMTP account. Supported formats are sent directly; when Calibre is
   installed, other convertible formats are converted to EPUB/PDF first.
7. Do not resend a file unless the user asks; `send_to_kindle` reports
   `already_sent` by default. A successful send means SMTP accepted the
   message, not that Amazon has delivered it.

Online lookup is not free of privacy impact: Scry receives book queries when
`online=true`; OpenAlex, Crossref, Scry journals, and Open Library (ISBN
metadata fallback) can receive paper/ISBN queries. Successful discovery
responses are cached locally. Ask before using online mode when the user
expects offline behavior. Torrent downloads share the user's IP with peers.
