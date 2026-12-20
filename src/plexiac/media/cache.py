"""Bounded disk cache for frames and renders. Rows in `cache_entry` describe files under one directory."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path


class Pins:
    """Pins taken for one request; `release()` lets them go (call it once the response has been sent)."""

    def __init__(self, cache: DiskCache):
        self._cache = cache
        self._keys: list[str] = []

    async def add(self, key: str) -> bool:
        if await asyncio.to_thread(self._cache.pin, key):
            self._keys.append(key)
            return True
        return False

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
        self._lock = threading.Lock()          # guards the pin table against evict and clear
        self._pins: dict[str, int] = {}        # key -> holders; a pinned entry is never evicted or cleared
        self.directory.mkdir(parents=True, exist_ok=True)

    def key(self, *parts) -> str:
        """sha256 of the JSON of `parts`; include the file fingerprint so a replaced file never serves stale bytes."""
        blob = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(blob.encode()).hexdigest()

    def _tick(self) -> int:
        """A strictly increasing microsecond clock, so entries touched in the same instant keep their order."""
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
            con.execute("UPDATE cache_entry SET last_used = ? WHERE key = ?", (self._tick(), key))
            return path
        finally:
            con.close()

    def put(self, key: str, kind: str, data: bytes | Path, suffix: str) -> Path:
        """Store bytes, or move the file at `data` into the cache. The final name appears only when complete."""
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

    def pin(self, key: str) -> bool:
        """Protect `key` from eviction. False (and nothing pinned) when the entry or its file is gone."""
        con = self._connect()
        try:
            with self._lock:
                row = con.execute("SELECT path FROM cache_entry WHERE key = ?", (key,)).fetchone()
                if row is None or not (self.directory / row["path"]).is_file():
                    return False
                self._pins[key] = self._pins.get(key, 0) + 1
                return True
        finally:
            con.close()

    def unpin(self, key: str) -> None:
        with self._lock:
            left = self._pins.get(key, 0) - 1
            if left > 0:
                self._pins[key] = left
            else:
                self._pins.pop(key, None)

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

    def evict(self, keep: str | None = None) -> int:
        """Delete least recently used entries until the total is under the cap. Returns how many were removed.

        `keep` protects the entry just written, so `put` never hands back a deleted file;
        shortcut: a single entry larger than the cap stays until the next write, when it can be evicted.
        """
        con = self._connect()
        removed = 0
        try:
            with self._lock:
                total = con.execute("SELECT COALESCE(SUM(bytes), 0) FROM cache_entry").fetchone()[0]
                for row in con.execute("SELECT key, path, bytes FROM cache_entry ORDER BY last_used ASC").fetchall():
                    if total <= self.cap_bytes:
                        break
                    if row["key"] == keep or row["key"] in self._pins:
                        continue
                    if not self._remove(row["path"]):
                        continue            # a file that cannot be deleted now (open on Windows) stays; try later
                    con.execute("DELETE FROM cache_entry WHERE key = ?", (row["key"],))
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
            with self._lock:
                for row in con.execute("SELECT key, path FROM cache_entry").fetchall():
                    if row["key"] in self._pins or not self._remove(row["path"]):
                        continue
                    con.execute("DELETE FROM cache_entry WHERE key = ?", (row["key"],))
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
