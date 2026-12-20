"""The saved gallery: everything made. Files live under `<data>/saved/`. Past `saved_cap_mb` the oldest entries are
removed to make room for a new one."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import uuid
from pathlib import Path

from PIL import Image

from plexiac import db
from plexiac.config import Config
from plexiac.media import knobs
from plexiac.media.imagesafe import load_rgb

EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif", "video/mp4": "mp4"}
THUMB_SIZE = (320, 320)


def _inside(cfg: Config, rel: str) -> Path:
    """Resolve a stored relative path, refusing anything that leaves the saved directory."""
    root = cfg.saved_dir.resolve()
    path = (root / rel).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"path outside the saved directory: {rel}")
    return path


def _thumbnail(source: bytes | Path, target: Path) -> bool:
    """Write a small JPEG of the first frame. False when Pillow cannot read the file (an MP4) or it is too large."""
    try:
        thumb = load_rgb(source, fit=THUMB_SIZE)
    except (OSError, ValueError, Image.DecompressionBombError):
        return False
    thumb.save(target, "JPEG", quality=80)
    return True


def usage(con: sqlite3.Connection) -> dict:
    """What the gallery holds and the cap in bytes: {bytes, entries, cap}."""
    count, size = con.execute("SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM saved").fetchone()
    return {"bytes": size, "entries": count, "cap": int(knobs.get(con, "saved_cap_mb")) * 1024 * 1024}


def _row(row: sqlite3.Row) -> dict:
    entry = dict(row)
    entry["params"] = json.loads(entry["params"])
    return entry


def _make_room(con: sqlite3.Connection, size: int) -> list[sqlite3.Row]:
    """Delete the rows of the oldest entries until `size` more bytes fit under the cap; the rows are returned so the
    caller can remove their files once the transaction has committed. `save` has already refused a file larger than the
    whole cap, so removing every entry always makes room."""
    used = usage(con)
    over = used["bytes"] + size - used["cap"]
    victims: list[sqlite3.Row] = []
    if over <= 0:
        return victims
    for row in con.execute("SELECT id, path, thumb_path, bytes FROM saved ORDER BY id ASC").fetchall():
        victims.append(row)
        over -= row["bytes"]
        if over <= 0:
            break
    for row in victims:
        con.execute("DELETE FROM saved WHERE id = ?", (row["id"],))
    return victims


def find_same(con: sqlite3.Connection, *, kind: str, item_id: int | None, params: dict) -> dict | None:
    """The entry already holding exactly this piece (same kind, item and params), newest first, or None."""
    row = con.execute("SELECT * FROM saved WHERE kind = ? AND item_id IS ? AND params = ? ORDER BY id DESC LIMIT 1",
                      (kind, item_id, json.dumps(params))).fetchone()
    return _row(row) if row else None


def save(con: sqlite3.Connection, cfg: Config, *, kind: str, title: str, item_id: int | None, params: dict,
         data: bytes | Path, mime: str, thumb: bytes | Path | None = None, reuse: bool = False) -> int:
    """Store a result and its thumbnail; returns the new id. When the gallery would pass its cap
    the oldest entries are removed first (rows and files), never the one being written. A single file larger than the
    whole cap is refused with a ValueError before anything is removed. With `reuse`, an entry already holding the same
    piece (see `find_same`) is returned instead of a copy; the check runs inside the write transaction, so two
    identical saves arriving together store one.

    Pillow cannot read an MP4, so a clip passes `thumb` (a poster frame, bytes or a file); without it an MP4 gets
    no thumbnail. For image types `thumb` is optional: the first frame of the saved file is used by default.

    The copy and the thumbnail are done before the write transaction opens, under temporary names; the
    transaction holds only the row insert and the renames, so a slow disk never holds the database's writer.
    """
    ext = EXTENSIONS.get(mime)
    if ext is None:
        raise ValueError(f"unsupported mime type: {mime}")
    size = len(data) if isinstance(data, bytes) else data.stat().st_size
    cap = usage(con)["cap"]
    if size > cap:
        raise ValueError(f"This file is larger than the saved limit of {cap // (1024 * 1024)} MB.")
    cfg.saved_dir.mkdir(parents=True, exist_ok=True)
    tag = uuid.uuid4().hex
    pending, pending_thumb = cfg.saved_dir / f".pending-{tag}.{ext}", cfg.saved_dir / f".pending-{tag}.thumb.jpg"
    final: list[Path] = []
    pruned: list[sqlite3.Row] = []
    try:
        if isinstance(data, bytes):
            pending.write_bytes(data)
        else:
            shutil.copyfile(data, pending)
        has_thumb = _thumbnail(data if thumb is None else thumb, pending_thumb)
        with db.transaction(con):
            if reuse and (same := find_same(con, kind=kind, item_id=item_id, params=params)) is not None:
                pending.unlink(missing_ok=True)
                pending_thumb.unlink(missing_ok=True)
                return same["id"]
            pruned = _make_room(con, size)
            saved_id = con.execute(
                "INSERT INTO saved(kind, item_id, title, params, path, mime, bytes, created_at) "
                "VALUES (?, ?, ?, ?, '', ?, ?, ?)",
                (kind, item_id, title, json.dumps(params), mime, size, int(time.time()))).lastrowid
            name, thumb_name = f"{saved_id}.{ext}", f"{saved_id}.thumb.jpg"
            final.append(cfg.saved_dir / name)
            os.replace(pending, final[-1])
            if has_thumb:
                final.append(cfg.saved_dir / thumb_name)
                os.replace(pending_thumb, final[-1])
            con.execute("UPDATE saved SET path = ?, thumb_path = ? WHERE id = ?",
                        (name, thumb_name if has_thumb else None, saved_id))
    except BaseException:
        for path in (pending, pending_thumb, *final):
            path.unlink(missing_ok=True)
        raise
    for row in pruned:                    # the rows are gone for good; now their files
        for rel in (row["path"], row["thumb_path"]):
            # A row number freed by the removal can be reused by the new entry, and then both own one file name:
            # the new file already replaced the old one, so it must not be unlinked.
            if rel and _inside(cfg, rel) not in final:
                _inside(cfg, rel).unlink(missing_ok=True)
    return saved_id


def listing(con: sqlite3.Connection, *, limit: int = 60, before_id: int | None = None) -> list[dict]:
    """Newest first; pass the last id as `before_id` for the next page."""
    rows = con.execute("SELECT * FROM saved WHERE (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?",
                       (before_id, before_id, limit)).fetchall()
    return [_row(r) for r in rows]


def get(con: sqlite3.Connection, cfg: Config, saved_id: int) -> tuple[dict, Path]:
    """The entry and the path of its file. Raises KeyError when there is no such entry."""
    row = con.execute("SELECT * FROM saved WHERE id = ?", (saved_id,)).fetchone()
    if row is None:
        raise KeyError(saved_id)
    return _row(row), _inside(cfg, row["path"])


def thumb(con: sqlite3.Connection, cfg: Config, saved_id: int) -> Path | None:
    """The thumbnail file of an entry, or None when it has none. Raises KeyError when there is no such entry."""
    row = con.execute("SELECT thumb_path FROM saved WHERE id = ?", (saved_id,)).fetchone()
    if row is None:
        raise KeyError(saved_id)
    return _inside(cfg, row["thumb_path"]) if row["thumb_path"] else None


def delete(con: sqlite3.Connection, cfg: Config, saved_id: int) -> bool:
    """Remove the row and both files. False when there was no such entry."""
    row = con.execute("SELECT path, thumb_path FROM saved WHERE id = ?", (saved_id,)).fetchone()
    if row is None:
        return False
    for rel in (row["path"], row["thumb_path"]):
        if rel:
            _inside(cfg, rel).unlink(missing_ok=True)
    con.execute("DELETE FROM saved WHERE id = ?", (saved_id,))
    return True
