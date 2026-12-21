# Using Swarmholler from an agent

This fork adds a local **MCP server**: an agent can search for a book by title
or ISBN, ask for a paper, start the verified download, check on it later, and
optionally **email the finished file to a Kindle** through the user's own SMTP
account.

The short answer to “MCP or skill?” is **MCP for the capability, a skill only
for the habits**. MCP exposes real tools with typed arguments and results. A
skill is a prompt file; by itself it cannot search a catalog or download a
file. The server therefore includes its own workflow instructions (returned
in the MCP `initialize` response), so a separate skill is optional. A small
example skill is included in [`skills/swarmholler/SKILL.md`](skills/swarmholler/SKILL.md)
for clients that support skills.

## What was missing

Before this change Swarmholler had useful primitives, but every operation was
manual:

| Need | Before | Now |
|---|---|---|
| Agent connection | CLI flags and a loopback browser UI only | Local stdio MCP server with 10 tools (plus optional authenticated HTTP) |
| “Find a book by ISBN” | Scry only, and zlib3 ignored ISBNs | Indexed exact ISBN lookup in zlib3 and native shards; Scry and Open Library fallbacks when online |
| “Get this paper by title” | No title → paper discovery; `--doi` needed an explicit DOI | OpenAlex + Crossref discovery, Scry journals, direct arXiv/IACR and local DOI routes |
| “Just get it for me” | Agent had to compose search → manifest → get | `get_book` / `get_paper` resolve, enforce matching rules, and start a job |
| Long torrent downloads | Synchronous CLI/browser request | Persistent, resumable, cancellable jobs with progress and bounded waits |
| “Send it to my Kindle” | Nothing | Email delivery after a job completes, with optional Calibre conversion |

The original verified-retrieval rules are preserved: a catalog metadata row
never becomes a download selector unless there is an exact local MD5/release
mapping, and a downloaded file is checked against the catalog MD5. The agent
never supplies arbitrary URLs, paths, torrent hashes, or email addresses.

## What changed in v0.2

- **Faster ISBN lookup.** New and migrated zlib3 databases have an indexed
  `isbns` table; new native shards import ISBNs too. Existing zlib3 databases
  keep the old JSON fallback until you run `python3 zlib3.py isbn-index`.
  When no exact ISBN index hit exists, an online Open Library lookup can
  suggest title/author matches, but those are flagged `isbn_metadata` and
  require the user to confirm an edition. Scry ISBN matches are flagged
  `isbn_scry` and also require confirmation because Scry merges identifiers
  that can disagree.
- **Resumable, cancellable jobs.** Job records now carry a JSON `spec`.
  Interrupted jobs with a spec are automatically requeued at server startup
  (up to 3 resumes). `cancel_download` stops queued jobs and cooperatively
  interrupts running aria2c/curl transfers. `get_download` accepts
  `wait_seconds`; jobs publish phase progress.
- **Better paper discovery.** OpenAlex calls now retry 429s that include a
  numeric `Retry-After`, and successful responses are cached on disk.
  Crossref is a metadata/PDF-link fallback for DOI lookups when OpenAlex lacks
  an OA copy, and for title search when OpenAlex yields nothing.
  `search_papers` has 1-based `page` pagination, and configured Scry accounts
  add journal-family results.
- **Kindle email ergonomics.** For unsupported ebook formats, Calibre’s
  `ebook-convert` is used automatically when available; Gmail/Outlook/Yahoo/
  iCloud size warnings are surfaced; oversized files point to Amazon’s
  200 MB web uploader. The transport remains email only.
- **Packaging and safer remote use.** `pyproject.toml` adds installable entry
  points and an optional `mcp` extra; CI is included; `mcp_http.py` exposes an
  opt-in Streamable HTTP endpoint with bearer auth, Host/Origin allowlists and
  rate limiting.

## Install and connect

The MCP layer needs Python 3.11+ and the `mcp` package. The rest of
Swarmholler remains standard-library-first; the old CLI and browser UI do not
import it.

```sh
cd /absolute/path/to/swarmholler-mcp
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-mcp.txt
```

