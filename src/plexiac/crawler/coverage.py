"""How much of each library is searchable: item counts by subtitle state and source, and the items in a bucket."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

NO_SOURCE = "none"   # the key used for items with no subtitle source (sub_source is NULL)


def coverage(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Per library: `total` items still in Plex and `states`, a map sub_state -> {total, sources: {source: n}}.
    Every item is in exactly one state and one source, so the buckets add up to `total`."""
    out = []
    for lib in con.execute("SELECT id, title, kind, enabled, path_ok FROM library ORDER BY title").fetchall():
        states: dict[str, dict[str, Any]] = {}
        total = 0
        rows = con.execute("SELECT sub_state, sub_source, COUNT(*) FROM item WHERE library_id = ? AND gone = 0 "
                           "GROUP BY sub_state, sub_source", (lib["id"],))
        for state, source, n in rows:
            bucket = states.setdefault(state, {"total": 0, "sources": {}})
            bucket["total"] += n
            bucket["sources"][source or NO_SOURCE] = n
            total += n
        out.append({"library_id": lib["id"], "title": lib["title"], "kind": lib["kind"],
                    "enabled": bool(lib["enabled"]),
                    "path_ok": None if lib["path_ok"] is None else bool(lib["path_ok"]),
                    "total": total, "states": states})
    return out


def bucket_items(con: sqlite3.Connection, library_id: int, sub_state: str, source: str | None = None, *,
                 limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    """The items in one bucket, by title. `source` of None means any source, `NO_SOURCE` means no source."""
    sql = ("SELECT id, kind, title, show_title, season, episode, year, sub_detail FROM item "
           "WHERE library_id = ? AND gone = 0 AND sub_state = ?")
    args: list[Any] = [library_id, sub_state]
    if source == NO_SOURCE:
        sql += " AND sub_source IS NULL"
    elif source is not None:
        sql += " AND sub_source = ?"
        args.append(source)
    sql += " ORDER BY COALESCE(show_title, title), season, episode, title LIMIT ? OFFSET ?"
    args += [limit, offset]
    items = []
    for r in con.execute(sql, args):
        detail = json.loads(r["sub_detail"]) if r["sub_detail"] else {}
        items.append({"id": r["id"], "kind": r["kind"], "title": r["title"], "show_title": r["show_title"],
                      "season": r["season"], "episode": r["episode"], "year": r["year"],
                      "reason": detail.get("reason")})
    return items
