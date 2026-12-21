# Building and using the indexes

[Swarmholler](README.md) can search a single database or combine several. Run these commands from the repository root. Each section describes a separate option.

## Start with one catalog

Use Python 3.11+ with SQLite FTS5, curl and a POSIX environment. The optional Parquet imports require DuckDB. aria2 provides manifest inspection and BitTorrent transfers. The project includes source pins and code. Build whichever catalogs you want.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install duckdb==2.0.1 orjson isal
.venv/bin/python fetch.py
.venv/bin/python build.py
./swarmholler --open
```

This first example checks 18 Parquet files against their SHA-256 hashes and combines [Z-Library records through August 2022](https://huggingface.co/datasets/P1ayer-1/annas-archive-index) with the [current Project Gutenberg text catalog](https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz). Allow 11 GiB free for the build. The first build produced 11,861,671 records and a 1.71 GiB database. Retain the Parquet inputs for release mapping. Build updates in a fresh directory.

## Search the hosted snapshot

For online search alone, set SCRY_API_KEY or use ~/.scry-key. No local database is needed.

```sh
./swarmholler --scry '9780262033848'
./swarmholler --scry --family journals '10.1145/359340.359342'
./swarmholler --scry --family files --content-type musical_score Beethoven
./swarmholler --scry --family metadata --title 'Invisible Cities'
```

The February 8, 2026 Scry catalog includes file-backed records, journal articles, and library metadata from sources including Open Library and WorldCat. It preserves merged identifiers that can disagree. Check the edition, especially for ISBN matches. A file flag reflects the snapshot. Download actions require an independent local mapping, a local copy or an open PDF source. Scry searches return up to 100 rows per family.

## Import Anna’s Archive metadata

Install aria2 for these steps. The tables and shard commands join a public BitTorrent swarm. Peers can see your IP address and the release infohash. The client can upload pieces during the transfer.

These commands use the [December inventory](https://web.archive.org/web/20261210013814id_/https://annas-archive.gl/dyn/torrents.json) and a pinned February 2026 database release. The bootstrap command verifies the inventory, metadata manifest and infohash. The tables command fetches five selected compressed database tables, about 1.73 GiB.

```sh
python3 aa_sync.py bootstrap
python3 aa_sync.py tables
python3 libgen.py build
python3 aa_dois.py build
```

The first import of those tables indexed 7,669,555 LibGen fiction and nonfiction rows and 88,343,818 Sci-Hub DOI entries. One malformed DOI row was skipped. DOI membership alone does not identify a file. To link the Z-Library snapshots to releases, run the following after building the initial catalog.

```sh
.venv/bin/python map_torrents.py aa-index/torrents.json
.venv/bin/python zlib3.py build
python3 zlib3.py map aa-index/native/*/mariadb/*zlib3_files*.dat.gz aa-index/torrents.json
```

[Z-Library 3](https://huggingface.co/datasets/P1ayer-1/annas-zlib3-index) contributes 2,630,955 records from August 2022 through August 2023. The mapper requires matching IDs and hashes. A reported hash alone is insufficient.

### Expand the local search index

```sh
.venv/bin/python aa_sync.py journals --limit 1
.venv/bin/python aa_sync.py status
.venv/bin/python aa_sync.py all
```

The last command starts the full run. It alternates between 12 journal and 12 general file shards. These total about 260 GB compressed. Allow additional space for the SQLite indexes and working files. The much larger metadata-only family remains available through Scry. The sync keeps the compressed inputs, checks free space, and publishes each search database after a complete gzip read and FTS integrity check. Rerun the command to resume after interruption. Work in a local filesystem supporting hard links. To import an existing export instead, use `python3 native_aa.py import PATH.json.gz`.

### Other indexes

| Command | Coverage |
|---|---|
| `python3 scimag.py build` | [April 2017 SciMag metadata](https://doi.org/10.6084/m9.figshare.5231245), 64,195,945 DOI-to-ID and MD5 candidates. Requires xz. The verified input is 5.18 GB and the index is 2.05 GB. |
| `.venv/bin/python arxiv_index.py build` | [October 2026 arXiv metadata](https://huggingface.co/datasets/librarian-bots/arxiv-metadata-snapshot), 3,224,542 distinct IDs with links to the abstract and PDF. |
| `python3 papers.py build --mirror PATH` | An existing IACR ePrint mirror. Expects the latest .git/eprint/YYYY-MM-DD/live.jsonl or an explicit --live PATH with id, title, creators and optional local relative path. |
| `python3 gather_manifests.py aa-index/torrents.json --limit 18` | Fetch and verify a batch of archived manifests, then index their MD5 filenames. |
| `python3 archive_map.py import aa-index/torrents.json DIRECTORY` | Index locally held manifests that match the inventory. |

Record totals overlap. They count source records rather than distinct works. For SciMag, a 96-bit DOI fingerprint locates a candidate in the older index. Native shards can add more links. The downloader checks the selected PDF against the full catalog MD5.

### Mirror the manifest inventory

After `python3 aa_sync.py bootstrap`, run `python3 mirror_manifests.py` to collect all 25,505 torrent manifests listed in the December snapshot. This includes metadata releases and 119 obsolete releases. The files total about 21.6 GB before filesystem and database overhead. The collector pauses below 24 GiB of free space. Allow extra room if you are importing the search indexes at the same time.

This can take a day or more. The collector asks Wayback for metadata only, checks each infohash with aria2c, and indexes MD5 filenames for offline lookup. It limits concurrency to two requests, spaces out new requests and honors server backoff. Some replays may be missing. Rerun the same command to resume. Check `python3 mirror_manifests.py --status` or **Local index coverage** for verified counts. A cached manifest says nothing about peer availability.

If you have the July 14, 2025 [annas-torrents bundle](https://github.com/milahu/annas-torrents/tree/main/release), import its `torrents.tar.xz` first to save requests. This optional path uses Python 3.12 with libtorrent as a local parser. It checks the [published SHA-256](https://github.com/milahu/annas-torrents/blob/main/torrents.tar.xz.hashes), streams the tar archive and keeps only manifests whose v1 infohash appears in the December inventory. Archive paths and scripts are ignored.

```sh
python3 aa_sync.py bootstrap
python3.12 -m venv .venv-bundle
.venv-bundle/bin/python -m pip install libtorrent==2.0.11
.venv-bundle/bin/python import_bundle.py /path/to/torrents.tar.xz
python3 mirror_manifests.py
```

## Save a file

Use the browser’s save buttons or supply exact IDs from JSON results. Use files you have permission to download. By default files go in the downloads folder beside the program. Set --output-dir for a different location.

```sh
./swarmholler --doi 10.21105/joss.00024
./swarmholler --json --title "$TITLE"
./swarmholler --manifest "$MD5" --source-id "$SOURCE_ID"
./swarmholler --get "$MD5" --source-id "$SOURCE_ID"
./swarmholler --scimag "$DOI"
```

- **Open PDF** uses HTTPS and OpenAlex open-access locations, with a 64 MiB limit. This discloses the DOI to OpenAlex and requests a copy from its host. It verifies PDF structure and uses pdfinfo when installed.
- **Manifest** checks the cache and then Wayback. Add --peers for public DHT discovery on a cache miss. If a result has a download_id, use it in place of source_id. The manifest command requests metadata only.
- **BitTorrent** exposes your IP and release infohash to peers. The client may upload pieces while transferring and stops seeding upon completion. This applies to metadata sync as well. A transfer needs a reachable peer. The --peers flag only affects how the manifest is found.
- **Single-file retrieval** selects a unique file inside a verified release and downloads the pieces it overlaps. SciMag requires its containing ZIP, which can be hundreds of megabytes. Only a PDF matching the catalog hash is kept. No ZIP member path is used as an output filename.

The default BitTorrent payload timeout is 600 seconds. Change it with --timeout. Incomplete book transfers are discarded and existing output files are preserved. MD5 checks consistency with catalog records. It does not establish authorship or file safety.

## Use it from an agent

Install the MCP dependency and connect a stdio client to the server:

```sh
.venv/bin/python -m pip install -r requirements-mcp.txt
.venv/bin/python swarmholler --mcp
```

`.venv/bin/python swarmholler --mcp` speaks MCP over stdin/stdout; it is not meant to be run interactively. Configure your client with the virtualenv Python and `swarmholler --mcp` as shown in [MCP.md](MCP.md). The server exposes book/paper search, automatic or chosen downloads, job polling, and optional Send-to-Kindle email delivery. Local search is offline; `online=true` on book search sends queries to Scry, and paper discovery uses OpenAlex (set `online=false` for local-only).

v0.2 adds resumable/cancellable jobs with progress, ISBN indexes, OpenAlex/Crossref discovery caching, Calibre-assisted Kindle email conversion, and an optional bearer-token HTTP transport (`mcp_http.py`; see [MCP.md](MCP.md)). To speed up ISBN lookup on an existing zlib3 database without reimporting it, run:

```sh
python3 zlib3.py isbn-index
```

New zlib3 builds and native shards index ISBNs automatically. Old native shards did not retain raw ISBNs, so reimport from source data that includes ISBN metadata if you need ISBN search there; a reimport now also backfills ISBNs for existing records. Kindle delivery is email via your own SMTP account; [MCP.md](MCP.md#kindle-delivery) has the Amazon approved-sender steps and configuration.

## Tests

Run `python3 -m unittest` from the checkout. The local swarm test uses a temporary tracker and an original three-file fixture on loopback. Some tests require aria2c or an installed book catalog.