Or install the package in editable mode with the optional extra, which also
provides the `swarmholler-mcp` and `swarmholler-http` console commands:

```sh
.venv/bin/python -m pip install -e ".[mcp]"
```

Index builds and the legacy browser UI still assume a checkout (catalog source
manifests and `swarmholler` live beside the modules). An installed wheel ships
the docs/source manifests under `share/swarmholler`, but a full catalog build
should be run from the repository.

If you already built the indexes with the `.venv` described in
[`GUIDE.md`](GUIDE.md), simply install the new requirement into that same
environment. To fetch books over BitTorrent you also need `aria2c` and the
release/manifest indexes described in the guide. To fetch open papers you need
`curl`; `pdfinfo` (poppler) is recommended for PDF validation. Kindle delivery
uses only the Python standard library; Calibre’s `ebook-convert` is optional
and only needed to convert formats Kindle email rejects.

Test the wiring without a client:

```sh
.venv/bin/python -m unittest test_mcp_server
```

### Generic stdio client configuration

Most desktop MCP clients use a configuration shaped like this. Use absolute
paths and the virtualenv Python so the `mcp` package is found:

```json
{
  "mcpServers": {
    "swarmholler": {
      "command": "/absolute/path/to/swarmholler-mcp/.venv/bin/python",
      "args": [
        "/absolute/path/to/swarmholler-mcp/swarmholler",
        "--mcp"
      ],
      "env": {
        "SCRY_API_KEY": "optional-for-online-book-search",
        "SWARMHOLLER_KINDLE_TO": "reader@kindle.com",
        "SWARMHOLLER_KINDLE_FROM": "you@example.com",
        "SWARMHOLLER_SMTP_HOST": "smtp.example.com",
        "SWARMHOLLER_SMTP_PORT": "587",
        "SWARMHOLLER_SMTP_SECURITY": "starttls",
        "SWARMHOLLER_SMTP_USERNAME": "you@example.com",
        "SWARMHOLLER_SMTP_PASSWORD": "app-password"
      }
    }
  }
}
```

Client configuration keys differ (for example, some use `mcpServers`, others
`mcp.servers`); copy the `command`, `args`, and `env` fields into the shape
your client documents. `.venv/bin/python mcp_server.py` works as an equivalent
command if you prefer not to pass `--mcp` through the main executable.

Credentials are read from the server process environment. Prefer the
`~/.config/swarmholler/config.toml` file below for SMTP secrets instead of
putting a password in a chat or repository file. The server never returns a
password in a tool result.

### Optional environment settings

| Variable | Default | Purpose |
|---|---|---|
| `SWARMHOLLER_DOWNLOAD_DIR` | `downloads/` beside the program | Where verified files are saved |
| `SWARMHOLLER_STATE_DIR` | `.swarmholler/` beside the program | Persistent job records |
| `SWARMHOLLER_MAX_DOWNLOADS` | `2` | Maximum concurrent jobs (1–8) |
| `SWARMHOLLER_TIMEOUT` | `600` | Torrent transfer timeout in seconds |
| `SWARMHOLLER_CONTACT_EMAIL` | unset | Optional polite contact address for OpenAlex/Crossref |
| `OPENALEX_API_KEY` | unset | Optional OpenAlex key for a higher daily budget |
| `SWARMHOLLER_OPENALEX_RETRIES` | `2` | Retries for OpenAlex 429s that carry `Retry-After` (0–5) |
| `SWARMHOLLER_OPENALEX_RETRY_AFTER_CAP` | `5` | Maximum seconds slept per OpenAlex retry (0–60) |
| `SWARMHOLLER_CROSSREF` | `1` | Set `0`/`false` to disable the Crossref fallback |
| `SWARMHOLLER_DISCOVERY_CACHE_TTL` | `3600` | Discovery cache TTL in seconds; `0` disables caching |
| `SWARMHOLLER_DISCOVERY_CACHE_MAX_ENTRIES` | `256` | Bound for cached discovery responses |
| `SWARMHOLLER_DISCOVERY_CACHE_DIR` | `<state>/discovery-cache` | Override the discovery cache directory |
| `SCRY_API_KEY` | unset | Enables `online=true` book searches; `~/.scry-key` also works |

