"""Independent AA Z-Library 3 metadata index. Reported hashes are not verified file hashes."""

import argparse
import gzip
import hashlib
import json
import re
import sqlite3
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from catalog_query import match_expression
from identifiers import isbn_forms

ROOT = Path(__file__).resolve().parent
DB = ROOT / "zlib3.db"
BASE = "https://huggingface.co/datasets/P1ayer-1/annas-zlib3-index/resolve"
ISBN_SCHEMA = """
create table if not exists isbns(
  isbn text not null,
  zlibrary_id integer not null,
  primary key(isbn, zlibrary_id)
) without rowid;
"""
CREATE = """
create table books(zlibrary_id integer, aacid text, title text, author text, year text, lang text, format text, md5_reported text, filesize_reported integer, isbns text, date_added text);
""" + ISBN_SCHEMA
INDEX = ISBN_SCHEMA + """
create index numeric_ids on books(zlibrary_id);
create index reported on books(md5_reported);
create index record_ids on books(aacid);
create virtual table terms using fts5(title,author,content='books',tokenize='unicode61 remove_diacritics 2',detail=column,columnsize=0);
insert into terms(terms) values('rebuild');
insert into terms(terms,rank) values('integrity-check',1);
"""


def build():
    import duckdb

    if DB.exists():
        raise SystemExit("zlib3.db already exists")
    manifest = json.loads((ROOT / "zlib3_source.json").read_text())
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        folder = Path(tmp)
        target = folder / "zlib3.db"

        def fetch(item):
            name, digest = item
            path = folder / Path(name).name
            subprocess.run(
                [
                    "curl",
                    "-fsSL",
                    "--retry",
                    "2",
                    "--max-time",
                    "300",
                    "-o",
                    str(path),
                    f"{BASE}/{manifest['revision']}/{name}",
                ],
                check=True,
            )
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError(f"Checksum failed for {name}")
            print("Verified", name, flush=True)
            return path

        with (
            closing(sqlite3.connect(target)) as db,
            closing(
                duckdb.connect(config={"threads": 2, "memory_limit": "512MB"})
            ) as con,
        ):
            db.executescript(
                "pragma journal_mode=off; pragma synchronous=off; pragma cache_size=-131072;"
                + CREATE
            )
            with ThreadPoolExecutor(3) as pool:
                for path in pool.map(fetch, manifest["files"].items()):
                    cur = con.execute(
                        """select metadata.zlibrary_id,aacid,trim(coalesce(metadata.title,'')),trim(coalesce(metadata.author,'')),metadata.year,metadata.language,metadata.extension,lower(metadata.md5_reported),metadata.filesize_reported,to_json(metadata.isbns),metadata.date_added from read_parquet(?)""",
                        [str(path)],
                    )
                    while rows := cur.fetchmany(10000):
                        db.executemany(
                            "insert into books values(?,?,?,?,?,?,?,?,?,?,?)", rows
                        )
                    path.unlink()
                    db.commit()
                    print("Imported", db.total_changes, flush=True)
            if db.total_changes != 2630955:
                raise ValueError("Unexpected record count")
            db.executescript(INDEX)
            with db:
                count = _populate_isbn_index(db)
            print("Indexed", count, "ISBN rows", flush=True)
        target.rename(DB)


RELEASE_NAME = re.compile(
    r"annas_archive_data__aacid__zlib3_files__([0-9]{8}T[0-9]{6}Z)--[0-9]{8}T[0-9]{6}Z[.]torrent"
)
FILE_ID = re.compile(
    rb"aacid__zlib3_files__([0-9]{8}T[0-9]{6}Z)__([0-9]+)__[a-zA-Z0-9]+"
)


def release_table(inventory):
    releases = {}
    for item in json.loads(inventory.read_bytes()):
        name = item["display_name"]
        match = RELEASE_NAME.fullmatch(name)
        if not match or item.get("obsolete"):
            continue
        btih = item["btih"].lower()
        if not re.fullmatch(r"[a-f0-9]{40}", btih):
            raise ValueError("Invalid torrent hash")
        timestamp = match[1]
        if releases.setdefault(timestamp, (name, btih)) != (name, btih):
            releases[timestamp] = None
    return {k: v for k, v in releases.items() if v}


