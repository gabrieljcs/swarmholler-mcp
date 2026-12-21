"""Search the original Z-Library/Gutenberg book catalog.

Kept separate from the ``swarmholler`` executable so the HTTP UI, CLI and MCP
server all query the same code path.
"""

import contextlib
import re
import sqlite3
from pathlib import Path
from time import monotonic

from catalog_query import match_expression

ROOT = Path(__file__).resolve().parent


def search(q="", title="", author="", offset=0, limit=40):
    expression = match_expression(q, title, author)
    if not expression:
        return []
    cols = "title,author,year,lang,format,lower(hex(md5)) as md5,source_id"
    with contextlib.closing(
        sqlite3.connect(
            (ROOT / "swarmholler.db").as_uri() + "?mode=ro&immutable=1", uri=True
        )
    ) as db:
        db.row_factory = sqlite3.Row
        end = monotonic() + 6
        db.set_progress_handler(lambda: monotonic() > end, 10000)
        if re.fullmatch("[a-fA-F0-9]{32}", q.strip()) and not (author or title):
            rows = db.execute(
                f"select {cols} from books where md5=? limit ? offset ?",
                (bytes.fromhex(q), limit, offset),
            )
        else:
            rows = db.execute(
                f"select {cols} from books where id in (select rowid from words where words match ? limit ? offset ?)",
                (expression, limit, offset),
            )
        hits = [dict(row) for row in rows]
        mapping = ROOT / "releases.db"
        if mapping.exists():
            db.execute(
                "attach database ? as m", (mapping.as_uri() + "?mode=ro&immutable=1",)
            )
            for hit in hits:
                found = db.execute(
                    "select name,btih from m.links join m.releases on releases.id=links.release where source_id=?",
                    (hit["source_id"],),
                ).fetchone()
                if found:
                    hit.update(dict(found))
        return hits
