"""How much of each library is searchable: item counts by subtitle state and source, and the items in a bucket."""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

from plexiac.subtitles.langs import canonical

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


def language_counts(con: sqlite3.Connection) -> dict[str, int]:
    """Titles per subtitle language in the libraries that are turned on: the language of the track that was chosen,
    or, for a title with none of the wanted ones, each language it has."""
    counts: Counter[str] = Counter()
    rows = con.execute("SELECT i.sub_detail FROM item i JOIN library l ON l.id = i.library_id "
                       "WHERE i.gone = 0 AND l.enabled = 1 AND i.sub_detail IS NOT NULL")
    for (raw,) in rows:
        detail = json.loads(raw)
        chosen = canonical((detail.get("track") or {}).get("language"))
        counts.update([chosen] if chosen else detail.get("languages") or [])
    return dict(counts)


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


# ==== The list a separate subtitle downloader can use ===================================================================
EXPORT_STATES = ("none", "bitmap", "captions", "foreign", "failed")
EXPORT_HEADER = ("file", "sidecar", "show", "title", "season", "episode")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _relative(path: Path, roots: list[str]) -> str:
    """`path` below the first root that holds it, with forward slashes. A path under no root gives only its file
    name, so a folder outside the media folder is never written into a list that may be shared."""
    for root in roots:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            continue
    return path.name


def sidecar_name(file: str, language: str) -> str:
    """The name a subtitle file next to `file` must have for Plex to serve it: the video's name, then the language code and `.srt`."""
    head, _, name = file.rpartition("/")
    stem = name.rpartition(".")[0] or name
    return f"{head}/{stem}.{language}.srt" if head else f"{stem}.{language}.srt"


def safe_cell(value: Any) -> Any:
    """A text cell that a spreadsheet would read as a formula gets a leading quote; numbers and blanks pass."""
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return "" if value is None else value


def export_chunk(con: sqlite3.Connection, cfg: Any, state: str, library_id: int | None, after: int,
                 limit: int = 500) -> tuple[list[tuple[Any, ...]], int, bool]:
    """Up to `limit` rows of the list for one state, in item order after id `after`: (rows, last id seen, more).
    Titles with no file are left out: a downloader cannot use them. All libraries means the ones turned on."""
    from plexiac import settings
    from plexiac.plex import sync
    mappings = [tuple(m) for m in settings.get(con, "path_mappings")]
    language = settings.get(con, "subtitle_languages")[0]
    roots = [str(r) for r in ([cfg.media_root] if getattr(cfg, "media_root", None) else [])] + [t for _, t in mappings]
    sql = ("SELECT i.id, i.title, i.show_title, i.season, i.episode, i.media FROM item i "
           "JOIN library l ON l.id = i.library_id WHERE i.gone = 0 AND i.sub_state = ? AND i.id > ?")
    args: list[Any] = [state, after]
    if library_id is None:
        sql += " AND l.enabled = 1"
    else:
        sql += " AND i.library_id = ?"
        args.append(library_id)
    sql += " ORDER BY i.id LIMIT ?"
    args.append(limit + 1)
    fetched = con.execute(sql, args).fetchall()
    more = len(fetched) > limit
    rows: list[tuple[Any, ...]] = []
    last = after
    for r in fetched[:limit]:
        last = r["id"]
        plex_path = json.loads(r["media"] or "{}").get("file")
        local = sync.local_path(cfg, mappings, plex_path) if plex_path else None
        if local is None:
            continue
        file = _relative(local, roots)
        rows.append(tuple(safe_cell(v) for v in (file, sidecar_name(file, language), r["show_title"], r["title"],
                                                  r["season"], r["episode"])))
    return rows, last, more