def file_rows(stream, releases, first, last):
    if (
        next(iter(stream), b"").strip()
        != b'"aacid","primary_id","md5","byte_offset","byte_length"'
    ):
        raise ValueError("Unexpected zlib3_files header")
    for line in stream:
        fields = line.split(b",")
        if len(fields) != 5:
            raise ValueError("Unexpected zlib3_files layout")
        key, primary, digest = (value.strip(b'"') for value in fields[:3])
        match = FILE_ID.fullmatch(key)
        if not match or match[2] != primary:
            continue
        identifier = int(primary)
        if identifier < first or identifier > last:
            continue
        group = match[1].decode()
        if group not in releases or not re.fullmatch(rb"[0-9a-fA-F]{32}", digest):
            continue
        yield identifier, key.decode(), digest.decode().lower(), group


def map_files(source, inventory):
    """Require agreement between record ID, file ID, digest and a unique release."""
    target = DB.with_name("zlib3_files.db")
    if target.exists():
        raise SystemExit("zlib3_files.db already exists")
    releases = release_table(inventory)
    if not releases:
        raise ValueError("Missing zlib3_files release names")
    with tempfile.TemporaryDirectory(dir=DB.parent) as tmp:
        work = Path(tmp) / target.name
        # ATTACH needs URI filename parsing on Python 3.11 (older sqlite3
        # bindings only honor ``file:`` URIs when the connection is opened
        # with uri=True).
        with closing(sqlite3.connect(work, uri=True)) as db:
            db.execute(
                "attach database ? as catalog", (DB.as_uri() + "?mode=ro&immutable=1",)
            )
            first, last = db.execute(
                "select min(zlibrary_id),max(zlibrary_id) from catalog.books"
            ).fetchone()
            db.executescript("""
                pragma journal_mode=off;
                pragma synchronous=off;
                pragma cache_size=-120000;
                create table releases(stamp text primary key,name text,btih text);
                create table links(zlibrary_id integer primary key,file_aacid text,md5 text,stamp text);
            """)
            db.executemany(
                "insert into releases values(?,?,?)",
                ((stamp, *pair) for stamp, pair in releases.items()),
            )
            with gzip.open(source) as stream:
                db.executemany(
                    """insert into links values(?,?,?,?)
                on conflict(zlibrary_id) do update set file_aacid=null""",
                    file_rows(stream, releases, first, last),
                )
            db.execute("""delete from links where file_aacid is null or not exists
              (select 1 from catalog.books b where b.zlibrary_id=links.zlibrary_id and b.md5_reported=links.md5)""")
            db.commit()
            count = db.execute("select count(*) from links").fetchone()[0]
            if not count:
                raise ValueError("No matching records")
            print("Linked", count)
        work.rename(target)


def _isbn_condition(forms):
    """SQL predicate matching any canonical ISBN form in a JSON isbns array."""
    placeholders = ",".join("?" * len(forms))
    return (
        "exists (select 1 from json_each("
        "case when json_valid(books.isbns) then books.isbns else '[]' end"
        ") as isbn where replace(replace(upper(isbn.value), '-', ''), ' ', '') "
        f"in ({placeholders}))"
    )


def _book_isbns(value):
    """Return distinct canonical ISBN forms from one ``books.isbns`` JSON value."""
    try:
        raw = (
            json.loads(value)
            if isinstance(value, (str, bytes, bytearray))
            else value
        )
    except (TypeError, ValueError):
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return ()
    forms = {}
    for item in raw:
        if not isinstance(item, str):
            continue
        for form in isbn_forms(item):
            forms[form] = None
    return tuple(forms)


def _populate_isbn_index(db):
    """Replace ``isbns`` from ``books.isbns``; return the indexed row count."""
    db.execute(ISBN_SCHEMA)
    db.execute("delete from isbns")
    pending = []
    for zlibrary_id, value in db.execute(
        "select zlibrary_id, isbns from books order by rowid"
    ):
        for form in _book_isbns(value):
            pending.append((form, zlibrary_id))
        if len(pending) >= 50000:
            db.executemany("insert or ignore into isbns values(?, ?)", pending)
            pending.clear()
    if pending:
        db.executemany("insert or ignore into isbns values(?, ?)", pending)
    return db.execute("select count(*) from isbns").fetchone()[0]