## Tools

| Tool | Starts a job? | What it does |
|---|---|---|
| `library_status` | No | Installed catalogs, curl/aria2c/pdfinfo/ebook-convert, Scry/Crossref/cache and Kindle configuration |
| `search_books` | No | Search local book catalogs and optionally Scry; `offset`/`limit` pagination; returns candidates with `can_fetch` and `download_id` |
| `get_book` | Yes, if unambiguous | Resolve a name/ISBN, or return `needs_selection` / `no_fetchable_copy` / `format_unavailable` |
| `download_book` | Yes | Fetch an exact candidate using its `md5` and `download_id` |
| `search_papers` | No | Search local arXiv/IACR, OpenAlex, Crossref fallback and Scry journals; `page`/`limit`; or look up a DOI, arXiv ID, or IACR ID |
| `get_paper` | Yes, if a copy is available | Resolve by identifier or title; try OpenAlex OA → Crossref PDF links → SciMag → local indexed mapping |
| `get_download` | No | Poll one job, optionally waiting up to 30s: `queued`, `running`, `cancelling`, `done`, `failed`, `interrupted`, or `cancelled` |
| `cancel_download` | No (stops a job) | Cancel a queued job or ask a running transfer to stop cooperatively |
| `list_downloads` | No | Recent jobs and recorded Kindle delivery state |
| `send_to_kindle` | No (sends an email) | Email the file from a **completed** job, optionally converting it first; only when the user explicitly asks |

`library_status` is the first call when a capability is uncertain. Search and
download tools return normal structured results for “not found”, “closed
access”, “needs selection”, and “missing dependency” rather than crashing the
server.

### Book candidates and auto-selection

Every book candidate includes:

- `title`, `author`, `year`, `format`, `lang`, `source`
- `md5` and `source_id` (where available)
- `download_id`: pass this and `md5` to `download_book` when `can_fetch=true`
- `can_fetch`: a **verified local release mapping** exists
- `note`: why a record cannot be fetched, when applicable

`search_books` accepts `limit` and `offset` for pagination. `get_book` starts
a download automatically only when:

1. an ISBN was supplied and matched an **exact** local ISBN index record (the
   best available format is chosen), or
2. all fetchable results are the same work (normalized title + first author).

If there are several works, it returns `needs_selection`. Ask the user which
one, then call `download_book(md5, download_id)`. The default format preference
is EPUB, PDF, AZW3, MOBI, AZW, FB2, DjVu, then other formats; pass
`format="pdf"` (or another format) to override. Titles are not used as proof
of an edition: ISBN matching is exact, and a name query with several possible
works is never guessed.

Examples of what the agent should do:

```text
User: Get me Dune by Frank Herbert.
Agent → get_book(title="Dune", author="Frank Herbert")
      → if needs_selection: show the candidates and ask which one
      → download_book(md5=..., download_id=...)
      → poll get_download(job_id) until state == "done"

User: Get ISBN 978-0-262-03384-8.
Agent → get_book(isbn="978-0-262-03384-8")
      → poll get_download(job_id)

User: Also send that to my Kindle.
Agent → send_to_kindle(job_id=...)
```

If local search finds nothing and you have a Scry key, the agent can retry
with `online=true` on `search_books` or `get_book`. Scry results may be
metadata-only; `can_fetch` tells you whether there is a local mapping.

### ISBN coverage

Local ISBN lookup is exact where ISBNs are indexed:

- **zlib3.db** gets an `isbns` lookup table on new builds. Existing databases
  can be migrated in place without reimporting:

  ```sh
  python3 zlib3.py isbn-index
  ```

  The old JSON-scan fallback still works until then (about 0.5s per 100k rows
  on a local benchmark; run the migration for fast lookups).
- **native_aa shards** built with this version import ISBNs into an `isbns`
  table and can match ISBN-10/13. Old shards retained no raw ISBN field, so
  they return no ISBN match until reimported from source data that includes
  ISBN metadata; a reimport now also backfills ISBNs for existing records.
  DOI/hash/title search still works on old shards.
