"""The saved gallery: things the user chose to keep. Files live under `<data>/saved/` and are never evicted."""
from __future__ import annotations

import io
import json
import shutil
import sqlite3
import time
from pathlib import Path

from PIL import Image

from plexiac import db
from plexiac.config import Config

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
    """Write a small JPEG of the first frame. False when Pillow cannot read the file (an MP4)."""
    try:
        with Image.open(io.BytesIO(source) if isinstance(source, bytes) else source) as img:
            img.seek(0)
            thumb = img.convert("RGB")
    except OSError:
        return False
    thumb.thumbnail(THUMB_SIZE, Image.Resampling.LANCZOS)
    thumb.save(target, "JPEG", quality=80)
    return True


def _row(row: sqlite3.Row) -> dict:
    entry = dict(row)
    entry["params"] = json.loads(entry["params"])
    return entry


def save(con: sqlite3.Connection, cfg: Config, *, kind: str, title: str, item_id: int | None, params: dict,
         data: bytes | Path, mime: str, thumb: bytes | Path | None = None) -> int:
    """Store a result and its thumbnail; returns the new id.

    Pillow cannot read an MP4, so a clip passes `thumb` (a poster frame, bytes or a file); without it an MP4 gets
    no thumbnail. For image types `thumb` is optional: the first frame of the saved file is used by default.
    """
    ext = EXTENSIONS.get(mime)
    if ext is None:
        raise ValueError(f"unsupported mime type: {mime}")
    cfg.saved_dir.mkdir(parents=True, exist_ok=True)
    with db.transaction(con):
        saved_id = con.execute(
            "INSERT INTO saved(kind, item_id, title, params, path, mime, bytes, created_at) "
            "VALUES (?, ?, ?, ?, '', ?, 0, ?)",
            (kind, item_id, title, json.dumps(params), mime, int(time.time()))).lastrowid
        name = f"{saved_id}.{ext}"
        target = cfg.saved_dir / name
        try:
            if isinstance(data, bytes):
                target.write_bytes(data)
            else:
                shutil.copyfile(data, target)
            thumb_name = f"{saved_id}.thumb.jpg"
            thumb = thumb_name if _thumbnail(target if thumb is None else thumb, cfg.saved_dir / thumb_name) else None
        except BaseException:
            target.unlink(missing_ok=True)
            (cfg.saved_dir / f"{saved_id}.thumb.jpg").unlink(missing_ok=True)
            raise
        con.execute("UPDATE saved SET path = ?, thumb_path = ?, bytes = ? WHERE id = ?",
                    (name, thumb, target.stat().st_size, saved_id))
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
