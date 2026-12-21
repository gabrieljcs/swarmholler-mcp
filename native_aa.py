"""Import Anna's Archive Elasticsearch JSON exports, one atomic shard at a time.

python3 native_aa.py import aarecords__0.json.gz aarecords_journals__0.json.gz
python3 native_aa.py status
"""

import argparse

try:
    from isal import igzip as gzip
except ImportError:
    import gzip
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from catalog_query import match_expression
from identifiers import isbn_forms, isbn_forms_in

try:
    from orjson import loads
except ImportError:
    loads = json.loads


DB = Path(__file__).resolve().with_name("native_aa.db")
ISBN_TABLE = """
CREATE TABLE IF NOT EXISTS isbns(isbn TEXT NOT NULL, item INTEGER NOT NULL,
 PRIMARY KEY(isbn, item)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS isbn_items ON isbns(item);
"""
ISBN_KEY = re.compile(
    r"^isbns?(?:[_\-\s]?(?:10|13|best|all|list|values))*$", re.IGNORECASE
)
SCHEMA = """
CREATE TABLE shards(sha256 TEXT PRIMARY KEY, name TEXT, records INTEGER);
CREATE TABLE items(rid BLOB UNIQUE NOT NULL, title TEXT, author TEXT, year TEXT,
 lang TEXT, format TEXT, content_type TEXT, filesize INTEGER, paths TEXT, doi TEXT, scimag_id INTEGER);
""" + ISBN_TABLE + """
CREATE TABLE dois(doi TEXT COLLATE NOCASE, item INTEGER, PRIMARY KEY(doi,item)) WITHOUT ROWID;
CREATE TABLE releases(path TEXT UNIQUE NOT NULL);
CREATE VIRTUAL TABLE terms USING fts5(title,author,content='items',
 tokenize='unicode61 remove_diacritics 2',detail=column,columnsize=0);
"""


def rows(path):
    """Production dumps are JSONL. Some small development fixtures use arrays."""
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            if line.lstrip().startswith(b"["):
                yield from json.loads(line + stream.read())
                return
            yield loads(line)


def values(value):
    if not value:
        return []
    return value if isinstance(value, list) else [value]


def record_isbns(data):
    """Return every canonical ISBN form in a unified metadata record.

    Anna's Archive metadata is not uniform. ISBNs commonly live under
    ``identifiers_unified`` as ``isbn``, ``isbn13``, ``isbn10``, ``isbn_13``
    or ``isbn_10`` (list or scalar), and may also appear in top-level fields
    such as ``isbn_best``. Walk the mapping for ISBN-named keys, flatten
    lists/dicts, and normalize every value with ``identifiers.isbn_forms_in``
    so both ISBN-10 and ISBN-13 forms are kept and invalid values are skipped.
    """
    found = {}

    def collect(value):
        if isinstance(value, str):
            found.update(dict.fromkeys(isbn_forms_in(value)))
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                collect(item)
        elif isinstance(value, dict):
            for item in value.values():
                collect(item)

    def walk(value, depth=0):
        if depth > 8:
            return
        if isinstance(value, dict):
            for key, item in value.items():
                if isinstance(key, str) and ISBN_KEY.fullmatch(key):
                    collect(item)
                elif isinstance(item, (dict, list, tuple)):
                    walk(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, (dict, list, tuple)):
                    walk(item, depth + 1)

    if isinstance(data, dict):
        walk(data)
    return tuple(found)


def release_paths(src, data):
    records = []
    for key in (
        "additional_SLOW_DATA_IMPORTS_FOR_DUMPS",
        "additional_SLOW_DATA_IMPORTS",
        "additional",
    ):
        records = (src.get(key) or {}).get("torrent_paths") or []
        if records:
            break
    if not records:
        records = src.get("torrent_paths") or data.get("torrent_paths") or []
    if not records:
        records = values((data.get("classifications_unified") or {}).get("torrent"))
    for record in records:
        if isinstance(record, str):
            record = {"torrent_path": record}
        if record.get("torrent_path"):
            yield record


def source_links(src, rid):
    """Bind release-specific identifiers only to their verified source hash."""
    scimag = set()
    files = {}
    if not isinstance(rid, bytes):
        return None, files
    digest = rid.hex()
    for row in src.get("source_records") or ():
        kind = row.get("source_type") or ""
        record = row.get("source_record") or {}
        identified = record.get("md5") or (
            record.get("requested_value")
            if record.get("requested_key") == "md5"
            else None
        )
        if not isinstance(identified, str) or identified.lower() != digest:
            continue
        # File references are stored in different source-specific shapes.
        # The parent must match this MD5 and no child may contradict it.
        children = [record.get(k) for k in ("aac_file", "aa_ia_file", "duxiu_file")]
        if kind == "aac_upload":
            children.extend(record.get("files") or [])
        for child in children:
            if not isinstance(child, dict):
                continue
            folder, aacid = child.get("data_folder"), child.get("aacid")
            if not folder or not aacid:
                continue
            md5 = child.get("md5") or (child.get("metadata") or {}).get("md5")
            if md5 and str(md5).lower() != digest:
                continue
            release = folder.rsplit("/", 1)[-1].removesuffix(".torrent") + ".torrent"
            files.setdefault(release, set()).add(aacid)
        if kind == "lgli_file":
            number = record.get("scimag_id")
            if number and str(number).isdigit() and 0 < int(number) < 2**63:
                scimag.add(int(number))
        if (
            kind.startswith("aac_")
            and record.get("file_aacid")
            and record.get("file_data_folder")
        ):
            name = (
                record["file_data_folder"].rsplit("/", 1)[-1].removesuffix(".torrent")
                + ".torrent"
            )
            files.setdefault(name, set()).add(record["file_aacid"])
    return (next(iter(scimag)) if len(scimag) == 1 else None), files