def build_isbn_index(db_path=None):
    """Create or rebuild the ISBN lookup table in an existing zlib3 database.

    ``db_path`` defaults to the module database (``zlib3.db``). Existing rows
    are replaced from ``books.isbns`` in place, so this is safe to rerun and
    needs no reimport. Returns the number of ``(isbn, zlibrary_id)`` rows in
    the index after the rebuild. Raises ``FileNotFoundError`` for a missing
    database and ``ValueError`` when the file is not a zlib3 database.
    """
    target = Path(db_path) if db_path is not None else DB
    if not target.is_file():
        raise FileNotFoundError(f"zlib3 database not found: {target}")
    with closing(sqlite3.connect(target)) as db:
        if not db.execute(
            "select 1 from sqlite_master where type='table' and name='books'"
        ).fetchone():
            raise ValueError("Not a zlib3 database (missing books table)")
        with db:
            return _populate_isbn_index(db)


def _isbn_index_ready(db):
    """Report whether the ISBN lookup table exists and contains rows."""
    if not db.execute(
        "select 1 from sqlite_master where type='table' and name='isbns'"
    ).fetchone():
        return False
    return db.execute("select 1 from isbns limit 1").fetchone() is not None


def search(q="", title="", author="", offset=0, limit=40):
    """Fielded search, or lookup by reported hash, source ID, AA record ID or ISBN."""
    query = q.strip()
    conditions = []
    params = []
    isbn_query = ()
    if re.fullmatch("[0-9a-fA-F]{32}", query):
        conditions.append("md5_reported=?")
        params.append(query.lower())
        query = ""
    elif re.fullmatch(r"zlib3:[0-9]{1,18}", query, re.IGNORECASE):
        conditions.append("zlibrary_id=?")
        params.append(int(query[6:]))
        query = ""
    elif query.startswith("aacid__zlib3_records__"):
        conditions.append("aacid=?")
        params.append(query)
        query = ""
    elif forms := isbn_forms(query):
        isbn_query = forms
        query = ""
    expression = match_expression(query, title, author)
    if expression:
        conditions.append("rowid in (select rowid from terms where terms match ?)")
        params.append(expression)
    if not conditions and not isbn_query:
        return []
    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if isbn_query:
            if _isbn_index_ready(db):
                placeholders = ",".join("?" * len(isbn_query))
                conditions.append(
                    "zlibrary_id in (select zlibrary_id from isbns "
                    f"where isbn in ({placeholders}))"
                )
            else:
                # Databases built before the isbns lookup table existed (or a
                # schema-only fixture) still work via the JSON scan.
                conditions.append(_isbn_condition(isbn_query))
            params.extend(isbn_query)
        mapping = DB.with_name("zlib3_files.db")
        linked = mapping.is_file()
        if linked:
            db.execute(
                "attach database ? as m", (mapping.as_uri() + "?mode=ro&immutable=1",)
            )
        records = []
        for row in db.execute(
            "select * from books where "
            + " and ".join(conditions)
            + " order by rowid limit ? offset ?",
            [*params, limit, offset],
        ):
            hit = dict(row)
            hit["source_id"] = f"zlib3:{row['zlibrary_id']}"
            hit["md5"] = ""
            hit["isbns"] = json.loads(row["isbns"] or "[]") or []
            if linked:
                file = db.execute(
                    "select file_aacid,md5,name,btih from m.links join m.releases using(stamp) where zlibrary_id=? and md5=?",
                    (row["zlibrary_id"], row["md5_reported"]),
                ).fetchone()
                if file:
                    hit.update(dict(file))
            records.append(hit)
        return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    actions.add_parser("build")
    index = actions.add_parser(
        "isbn-index", help="create/rebuild the ISBN lookup table in an existing database"
    )
    index.add_argument(
        "--db", type=Path, default=None, help="zlib3 database (default: zlib3.db)"
    )
    mapping = actions.add_parser("map")
    mapping.add_argument("source", type=Path, help="AA zlib3_files MariaDB .dat.gz")
    mapping.add_argument("inventory", type=Path, help="torrents.json")
    args = parser.parse_args()
    if args.command == "build":
        build()
    elif args.command == "isbn-index":
        try:
            count = build_isbn_index(args.db)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise SystemExit(f"Could not build ISBN index: {exc}") from exc
        print("Indexed", count, "ISBN rows")
    else:
        map_files(args.source, args.inventory)