- **Scry** can search ISBNs online when `online=true` and a key is configured.

The starter Z-Library/Gutenberg build from the README does not store ISBNs. If
no exact index matches and `online=true`, Open Library can supply title/author
metadata. Those candidates are marked `match="isbn_metadata"` and `get_book`
returns `needs_selection` even for a single work: metadata is not proof of an
edition. Ask the user to confirm, then call `download_book`. A Scry ISBN result
still needs a local release mapping (`can_fetch=true`) before retrieval, and
is flagged `isbn_scry`; `get_book` returns `needs_selection` for it rather than
auto-downloading.

### Papers

Paper requests can be made by DOI, arXiv ID, IACR ePrint ID, title, or author:

```text
User: Get me the attention is all you need paper.
Agent → get_paper(title="Attention Is All You Need")
      → if needed, ask the user to choose from needs_selection
      → poll get_download(job_id)

User: Get DOI 10.21105/joss.00024.
Agent → get_paper(doi="10.21105/joss.00024")

User: Get arXiv 1706.03762.
Agent → get_paper(arxiv_id="1706.03762")
```

Routes, in order:

1. **DOI / OpenAlex**: `open_papers.download` checks open-access locations and
   downloads an OA PDF when available.
2. **DOI / Crossref PDF links**: when OpenAlex has no OA copy, Crossref is
   queried for metadata. Safe public-HTTPS `application/pdf` links are tried
   next (they can still require publisher access; PDF validation applies).
3. **DOI / local SciMag**: if the older SciMag index maps the DOI uniquely, the
   containing ZIP is fetched over BitTorrent and only the MD5-matching PDF is
   published.
4. **DOI / local native mapping**: a local Anna’s Archive/SciMag mapping can be
   fetched through the same verified file pipeline as books.
5. **arXiv**: direct HTTPS PDF from `arxiv.org`.
6. **IACR**: use a local mirror PDF if present, otherwise the ePrint PDF URL.

The IACR site may answer automated PDF requests with a Cloudflare challenge;
the local IACR mirror from [`GUIDE.md`](GUIDE.md) is the reliable route. A
failed IACR job is reported as `failed` with a short error, not as a download.

`get_paper` for a title or author only starts a job when one work is selected;
if several distinct papers match, it returns `needs_selection` and the agent
asks the user, then calls `get_paper` with the chosen DOI/arXiv/IACR ID.
Closed-access records with no indexed local copy return
`no_fetchable_copy`, not a fake success.

### Discovery details

- OpenAlex has no API key requirement for light use, but it now has a small
  unauthenticated daily budget and rate limit. Set `OPENALEX_API_KEY` for a
  larger budget. A 429 response with a numeric `Retry-After` (up to 5 seconds
  by default) is retried up to twice; other 429s fail with a clear message.
  Tune with `SWARMHOLLER_OPENALEX_RETRIES` and
  `SWARMHOLLER_OPENALEX_RETRY_AFTER_CAP`. The background open-PDF metadata
  fetch also sends `OPENALEX_API_KEY` when set, but does not retry a 429.
- Successful OpenAlex and Crossref lookups/searches are cached as JSON under
  the state directory (1 hour TTL, 256 entries by default). Change or disable
  with `SWARMHOLLER_DISCOVERY_CACHE_TTL` / `_MAX_ENTRIES`; `0` disables.
- `search_papers` uses a 1-based `page` plus `limit` (1–10). Local arXiv/IACR
  results use the corresponding offset; OpenAlex and Crossref receive the page.
  `search_books` uses `offset` plus `limit`.
- If OpenAlex returns no results (or errors), Crossref search is used as a
  metadata fallback. Set `SWARMHOLLER_CROSSREF=0` to disable it. Crossref only
  supplies a PDF link when its metadata contains a safe public-HTTPS
  `application/pdf` link; otherwise the record is metadata-only and
  `can_fetch=false` unless a local mapping exists.
- When a Scry key is configured, journal-family results are added to paper
  title/author searches. A Scry journal row is `can_fetch=true` only when a
  local mapping and DOI are both present; otherwise it is metadata that you can
  still pass to `get_paper(doi=...)` for an OA/local check.