def record_key(key):
    if re.fullmatch(r"(?:md5:)?[a-f0-9]{32}", key, re.IGNORECASE):
        return bytes.fromhex(key[-32:])
    if key.lower().startswith("doi:"):
        return key.lower()
    return key


def ingest(db, path):
    with path.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    if db.execute("SELECT 1 FROM shards WHERE sha256=?", (digest,)).fetchone():
        return 0
    # Older shards predate the ISBN table; create it before adding new rows.
    db.executescript(ISBN_TABLE)
    releases = {
        name: key for key, name in db.execute("SELECT rowid,path FROM releases")
    }
    count = 0
    with db:
        for raw in rows(path):
            src = raw.get("_source", raw)
            data = src["file_unified_data"]
            key = src.get("id") or raw.get("_id")
            if not key:
                raise ValueError("Missing Anna's Archive ID")
            rid = record_key(key)
            scimag_id, aac_files = source_links(src, rid)
            paths = []
            for entry in release_paths(src, data):
                name = entry["torrent_path"]
                if name not in releases:
                    releases[name] = db.execute(
                        "INSERT INTO releases VALUES(?)", (name,)
                    ).lastrowid
                extra = {
                    k: v
                    for k, v in entry.items()
                    if k
                    not in ("torrent_path", "collection", "file_level1", "file_level2")
                }
                parts = [
                    releases[name],
                    entry.get("collection", ""),
                    entry.get("file_level1", ""),
                    entry.get("file_level2", ""),
                ]
                if not parts[2] and aac_files:
                    candidates = aac_files.get(name.rsplit("/", 1)[-1], ())
                    if len(candidates) == 1:
                        parts[2] = next(iter(candidates))
                if extra:
                    parts.append(extra)
                paths.append(parts)
            title = data.get("title_best") or ""
            author = data.get("author_best") or ""
            lang = ",".join(
                values(
                    data.get("most_likely_language_codes") or data.get("language_codes")
                )
            )
            dois = values((data.get("identifiers_unified") or {}).get("doi"))
            if key.lower().startswith("doi:"):
                dois = [key[4:], *dois]
            isbns = record_isbns(data)
            entry = db.execute(
                """INSERT INTO items VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(rid) DO NOTHING""",
                (
                    rid,
                    title,
                    author,
                    data.get("year_best"),
                    lang,
                    data.get("extension_best"),
                    data.get("content_type_best"),
                    data.get("filesize_best"),
                    json.dumps(paths, ensure_ascii=False, separators=(",", ":"))
                    if paths
                    else None,
                    dois[0] if dois else None,
                    scimag_id,
                ),
            )
            if not entry.rowcount:
                # A reimport after the schema gained ISBN support must be able
                # to enrich the existing item instead of silently skipping it.
                existing = db.execute(
                    "SELECT rowid FROM items WHERE rid=?", (rid,)
                ).fetchone()
                if existing:
                    item = existing[0]
                    for doi in dois:
                        db.execute(
                            "INSERT OR IGNORE INTO dois VALUES(?,?)",
                            (doi.strip().lower(), item),
                        )
                    for isbn in isbns:
                        db.execute(
                            "INSERT OR IGNORE INTO isbns VALUES(?,?)",
                            (isbn, item),
                        )
                continue
            item = entry.lastrowid
            db.execute(
                "INSERT INTO terms(rowid,title,author) VALUES(?,?,?)",
                (item, title, author),
            )
            for doi in dois:
                db.execute(
                    "INSERT OR IGNORE INTO dois VALUES(?,?)",
                    (doi.strip().lower(), item),
                )
            for isbn in isbns:
                db.execute(
                    "INSERT OR IGNORE INTO isbns VALUES(?,?)",
                    (isbn, item),
                )
            count += 1
            if count % 100000 == 0:
                print(path.name, count, "new records pending commit", flush=True)
        if not count and not db.execute("SELECT 1 FROM items LIMIT 1").fetchone():
            raise ValueError("No records found")
        db.execute("INSERT INTO shards VALUES(?,?,?)", (digest, path.name, count))
    return count


def databases():
    if DB.exists():
        yield DB
    yield from sorted(DB.parent.glob(DB.name + ".*.db"))


