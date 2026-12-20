"""Helpers shared by the index tests: tiny libraries, items and cues built directly in the database."""
from __future__ import annotations

import json
import sqlite3

from plexiac.index import store
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.models import Cue

GAP_MS = 6000


def add_library(con: sqlite3.Connection, title: str = "Films", kind: str = "movie", enabled: int = 1) -> int:
    cur = con.execute("INSERT INTO library(plex_key, title, kind, enabled) VALUES (?, ?, ?, ?)",
                      (f"lib-{title}", title, kind, enabled))
    return cur.lastrowid


def add_item(con: sqlite3.Connection, library_id: int, title: str, **fields) -> int:
    """Insert an item row. `fields` are column values; `facets` may be a dict."""
    fields.setdefault("kind", "movie")
    fields["facets"] = json.dumps(fields.get("facets", {}))
    columns = ["rating_key", "library_id", "title", *fields]
    values = [f"rk-{title}-{fields.get('season')}-{fields.get('episode')}", library_id, title, *fields.values()]
    marks = ",".join("?" * len(columns))
    return con.execute(f"INSERT INTO item({','.join(columns)}) VALUES ({marks})", values).lastrowid


def say(*lines: str, step_ms: int = 2000, start_ms: int = 1000, pause_ms: dict[int, int] | None = None) -> list[Cue]:
    """Cues one after another, each lasting 1.5 s, `step_ms` apart. `pause_ms[i]` adds silence before line i."""
    cues, t = [], start_ms
    for i, text in enumerate(lines):
        t += (pause_ms or {}).get(i, 0)
        cues.append(Cue(seq=i, start_ms=t, end_ms=t + 1500, text=text))
        t += step_ms
    return cues


def index(con: sqlite3.Connection, engine: SqliteTextIndex, item_id: int, cues: list[Cue]) -> None:
    store.index_item(con, engine, item_id, cues, gap_ms=GAP_MS)
