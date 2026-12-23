"""Bounded disk cache for frames and renders. Rows in `cache_entry` describe files under one directory."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger(__name__)


class Pins:
    """Pins taken for one request; `release()` lets them go (call it once the response has been sent).

    The order that cannot lose a race: `reserve` every key the request will use BEFORE it looks the render up or
    produces it (memory only, so nothing is awaited and a cancellation leaves nothing half done), then run the
    work, then `confirm`. A reserved key is skipped by eviction from the moment its entry is stored. On any failure
    or cancellation the caller `undo`es the reservation.
    """

    def __init__(self, cache: DiskCache):
        self._cache = cache
        self._keys: list[str] = []

    def reserve(self, key: str) -> None:
        self._cache.reserve(key)
        self._keys.append(key)

    def undo(self, key: str) -> None:
        self._keys.remove(key)
        self._cache.unpin(key)

    async def confirm(self, key: str) -> bool:
        """Whether the reserved entry and its file exist (the check runs in a thread)."""
        return await asyncio.to_thread(self._cache.confirm, key)

    async def add(self, key: str) -> bool:
        """Pin an entry that already exists: reserve, then confirm; nothing stays pinned when it is gone."""
        if not self._cache.pin_reserved(key):
            return False
        self._keys.append(key)
        try:
            ok = await self.confirm(key)
        except BaseException:
            self.undo(key)
            raise
        if not ok:
            self.undo(key)
        return ok

    def release(self) -> None:
        keys, self._keys = self._keys, []
        for key in keys:
            self._cache.unpin(key)


class DiskCache:
    def __init__(self, con_factory: Callable[[], sqlite3.Connection], directory: Path, cap_bytes: int):
        self._connect = con_factory
        self.directory = Path(directory)
        self.cap_bytes = cap_bytes
        self._last_tick = 0
        self._tick_lock = threading.Lock()
        # The pin table and its marks. Memory only: this lock is never held across file or SQLite work.
        self._cond = threading.Condition()
        self._pins: dict[str, int] = {}        # key -> holders; a pinned entry is never evicted or cleared
        self._removing: set[str] = set()       # keys whose file is being deleted: a pin of them fails
        self._writing: dict[str, int] = {}     # keys a `put` is replacing: eviction leaves them alone
        self._sweep: threading.Thread | None = None
        self._sweeps = 0
        self.directory.mkdir(parents=True, exist_ok=True)

    def key(self, *parts) -> str:
        """sha256 of the JSON of `parts`; include the file fingerprint so a replaced file never serves stale bytes."""
        blob = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(blob.encode()).hexdigest()

    def _tick(self) -> int:
        """A strictly increasing microsecond clock, so entries touched in the same instant keep their order."""
        with self._tick_lock:
            self._last_tick = max(self._last_tick + 1, time.time_ns() // 1000)
            return self._last_tick

    def get(self, key: str) -> Path | None:
        """The cached file, marked as just used. A row whose file has vanished is dropped."""
        con = self._connect()
        try:
            row = con.execute("SELECT path FROM cache_entry WHERE key = ?", (key,)).fetchone()
            if row is None:
                return None
            path = self.directory / row["path"]
            if not path.is_file():
                con.execute("DELETE FROM cache_entry WHERE key = ?", (key,))
                return None
            # A hit only when this touch matched the row: one that eviction has just taken is gone, and its file with it.
            touched = con.execute("UPDATE cache_entry SET last_used = ? WHERE key = ? AND path = ?",
                                  (self._tick(), key, row["path"])).rowcount
            return path if touched == 1 else None
        finally:
            con.close()

    def put(self, key: str, kind: str, data: bytes | Path, suffix: str) -> Path:
        """Store bytes, or move the file at `data` into the cache. The final name appears only when complete."""
        with self._cond:                        # wait out a deletion of this key, then keep eviction away from it
            while key in self._removing:
                self._cond.wait()
            self._writing[key] = self._writing.get(key, 0) + 1
        try:
            return self._put(key, kind, data, suffix)
        finally:
            with self._cond:
                if self._writing[key] <= 1:
                    del self._writing[key]
                else:
                    self._writing[key] -= 1

    def _put(self, key: str, kind: str, data: bytes | Path, suffix: str) -> Path:
        relative = Path(key[:2]) / (key + suffix)
        dest = self.directory / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        temp = dest.with_name(f".tmp-{uuid.uuid4().hex}")
        try:
            if isinstance(data, bytes):
                temp.write_bytes(data)
            else:
                shutil.move(data, temp)
            size = temp.stat().st_size
            os.replace(temp, dest)
        finally:
            temp.unlink(missing_ok=True)
        now = self._tick()
        con = self._connect()
        try:
            old = con.execute("SELECT path FROM cache_entry WHERE key = ?", (key,)).fetchone()
            con.execute("INSERT INTO cache_entry(key, path, kind, bytes, created_at, last_used) VALUES (?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET path = excluded.path, kind = excluded.kind, "
                        "bytes = excluded.bytes, last_used = excluded.last_used",
                        (key, relative.as_posix(), kind, size, int(time.time()), now))
        finally:
            con.close()
        if old is not None and old["path"] != relative.as_posix():
            self._remove(old["path"])
        if self.usage()["bytes"] > self.cap_bytes:
            self.evict(keep=key)
        return dest

    def reserve(self, key: str) -> None:
        """Count a pin on `key` at once, in memory only (safe on the event loop), whether or not the entry exists yet.
        Eviction skips the key from now on, including from the moment a `put` stores it. A key whose file is being
        deleted right now is fine: eviction may still own it (its row may not be deleted yet), but `get` reports a
        hit only when its own touch matched the row, so the caller renders it again, and `put` waits for the
        deletion to finish. Pair with `unpin`."""
        with self._cond:
            self._pins[key] = self._pins.get(key, 0) + 1

    def pin_reserved(self, key: str) -> bool:
        """`reserve` for an entry that should exist already: False (nothing counted) while its file is being deleted."""
        with self._cond:
            if key in self._removing:
                return False
            self._pins[key] = self._pins.get(key, 0) + 1
            return True

    def confirm(self, key: str) -> bool:
        """Whether the entry and its file exist. Blocking (SQLite): run in a thread. Call it after the pin is counted."""
        con = self._connect()
        try:
            row = con.execute("SELECT path FROM cache_entry WHERE key = ?", (key,)).fetchone()
        finally:
            con.close()
        return row is not None and (self.directory / row["path"]).is_file()

    def pin(self, key: str) -> bool:
        """Protect `key` from eviction. False (and nothing pinned) when the entry or its file is gone."""
        if not self.pin_reserved(key):
            return False
        try:
            ok = self.confirm(key)
        except BaseException:
            self.unpin(key)
            raise
        if not ok:
            self.unpin(key)
        return ok

    def unpin(self, key: str) -> None:
        """Let one pin go. Memory only. When the last pin of the cache goes and the cache is over its cap, one
        eviction pass is started in the background (entries kept while pinned may have pushed it over)."""
        with self._cond:
            left = self._pins.get(key, 0) - 1
            if left > 0:
                self._pins[key] = left
                return
            self._pins.pop(key, None)
            if self._pins or (self._sweep is not None and self._sweep.is_alive()):
                return
            self._sweeps += 1
            self._sweep = threading.Thread(target=self._sweep_if_over, name="cache-sweep", daemon=True)
            self._sweep.start()

    def stats(self) -> dict:
        """Counters for tests and the admin page: sweeps started so far."""
        return {"sweeps": self._sweeps}

    def _sweep_if_over(self) -> None:
        try:
            if self.usage()["bytes"] > self.cap_bytes:
                self.evict()
        except Exception:                       # a sweep is best effort; the next put or unpin tries again
            log.warning("cache sweep failed", exc_info=True)

    @contextmanager
    def pinned(self, *keys: str) -> Iterator[None]:
        """`with cache.pinned(key):` keeps the entries on disk inside the block. KeyError when one is gone."""
        done: list[str] = []
        try:
            for key in keys:
                if not self.pin(key):
                    raise KeyError(key)
                done.append(key)
            yield
        finally:
            for key in done:
                self.unpin(key)

    def holder(self) -> Pins:
        """A set of pins to release together, e.g. when a response has been sent."""
        return Pins(self)

    def _claim(self, key: str) -> bool:
        """Mark `key` as being deleted, unless it is pinned, being written or already claimed."""
        with self._cond:
            if key in self._pins or key in self._writing or key in self._removing:
                return False
            self._removing.add(key)
            return True

    def _release_claim(self, key: str) -> None:
        with self._cond:
            self._removing.discard(key)
            self._cond.notify_all()

    def _delete_if_unchanged(self, con: sqlite3.Connection, row: sqlite3.Row) -> bool:
        """Delete one chosen entry, if it is still the same one. The row goes first, and only when its tick and path
        are what was chosen, so an entry `put` has replaced since is left alone; then the file."""
        if not self._claim(row["key"]):
            return False
        try:
            gone = con.execute("DELETE FROM cache_entry WHERE key = ? AND last_used = ? AND path = ?",
                               (row["key"], row["last_used"], row["path"])).rowcount
            if gone != 1:
                return False
            if not self._remove(row["path"]):   # a file that cannot be deleted now (open on Windows) keeps its row
                con.execute("INSERT OR IGNORE INTO cache_entry(key, path, kind, bytes, created_at, last_used) "
                            "VALUES (?, ?, ?, ?, ?, ?)", tuple(row[c] for c in
                                                               ("key", "path", "kind", "bytes", "created_at", "last_used")))
                return False
            return True
        finally:
            self._release_claim(row["key"])

    def evict(self, keep: str | None = None) -> int:
        """Delete least recently used entries until the total is under the cap. Returns how many were removed.

        `keep` protects the entry just written, so `put` never hands back a deleted file;
        shortcut: a single entry larger than the cap stays until the next write, when it can be evicted.
        The pin lock is held only to claim one entry at a time, never across file or database work.
        """
        con = self._connect()
        removed = 0
        try:
            total = con.execute("SELECT COALESCE(SUM(bytes), 0) FROM cache_entry").fetchone()[0]
            for row in con.execute("SELECT * FROM cache_entry ORDER BY last_used ASC").fetchall():
                if total <= self.cap_bytes:
                    break
                if row["key"] == keep:
                    continue
                if self._delete_if_unchanged(con, row):
                    total -= row["bytes"]
                    removed += 1
        finally:
            con.close()
        return removed

    def _remove(self, relative: str) -> bool:
        try:
            (self.directory / relative).unlink(missing_ok=True)
            return True
        except OSError:
            return False

    def usage(self) -> dict:
        con = self._connect()
        try:
            count, size = con.execute("SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM cache_entry").fetchone()
        finally:
            con.close()
        return {"bytes": size, "entries": count, "cap": self.cap_bytes}

    def clear(self) -> int:
        """Delete every cached file and row. Returns how many entries were removed; saved items are elsewhere."""
        con = self._connect()
        removed = 0
        try:
            for row in con.execute("SELECT * FROM cache_entry").fetchall():
                if self._delete_if_unchanged(con, row):
                    removed += 1
        finally:
            con.close()
        return removed

    def entries(self, limit: int = 200) -> list[dict]:
        """The most recently used entries, newest first, without file names."""
        con = self._connect()
        try:
            rows = con.execute("SELECT key, kind, bytes, created_at, last_used FROM cache_entry "
                               "ORDER BY last_used DESC LIMIT ?", (limit,)).fetchall()
        finally:
            con.close()
        return [dict(r) for r in rows]

    def reconcile(self) -> None:
        """At startup: drop rows whose file is gone and delete files (and leftover temp files) that have no row."""
        con = self._connect()
        try:
            known: set[str] = set()
            for row in con.execute("SELECT key, path FROM cache_entry").fetchall():
                if (self.directory / row["path"]).is_file():
                    known.add(row["path"])
                else:
                    con.execute("DELETE FROM cache_entry WHERE key = ?", (row["key"],))
        finally:
            con.close()
        for path in self.directory.rglob("*"):
            if path.is_file() and path.relative_to(self.directory).as_posix() not in known:
                path.unlink(missing_ok=True)