def import_shard(path):
    """Keep immutable export shards separate so searches never block a large import."""
    if not re.fullmatch(r"aarecords(?:_journals)?__\d+\.json\.gz", path.name):
        raise ValueError("Unknown native export")
    dest = DB if not DB.exists() else DB.with_name(DB.name + "." + path.name + ".db")
    with tempfile.TemporaryDirectory(dir=DB.parent) as folder:
        target = Path(folder) / "build.db"
        with closing(sqlite3.connect(target)) as db:
            db.executescript(
                "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-393216;"
                + SCHEMA
            )
            count = ingest(db, path)
            db.execute("INSERT INTO terms(terms,rank) VALUES('integrity-check',1)")
            db.commit()
        os.link(target, dest)
    return count


def add(path):
    path = Path(path)
    if DB.exists():
        with closing(sqlite3.connect(DB, timeout=60)) as db:
            db.execute("PRAGMA cache_size=-131072")
            return ingest(db, path)
    with tempfile.TemporaryDirectory(dir=DB.parent) as folder:
        target = Path(folder) / "new.db"
        with closing(sqlite3.connect(target)) as db:
            db.executescript("PRAGMA cache_size=-131072;" + SCHEMA)
            count = ingest(db, path)
        os.link(target, DB)
        return count


def _table_exists(db, name):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def hit(db, row, has_isbns=None):
    rid = row["rid"]
    md5 = rid.hex() if isinstance(rid, bytes) else ""
    if md5:
        rid = "md5:" + md5
    paths = []
    for num, collection, first, second, *other in json.loads(row["paths"] or "[]"):
        path = db.execute("SELECT path FROM releases WHERE rowid=?", (num,)).fetchone()[
            0
        ]
        paths.append(
            dict(
                torrent_path=path,
                collection=collection,
                file_level1=first,
                file_level2=second,
                **(other[0] if other else {}),
            )
        )
    if has_isbns is None:
        has_isbns = _table_exists(db, "isbns")
    isbns = []
    if has_isbns:
        isbns = [
            value
            for (value,) in db.execute(
                "SELECT isbn FROM isbns WHERE item=? ORDER BY isbn", (row["rowid"],)
            )
        ]
    return {
        **{
            k: row[k] or ""
            for k in (
                "title",
                "author",
                "lang",
                "format",
                "content_type",
                "year",
                "filesize",
            )
        },
        "source_id": rid,
        "record_id": rid,
        "md5": md5,
        "doi": row["doi"] or "",
        "isbns": isbns,
        "torrent_paths": paths,
        "scimag_id": row["scimag_id"],
    }


def search(q="", title="", author="", offset=0, limit=40):
    result = []
    for path in databases():
        amount = limit + offset - len(result) if limit >= 0 else -1
        result.extend(_query(path, q, title, author, 0, amount))
        if limit >= 0 and len(result) >= limit + offset:
            break
    return result[offset:] if limit < 0 else result[offset : offset + limit]


def _query(path, q, title, author, offset, limit):
    term = q.strip()
    clauses = []
    params = []
    isbn_query = ()
    doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)", "", term, flags=re.IGNORECASE)
    if re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        clauses.append("items.rowid IN (SELECT item FROM dois WHERE doi=?)")
        params.append(doi.lower())
        term = ""
    elif forms := isbn_forms(term):
        isbn_query = forms
        term = ""
    elif re.fullmatch(r"(?:md5:)?[a-f0-9]{32}|[a-z0-9_]+:\S+", term, re.IGNORECASE):
        clauses.append("rid=?")
        params.append(record_key(term))
        term = ""
    expression = match_expression(term, title, author)
    if expression:
        clauses.append(
            "items.rowid IN (SELECT rowid FROM terms WHERE terms MATCH ? LIMIT ? OFFSET ?)"
        )
        if len(clauses) > 1 or isbn_query:
            params.extend([expression, -1, 0])
        else:
            params.extend([expression, limit, offset])
            offset = 0
    if not clauses and not isbn_query:
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        has_isbns = _table_exists(db, "isbns")
        if isbn_query:
            # A shard built before the isbns table existed simply has no ISBN
            # matches: return [] instead of raising "no such table" or sending
            # an ISBN through full-text search.
            if not has_isbns:
                return []
            placeholders = ",".join("?" * len(isbn_query))
            clauses.append(
                "items.rowid IN (SELECT item FROM isbns "
                f"WHERE isbn IN ({placeholders}))"
            )
            params.extend(isbn_query)
        rows = db.execute(
            "SELECT items.*, items.rowid AS rowid FROM items WHERE "
            + " AND ".join(clauses)
            + " LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        return [hit(db, row, has_isbns=has_isbns) for row in rows]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("import").add_argument("files", nargs="+", type=Path)
    sub.add_parser("status")
    args = parser.parse_args()
    if args.action == "import":
        for path in args.files:
            print(path, add(path), "new records", flush=True)
    else:
        for path in databases():
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                for name, count in db.execute("SELECT name,records FROM shards"):
                    print(name, count)
