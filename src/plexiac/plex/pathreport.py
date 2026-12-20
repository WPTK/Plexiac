"""Can this machine read the files Plex reports? One known sample file per library, opened read-only.

The sample comes from the library's own indexed items (or, with none, its folder as Plex reports it); nothing a
client sends is ever used as a path, and no directory is listed.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from plexiac import settings
from plexiac.config import Config
from plexiac.plex.sync import SAMPLE_FILES, local_path


def _readable(path: Path | None, directory: bool) -> bool:
    if path is None:                    # outside the allowed folders: never opened
        return False
    try:
        if directory:
            return path.is_dir()
        with open(path, "rb") as f:     # read-only, one byte
            f.read(1)
        return True
    except OSError:
        return False


def report(con: sqlite3.Connection, cfg: Config) -> list[dict[str, Any]]:
    """Per library: {library_id, title, plex_path, mapped_path, readable}. Also records `library.path_ok`."""
    mappings = [(a, b) for a, b in settings.get(con, "path_mappings")]
    out = []
    for lib in con.execute("SELECT id, title, locations, path_ok FROM library ORDER BY title").fetchall():
        rows = con.execute("SELECT json_extract(media, '$.file') AS f FROM item WHERE library_id = ? AND gone = 0 "
                           "AND f IS NOT NULL ORDER BY id LIMIT ?", (lib["id"], SAMPLE_FILES)).fetchall()
        locations = json.loads(lib["locations"])
        samples, directory = [r["f"] for r in rows], False
        if not samples:
            samples, directory = locations[:SAMPLE_FILES], True
        chosen: tuple[str, Path | None] | None = None
        readable = False
        for plex_path in samples:
            local = local_path(cfg, mappings, plex_path, locations)
            if chosen is None:
                chosen = (plex_path, local)       # reported when none is readable: the first one tried
            if _readable(local, directory):
                chosen, readable = (plex_path, local), True
                break
        if lib["path_ok"] != int(readable):
            con.execute("UPDATE library SET path_ok = ? WHERE id = ?", (int(readable), lib["id"]))
        out.append({"library_id": lib["id"], "title": lib["title"],
                    "plex_path": chosen[0] if chosen else None,
                    "mapped_path": str(chosen[1]) if chosen and chosen[1] else None, "readable": readable})
    return out
