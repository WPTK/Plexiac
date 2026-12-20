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
from plexiac.plex.sync import SAMPLE_FILES, map_path


def _mapped(plex_path: str, mappings: list[tuple[str, str]], media_root: Path) -> Path:
    # shortcut: repeats sync._local; switch to the shared path helper once it lands from the M1 branch.
    path = map_path(plex_path, mappings) or Path(plex_path)
    return path if path.anchor else media_root / path


def _readable(path: Path, directory: bool) -> bool:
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
        samples, directory = [r["f"] for r in rows], False
        if not samples:
            samples, directory = json.loads(lib["locations"])[:SAMPLE_FILES], True
        chosen: tuple[str, Path] | None = None
        readable = False
        for plex_path in samples:
            local = _mapped(plex_path, mappings, cfg.media_root)
            if chosen is None:
                chosen = (plex_path, local)       # reported when none is readable: the first one tried
            if _readable(local, directory):
                chosen, readable = (plex_path, local), True
                break
        if lib["path_ok"] != int(readable):
            con.execute("UPDATE library SET path_ok = ? WHERE id = ?", (int(readable), lib["id"]))
        out.append({"library_id": lib["id"], "title": lib["title"],
                    "plex_path": chosen[0] if chosen else None,
                    "mapped_path": str(chosen[1]) if chosen else None, "readable": readable})
    return out