- Set `online=false` to stay completely offline for local arXiv/IACR searches.
  The optional `SWARMHOLLER_CONTACT_EMAIL` is passed to OpenAlex/Crossref when
  set; OpenAlex may ignore the legacy polite-pool parameter.

## Kindle delivery

Amazon does not expose a public Send-to-Kindle API. Swarmholler uses the
supported email route from your own SMTP account:

1. In Amazon **Manage Your Content and Devices → Preferences → Personal
   Document Settings**, find your `@kindle.com` Send-to-Kindle address.
2. Add your sending address to the **Approved Personal Document Email List**.
3. Configure an SMTP account (an app password is strongly recommended). The
   destination must be a `@kindle.com` (or regional `@kindle.<ccTLD>`) address.

Environment variables:

| Variable | Required? | Notes |
|---|---|---|
| `SWARMHOLLER_KINDLE_TO` | yes | Destination Send-to-Kindle address |
| `SWARMHOLLER_KINDLE_FROM` | yes | Approved sender address; bare email, no display name |
| `SWARMHOLLER_SMTP_HOST` | yes | SMTP server |
| `SWARMHOLLER_SMTP_PORT` | no | Defaults: 587 STARTTLS, 465 SSL, 25 none |
| `SWARMHOLLER_SMTP_SECURITY` | no | `starttls` (default), `ssl`, or `none` |
| `SWARMHOLLER_SMTP_USERNAME` | no | Must be set together with the password |
| `SWARMHOLLER_SMTP_PASSWORD` | no | App password; never returned or logged |
| `SWARMHOLLER_KINDLE_MAX_MB` | no | Up to 50; may be lowered for Gmail’s smaller message cap |
| `SWARMHOLLER_KINDLE_CONVERT` | no | `true`/`auto` (default) allows Calibre conversion; `0` disables it |
| `SWARMHOLLER_KINDLE_CONVERT_TIMEOUT` | no | Conversion timeout in seconds (1–600, default 120) |
| `SWARMHOLLER_KINDLE_EBOOK_CONVERT` | no | Explicit path to `ebook-convert` if it is not on `PATH` |

Or use `~/.config/swarmholler/config.toml` (override with
`SWARMHOLLER_CONFIG`, `chmod 600`):

```toml
[kindle]
to = "reader@kindle.com"
from = "you@example.com"
max_mb = 25
convert = true
convert_timeout = 120

[smtp]
host = "smtp.gmail.com"
port = 587
security = "starttls"
username = "you@example.com"
password = "your-app-password"
```

Non-empty environment variables override TOML values. `library_status` shows
whether configuration is complete with masked addresses and no secrets.

Amazon’s email service accepts PDF, EPUB, DOC/DOCX, TXT, RTF, HTM/HTML, PNG,
GIF, JPG/JPEG and BMP. It does **not** accept MOBI/AZW/AZW3 for email delivery.
The practical email cap is 50 MB total (one attachment here); use Amazon’s web
uploader for larger documents. Only one attachment is sent per email.

### Email is the transport — what about conversion?

Yes: **email via your own SMTP account is the supported transport**. No
Amazon Send-to-Kindle API exists. For formats Kindle email rejects
(MOBI/AZW/AZW3, FB2, DjVu, LIT, ODT, CHM, ZIP, CBZ/CBR, etc.), Swarmholler
uses Calibre’s `ebook-convert` automatically when it is available:

- the original download is never modified; conversion runs in a private temp
  directory with a bounded timeout, and both source and output respect the
  attachment cap;
- EPUB is the target (DjVu/DjV go to PDF); DRM-protected Kindle books cannot
  be converted;
- converted sends include `converted`, `converted_from`, and
  `attachment_format` in the send result; direct sends keep the original
  fields;
- disable with `SWARMHOLLER_KINDLE_CONVERT=0` / `[kindle] convert = false` if
  you only want supported formats. Without Calibre, the error explains how to
  install it or which formats work directly.

