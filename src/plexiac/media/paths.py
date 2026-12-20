"""Item -> local media file, in one place. Everything that opens a media file gets its path from here.

The path comes from the item's `media` JSON (key `file`, as `plex/sync.py` stores it), is translated with the
configured path mappings and must stay inside the media root or a mapped local folder.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

from plexiac import settings
from plexiac.config import Config
from plexiac.plex import sync


class MediaMissing(FileNotFoundError):
    """The item has no file, or the file cannot be found from here."""


class MediaOutsideRoots(ValueError):
    """The path leaves the allowed folders or tries to climb out of them."""


def _local_fallback(cfg: Config, mappings: list[tuple[str, str]], plex_path: str) -> Path:
    # shortcut: this stands in for plex.sync.local_path until it exists; switch to it then and delete this.
    if ".." in re.split(r"[\\/]", plex_path):
        raise MediaOutsideRoots("the path climbs out of its folder")
    path = sync.map_path(plex_path, mappings) or Path(plex_path)
    if not path.anchor:
        path = cfg.media_root / path
    resolved = path.resolve()
    roots = [cfg.media_root.resolve(), *(Path(local).resolve() for _, local in mappings)]
    if not any(resolved.is_relative_to(root) for root in roots):
        raise MediaOutsideRoots("the path is outside the media folders")
    return resolved


def resolve_row(cfg: Config, mappings: list[tuple[str, str]], row: sqlite3.Row) -> Path:
    """The readable local file for an item row. Raises MediaMissing or MediaOutsideRoots; never returns None."""
    plex_path = json.loads(row["media"] or "{}").get("file")
    if not plex_path:
        raise MediaMissing("the item has no media file")
    path = _local_fallback(cfg, mappings, plex_path)
    if not path.is_file():
        raise MediaMissing("the media file cannot be found")
    return path


def resolve(cfg: Config, con: sqlite3.Connection, item_id: int) -> Path:
    """The local file of one item. Raises KeyError for an unknown item."""
    row = con.execute("SELECT media FROM item WHERE id = ? AND gone = 0", (item_id,)).fetchone()
    if row is None:
        raise KeyError(item_id)
    return resolve_row(cfg, [tuple(m) for m in settings.get(con, "path_mappings")], row)


def resolver(cfg: Config, connect: Callable[[], sqlite3.Connection]) -> Callable[[sqlite3.Row], Path]:
    """The `MediaContext.resolve_path` callable: reads the mappings fresh on a short connection each call."""
    def resolve_path(row: sqlite3.Row) -> Path:
        con = connect()
        try:
            mappings = [tuple(m) for m in settings.get(con, "path_mappings")]
        finally:
            con.close()
        return resolve_row(cfg, mappings, row)
    return resolve_path
