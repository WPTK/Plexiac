"""The saved gallery: everything made. Files live under `<data>/saved/`. Past `saved_cap_mb` the oldest entries are
removed to make room for a new one."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from PIL import Image

from plexiac import db
from plexiac.config import Config
from plexiac.media import knobs, links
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


MAX_SHARE_BYTES = 100 * 1024 * 1024        # a file larger than this is not uploaded; it is read into memory whole


def usage(con: sqlite3.Connection) -> dict:
    """What the gallery holds and the cap in bytes: {bytes, entries, cap}. A piece counts its file and its thumbnail;
    a piece saved before thumbnails were counted has `thumb_bytes` 0, so an upgrade changes nothing already kept."""
    count, size = con.execute("SELECT COUNT(*), COALESCE(SUM(bytes + thumb_bytes), 0) FROM saved").fetchone()
    return {"bytes": size, "entries": count, "cap": int(knobs.get(con, "saved_cap_mb")) * 1024 * 1024}


def _row(row: sqlite3.Row) -> dict:
    entry = dict(row)
    entry["params"] = json.loads(entry["params"])
    return entry


def _remove_row(con: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    """Delete one saved row and, when it was linked, put its object on the deletion list. The one place a saved row
    is removed (inside the caller's transaction); returns the object key or None."""
    key = links.object_key(row["link_name"], EXTENSIONS[row["mime"]]) if row["link_name"] else None
    con.execute("DELETE FROM saved WHERE id = ?", (row["id"],))
    if key:
        con.execute("INSERT OR IGNORE INTO link_deletes(object_key, target) VALUES (?, ?)",
                    (key, row["link_target"] or ""))
    return key


def _make_room(con: sqlite3.Connection, size: int) -> list[sqlite3.Row]:
    """Delete the rows of the oldest entries until `size` more bytes fit under the cap; the rows are returned so the
    caller can remove their files once the transaction has committed. A linked entry's object name goes onto the
    deletion list in the same transaction (see `_remove_row`). `save` only asks for what fits under the cap on its own
    (a file larger than the whole cap is refused, and a thumbnail that would not fit with its file is dropped), so
    removing every entry always makes room."""
    used = usage(con)
    over = used["bytes"] + size - used["cap"]
    victims: list[sqlite3.Row] = []
    if over <= 0:
        return victims
    for row in con.execute("SELECT id, path, thumb_path, bytes, thumb_bytes, link_name, link_target, mime FROM saved ORDER BY id ASC").fetchall():
        victims.append(row)
        over -= row["bytes"] + row["thumb_bytes"]
        if over <= 0:
            break
    for row in victims:
        _remove_row(con, row)
    return victims


def find_same(con: sqlite3.Connection, *, kind: str, item_id: int | None, params: dict) -> dict | None:
    """The entry already holding exactly this piece (same kind, item and params), newest first, or None."""
    row = con.execute("SELECT * FROM saved WHERE kind = ? AND item_id IS ? AND params = ? ORDER BY id DESC LIMIT 1",
                      (kind, item_id, json.dumps(params))).fetchone()
    return _row(row) if row else None


def supersede(con: sqlite3.Connection, item_id: int) -> None:
    """The picture of this title has changed (its black-bar answer): what is saved stays, but no later save is answered
    with it. The mark is an extra key in `params`, which nothing that opens an entry reads."""
    con.execute("UPDATE saved SET params = json_set(params, '$.superseded', 1) WHERE item_id = ?", (item_id,))


def save(con: sqlite3.Connection, cfg: Config, *, kind: str, title: str, item_id: int | None, params: dict,
         data: bytes | Path, mime: str, thumb: bytes | Path | None = None, reuse: bool = False,
         outdated: Callable[[], bool] | None = None) -> int:
    """Store a result and its thumbnail; returns the new id. When the gallery would pass its cap
    the oldest entries are removed first (rows and files), never the one being written. A single file larger than the
    whole cap is refused with a ValueError before anything is removed; a file that fits alone but not with its
    thumbnail is saved without the thumbnail, so one save never empties the gallery and still ends over the cap. With `reuse`, an entry already holding the same
    piece (see `find_same`) is returned instead of a copy; the check runs inside the write transaction, so two
    identical saves arriving together store one. `outdated` is asked inside the same transaction: True means the picture
    changed while this one was made, so it is stored marked (see `supersede`) and nothing older is reused for it.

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
        thumb_bytes = pending_thumb.stat().st_size if has_thumb else 0
        if has_thumb and size + thumb_bytes > cap:      # the page draws a piece with no thumbnail as its description
            pending_thumb.unlink(missing_ok=True)
            has_thumb, thumb_bytes = False, 0
        with db.transaction(con):
            if outdated is not None and outdated():
                params, reuse = {**params, "superseded": 1}, False
            if reuse and (same := find_same(con, kind=kind, item_id=item_id, params=params)) is not None:
                pending.unlink(missing_ok=True)
                pending_thumb.unlink(missing_ok=True)
                return same["id"]
            pruned = _make_room(con, size + thumb_bytes)
            saved_id = con.execute(
                "INSERT INTO saved(kind, item_id, title, params, path, mime, bytes, thumb_bytes, created_at) "
                "VALUES (?, ?, ?, ?, '', ?, ?, ?, ?)",
                (kind, item_id, title, json.dumps(params), mime, size, thumb_bytes, int(time.time()))).lastrowid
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
    return saved_id  # pyright: ignore[reportReturnType] - set by the INSERT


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


def delete(con: sqlite3.Connection, cfg: Config, saved_id: int, *, transport=None, flush: bool = False) -> bool:
    """Remove the row and both files, and end its share link. False when there was no such entry.

    `_remove_row` is the only place a saved row is removed, for the user and for pruning alike. A link ends with its piece:
    the object's name goes onto a list in the same transaction as the row. By default that is all: no network call is
    made, so no caller can be slowed by a bucket that does not answer, and the list is worked through at start and by
    the next flush. A caller that wants the object gone at once schedules `links.flush_deletes` in the background
    (the API does), or passes `flush=True` where waiting is acceptable (tests, scripts). A delete the bucket does not
    accept stays on the list. The list keeps an object while links are off, and while the settings name another
    endpoint or bucket, and works through it once they match it again."""
    row = con.execute("SELECT id, path, thumb_path, link_name, link_target, mime FROM saved WHERE id = ?",
                      (saved_id,)).fetchone()
    if row is None:
        return False
    for rel in (row["path"], row["thumb_path"]):
        if rel:
            _inside(cfg, rel).unlink(missing_ok=True)
    with db.transaction(con):
        key = _remove_row(con, row)
    if key and flush:
        links.flush_deletes(con, first=key, transport=transport)
    return True


def link(con: sqlite3.Connection, cfg: Config, saved_id: int, *, transport=None) -> str:
    """The share link of a saved piece, made the first time it is asked for.

    The first call draws a name, uploads the file, and only then stores the name; a failed upload stores nothing.
    Later calls return the same address and upload nothing. Raises KeyError (no such piece), links.LinksOff (the
    settings are not filled in) or links.LinkFailed (the bucket did not take the file)."""
    links_cfg = links.load(con)
    entry, path = get(con, cfg, saved_id)                  # KeyError first: an unknown id is a 404 even with links off
    if links_cfg is None:
        raise links.LinksOff("Links are not set up.")
    ext = EXTENSIONS[entry["mime"]]
    if entry["link_name"] and entry["link_target"] == links.target(links_cfg):
        return links.public_link(links_cfg, entry["link_name"], ext)
    # the stored link does not match the settings (another bucket or address): a new object is uploaded under a new
    # name, and the old one goes on the deletion list below, in the same transaction as the new name.
    try:
        if path.stat().st_size > MAX_SHARE_BYTES:
            raise links.LinkFailed("The file is too large to share.")
        data = path.read_bytes()
    except OSError:
        raise links.LinkFailed("The saved file is missing.") from None
    name = links.new_name()
    while con.execute("SELECT 1 FROM saved WHERE lower(link_name) = ?", (name.lower(),)).fetchone():
        name = links.new_name()                            # a name already in use is never overwritten
    key = links.object_key(name, ext)
    # The key goes on the deletion list, committed, before the file leaves the machine; the transaction that stores the
    # name takes it off again. Whatever fails in between (the upload, the database, a killed process) leaves the
    # object on the list, and the next flush deletes it (a 404 for an object that never arrived clears the entry).
    # The key is "in flight" until the name is stored, so a flush running meanwhile leaves it alone. That is kept in
    # memory, not in the table: a restart ends every upload, so nothing in flight can outlive the process.
    with links.in_flight(key):
        with db.transaction(con):
            con.execute("INSERT OR IGNORE INTO link_deletes(object_key, target, queued_at) VALUES (?, ?, ?)",
                        (key, links.target(links_cfg), time.time()))
        links.upload(links_cfg, key, data, entry["mime"], transport=transport)
        with db.transaction(con):
            current = con.execute("SELECT link_name, link_target FROM saved WHERE id = ?", (saved_id,)).fetchone()
            if current is not None and (not current["link_name"] or current["link_target"] != links.target(links_cfg)):
                if current["link_name"]:                       # the object the old name pointed to is still public
                    con.execute("INSERT OR IGNORE INTO link_deletes(object_key, target) VALUES (?, ?)",
                                (links.object_key(current["link_name"], ext), current["link_target"] or ""))
                con.execute("UPDATE saved SET link_name = ?, link_target = ? WHERE id = ?",
                            (name, links.target(links_cfg), saved_id))
                con.execute("DELETE FROM link_deletes WHERE object_key = ?", (key,))
                return links.public_link(links_cfg, name, ext)
            # someone else won, or the piece was removed: the entry made above stays and the object is deleted below
    links.flush_deletes(con, first=key, transport=transport)
    if current is None:
        raise KeyError(saved_id)
    return links.public_link(links_cfg, current["link_name"], ext)