`kindle_status` / `library_status` warns (without failing) when the SMTP host
is Gmail, Outlook.com, Yahoo Mail or iCloud Mail and `max_mb` exceeds a safe
raw-attachment size (18 MB for 25 MB message limits; 14 MB for iCloud). Lower
`SWARMHOLLER_KINDLE_MAX_MB` for those providers; the attachment cap is not the
same as the provider’s base64-inflated message limit. Over-limit errors point
to the Send to Kindle for Web route (up to 200 MB).

`send_to_kindle(job_id)`:

- accepts only a completed job id, never a path or address;
- re-checks that the stored path is inside the downloads directory;
- sends supported formats directly and converts convertible formats when
  Calibre is available (or explains the missing converter/format);
- refuses non-convertible formats and oversized files;
- records delivery in the job, returns `already_sent` unless `resend=true`;
- reports **SMTP acceptance**, not proof that Amazon delivered the file.

Amazon may email a verification challenge (two-factor) before delivery; the
user may need to approve it. Sent files must be personal documents you have
the right to send.

## Jobs, privacy, and failure behavior

Downloads run on daemon worker threads and return a job id immediately. Job
records are written atomically under `.swarmholler/jobs/`. `get_download` and
`list_downloads` are read-only and safe to poll.

### Job states, resume, progress, and cancellation

- States: `queued` → `running` → `done` | `failed` | `cancelled`, plus
  `interrupted` after a process stop. `cancelling` is the API-level view of a
  running job with `cancel_requested=true`.
- Every v0.2 job stores a server-created JSON `spec` (book md5/download_id,
  DOI plus route plan, arXiv ID/URL, IACR ID/URL). It never contains an
  SMTP password or API key and is not accepted from tool arguments.
- On startup the server requeues `interrupted` jobs that have a spec and
  resume budget left. `resume_attempts` is visible; the default maximum is 3
  resumes (initial run plus three). A job that exhausts the budget stays
  `interrupted` for a fresh request. Cancelled jobs are never resumed.
- `get_download(job_id, wait_seconds=...)` optionally holds the poll for 0–30
  seconds. Jobs expose `progress_message`, `progress_percent`, and
  `progress_updated_at`; the current phases include resolving a manifest,
  trying OA/direct/SciMag/indexed routes, and transferring.
- `cancel_download(job_id)` cancels queued jobs before their callable starts.
  Running jobs get a cancellation signal and stop at the next safe checkpoint
  (aria2c/curl children are terminated; ZIP extraction and local copy loops
  check too). Terminal jobs are returned unchanged. A cancelled job never
  becomes done or failed.
- Jobs are per-process; two server processes sharing one state directory have
  only advisory isolation and no cross-process lock. Run one server per state
  directory unless you add external locking.

### Privacy

The stdio server opens no TCP listener. The optional HTTP transport is
described below and requires a token. Queries leave the machine only when a
tool call asks for an online path:

- `online=true` on book search sends the query to Scry.
- Paper searches use OpenAlex by default; OpenAlex errors/empty results may
  fall back to Crossref. Configured Scry accounts also receive journal
  searches, plus DOI lookups when OpenAlex, Crossref and local indexes have no
  route. `online=true` on an ISBN that is not locally indexed may query Open
  Library for metadata. `online=false` stays offline for local arXiv/IACR and
  local book search.
- Successful OpenAlex/Crossref responses are cached locally in plaintext JSON
  under the state directory (no credentials). Set the cache TTL to 0 or delete
  the cache directory if you do not want that.
- Torrent retrieval contacts peers and exposes your IP and the release
  infohash. Manifest/metadata requests go through the existing Wayback path.

The MD5 check proves consistency with the catalog record, not authorship,
legality, or safety. Use files you are allowed to download.

## Optional HTTP transport

stdio is the default and does not open a listener. If your agent cannot launch
a local process, `mcp_http.py` serves the same tools over MCP Streamable HTTP:

```sh
export SWARMHOLLER_HTTP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
.venv/bin/python mcp_http.py --port 8765
# endpoint: http://127.0.0.1:8765/mcp
# health:   http://127.0.0.1:8765/healthz
```

Security defaults:

