"""Refresh the library list from Plex, then sync every enabled library. Shared by the web app and the CLI."""
from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any

from plexiac.db import transaction

SyncLibrary = Callable[[sqlite3.Connection, Any, int], Awaitable[Any]]


def _plain(stats: Any) -> Any:
    return dataclasses.asdict(stats) if dataclasses.is_dataclass(stats) and not isinstance(stats, type) else stats


async def sync_libraries(con: sqlite3.Connection, client: Any, sync_library: SyncLibrary) -> dict[str, Any]:
    """Returns the sync statistics per library title. New libraries are enabled; existing choices are kept."""
    libraries = await client.libraries()
    with transaction(con):
        for lib in libraries:
            con.execute(
                "INSERT INTO library(plex_key, title, kind, locations) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(plex_key) DO UPDATE SET title = excluded.title, kind = excluded.kind, "
                "locations = excluded.locations",
                (lib["key"], lib["title"], lib["kind"], json.dumps(lib.get("locations", []))))
    stats = {}
    for row in con.execute("SELECT id, title FROM library WHERE enabled = 1 ORDER BY title").fetchall():
        stats[row["title"]] = _plain(await sync_library(con, client, row["id"]))
    return stats