- binds only `127.0.0.1:8765`; a non-loopback `--host` is refused unless
  `--allow-remote` is passed (that only permits the bind; it does not add TLS
  or widen Host/Origin checks);
- every `/mcp` request needs `Authorization: Bearer <token>`; the token comes
  from `SWARMHOLLER_HTTP_TOKEN` (preferred) or `--token`, must be at least 16
  characters with no whitespace, and is compared in constant time;
- Host and Origin allowlists default to loopback names. For remote use add
  `--allowed-host mcp.example.com --allowed-origin https://mcp.example.com`
  and terminate TLS at a trusted reverse proxy;
- an in-memory per-client-IP fixed-window rate limit defaults to 60 requests
  per 60 seconds (`--rate-limit`, `--rate-window`; 0 disables). Proxies require
  explicit `--trust-proxy`; `/healthz` is exempt;
- `--json-response` returns JSON from POSTs instead of SSE. Access logs do not
  include request headers or tokens.

The HTTP server reads the same `SWARMHOLLER_DOWNLOAD_DIR`,
`SWARMHOLLER_STATE_DIR`, and `SWARMHOLLER_MAX_DOWNLOADS` environment variables
as stdio. Jobs still survive via the state directory; do not run stdio and
HTTP instances against the same state directory concurrently.

After `pip install -e ".[mcp]"`, `swarmholler-http` and `swarmholler-mcp` are
available as console commands. `.github/workflows/tests.yml` runs the suite on
Python 3.11 and 3.14, installing the MCP extra.

## What to improve next

This is a usable v0.2. The remaining high-value follow-ups are:

1. **ISBN data quality.** Rebuild/reimport native shards to populate ISBNs;
   migrate existing zlib3 DBs with `isbn-index`. Open Library matches are
   conservative title/author suggestions and still require edition
   confirmation. Consider adding ISBNs to other catalog imports and recording
   edition/year for better disambiguation.
2. **Job robustness.** Add true multi-process locking, optional resumptions of
   aria2 sessions, cancellation checkpoints inside manifest fetches/pdfinfo,
   and MCP progress notifications for clients that opt in to progress tokens.
   A tiny publish→worker race can leave a verified file while the job is
   cancelled; clean-up is best-effort.
3. **Discovery quality.** Retry OpenAlex 5xx/timeouts, add Crossref retries,
   rank merged local/online results more deliberately, and cache negative
   answers. OpenAlex budget/rate-limit behavior changes over time; keep the
   `OPENALEX_API_KEY` path and caching current.
4. **Kindle beyond email.** Optional target-format choice, better DRM/encrypted
   PDF detection, and an actual provider-size check where possible. Amazon has
   no public delivery API, so success can only mean SMTP accepted the message;
   large files still need the web uploader.
5. **UI and catalog fixtures.** The browser/CLI do not yet expose the new
   job/cancel/pagination/Kindle options. Add real indexed catalog fixtures for
   edition/year/author variants and a `--mcp-http` convenience flag if you want
   one command-line surface.
6. **Packaging reach.** Publish the package, pin a tested MCP SDK range, add
   coverage for the HTTP middleware, and decide whether the HTTP transport
   should use an external OAuth provider instead of a shared bearer token.
7. **Skill packaging.** The server’s instructions already cover the playbook;
   a client-specific skill can add house rules (e.g. “always ask before any
   online query or Kindle send”).

## Tests

```sh
python3 -m unittest -q                       # 450 tests; optional MCP/HTTP tests skip
.venv/bin/python -m unittest -q              # adds MCP stdio + authenticated HTTP tests
```

The MCP stdio test starts `./swarmholler --mcp` as a real subprocess and speaks
stdio JSON-RPC to it, so it catches import errors, stdout corruption, schema
changes, and annotation regressions. The HTTP tests cover bearer auth, Host/
Origin allowlists, fixed-window rate limiting, `/healthz`, and an SDK client
over loopback. Catalog/packaging tests use real temporary SQLite shards and
never contact the network. One test starts a loopback SMTP server and verifies
the actual MIME email and PDF attachment that `send_to_kindle` emits.
