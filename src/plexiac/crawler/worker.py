"""The background indexer: claims jobs, fetches or extracts subtitles, indexes each item in its own transaction.

The other modules (subtitles, index, plex) are taken through `Deps` so this file can be tested with fakes and
imports nothing heavy until a real crawler is built.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from plexiac import settings
from plexiac.config import Config
from plexiac.crawler.throttle import Decision, ThrottleSettings, decide
from plexiac.db import connect, transaction

log = logging.getLogger(__name__)

MAX_RETRIES = 2              # a failed job is tried again twice, then marked failed
VOCAB_EVERY = 200            # refresh the typo vocabulary after this many newly indexed items
RATE_WINDOW_S = 300
EXTRACT_TIMEOUT_S = 1800.0
LANES = ("api", "embedded")


class PlexNotConfigured(RuntimeError):
    pass


@dataclass
class Deps:
    """The functions this module needs from the other modules, with the contract's signatures."""
    parse: Callable[..., list]
    extract_embedded: Callable[..., Awaitable[bytes]]
    index_item: Callable[..., None]
    refresh_vocab: Callable[..., int]
    engine_factory: Callable[[sqlite3.Connection], Any]
    map_path: Callable[[str, list], Path | None]

    @classmethod
    def default(cls) -> Deps:
        from plexiac.index.sqlite_engine import SqliteTextIndex
        from plexiac.index.store import index_item, refresh_vocab
        from plexiac.plex.sync import map_path
        from plexiac.subtitles.extract import extract_embedded
        from plexiac.subtitles.parse import parse
        return cls(parse, extract_embedded, index_item, refresh_vocab, SqliteTextIndex, map_path)


def default_client_factory(cfg: Config, con_factory: Callable[[], sqlite3.Connection]) -> Callable[[], Any]:
    """Builds PlexClient from the configured address and token, with this install's own client identifier."""
    def make() -> Any:
        if not (cfg.plex_url and cfg.plex_token):
            raise PlexNotConfigured("Plex is not set up yet.")
        from plexiac.plex.client import PlexClient
        con = con_factory()
        try:
            row = con.execute("SELECT value FROM meta WHERE key = 'client_id'").fetchone()
            if row is None:
                client_id = str(uuid.uuid4())
                con.execute("INSERT INTO meta(key, value) VALUES ('client_id', ?)", (client_id,))
            else:
                client_id = row[0]
        finally:
            con.close()
        return PlexClient(cfg.plex_url, cfg.plex_token, client_id)
    return make


class Crawler:
    def __init__(self, cfg: Config, con_factory: Callable[[], sqlite3.Connection], client_factory: Callable[[], Any],
                 *, deps: Deps | None = None, now: Callable[[], datetime] = datetime.now,
                 backoff: tuple[float, ...] = (30.0, 120.0), tick_s: float = 2.0):
        self._cfg = cfg
        self._con_factory = con_factory
        self._client_factory = client_factory
        self._deps = deps
        self._now = now
        self._backoff = backoff
        self._tick_s = tick_s
        self._con: sqlite3.Connection | None = None
        self._client: Any = None
        self._manual_pause = False
        self._sessions: list[dict] = []
        self._sessions_at = float("-inf")
        self._retry_at: dict[int, float] = {}
        self._active: dict[int, str] = {}       # item id -> title, for the status page
        self._since_vocab = 0
        self._done: deque[float] = deque()
        self._state = "starting"
        self._reason = ""

    # -- control -------------------------------------------------------------------------------------------------

    def pause(self) -> None:
        self._manual_pause = True

    def resume(self) -> None:
        self._manual_pause = False

    def status(self) -> dict[str, Any]:
        """State (running, slowed, paused, idle, stopped), why, the item being worked on, jobs per lane, rate."""
        cutoff = time.monotonic() - RATE_WINDOW_S
        while self._done and self._done[0] < cutoff:
            self._done.popleft()
        con = self._con or self._con_factory()
        try:
            lanes = {lane: {"pending": 0, "running": 0, "done": 0, "failed": 0} for lane in LANES}
            for lane, state, n in con.execute("SELECT lane, state, COUNT(*) FROM job GROUP BY lane, state"):
                lanes[lane][state] = n
        finally:
            if con is not self._con:
                con.close()
        current = next(iter(self._active.items()), None)
        return {"state": self._state, "reason": self._reason,
                "current": {"item_id": current[0], "title": current[1]} if current else None,
                "lanes": lanes, "items_per_minute": round(len(self._done) * 60 / RATE_WINDOW_S, 1)}

    # -- main loop -----------------------------------------------------------------------------------------------

    async def run(self) -> None:
        """Work until cancelled. Jobs left 'running' by an earlier process are put back to 'pending' first."""
        deps = self._deps or Deps.default()
        self._deps = deps
        con = self._con = self._con_factory()
        try:
            with transaction(con):
                con.execute("UPDATE job SET state = 'pending' WHERE state = 'running'")
            while True:
                await self._tick(con)
        finally:
            self._state, self._reason = "stopped", "The crawler is not running."
            self._con = None
            con.close()
            client, self._client = self._client, None
            if client is not None and hasattr(client, "aclose"):
                with contextlib.suppress(Exception):
                    await asyncio.shield(client.aclose())

    def _set(self, state: str, reason: str) -> None:
        self._state, self._reason = state, reason

    async def _tick(self, con: sqlite3.Connection) -> None:
        s = settings.all(con)
        if self._manual_pause:
            self._set("paused", "Paused from the status page.")
            return await asyncio.sleep(self._tick_s)
        if not s["crawler_enabled"]:
            self._set("paused", "The crawler is turned off in the settings.")
            return await asyncio.sleep(self._tick_s)
        if self._client is None:
            try:
                self._client = self._client_factory()
            except Exception as e:
                self._set("paused", str(e) or "Plex is not set up yet.")
                return await asyncio.sleep(self._tick_s)
        await self._poll_sessions(s)
        decision = decide(self._sessions, self._now(), ThrottleSettings.from_settings(s))
        lanes = [lane for lane, ok in (("api", decision.api), ("embedded", decision.action != "pause")) if ok]
        n = 1 if decision.action == "slow" else int(s["idle_workers"])
        jobs: list[tuple[str, int]] = []
        for lane in lanes:
            jobs = [(lane, i) for i in self._claim(con, lane, n)]
            if jobs:
                break
        if not jobs:
            await self._idle(con, decision)
            return
        self._announce(decision)
        readrate = float(s["slow_readrate"]) if decision.action == "slow" else None
        await asyncio.gather(*(self._process(con, lane, item_id, readrate, s) for lane, item_id in jobs))
        if self._since_vocab >= VOCAB_EVERY:
            await self._refresh_vocab()

    def _announce(self, decision: Decision) -> None:
        self._set({"run": "running", "slow": "slowed", "pause": "paused"}[decision.action], decision.reason)

    async def _idle(self, con: sqlite3.Connection, decision: Decision) -> None:
        if con.execute("SELECT 1 FROM job WHERE state = 'pending' LIMIT 1").fetchone() is None:
            await self._refresh_vocab()
            self._set("idle", "Nothing is waiting to be indexed.")
        else:
            self._announce(decision)
        await asyncio.sleep(self._tick_s)

    async def _poll_sessions(self, s: dict[str, Any]) -> None:
        if time.monotonic() - self._sessions_at < s["sessions_poll_s"]:
            return
        self._sessions_at = time.monotonic()
        try:
            self._sessions = await self._client.sessions()
        except Exception as e:   # Plex unreachable: carry on, the job's own request will fail and be retried
            log.warning("could not read Plex sessions: %s", e)
            self._sessions = []

    async def _refresh_vocab(self) -> None:
        if self._since_vocab:
            await asyncio.to_thread(self._rebuild_vocab)
            self._since_vocab = 0

    def _rebuild_vocab(self) -> None:
        con = self._con_factory()
        try:
            self._deps.refresh_vocab(con, self._deps.engine_factory(con))
        finally:
            con.close()

    # -- jobs ----------------------------------------------------------------------------------------------------

    def _claim(self, con: sqlite3.Connection, lane: str, n: int) -> list[int]:
        """Mark up to n pending jobs of the lane as running, highest priority first, skipping ones backing off."""
        now = time.monotonic()
        waiting = {i for i, t in self._retry_at.items() if t > now}
        rows = con.execute("SELECT j.item_id FROM job j JOIN item i ON i.id = j.item_id AND i.gone = 0 "
                           "WHERE j.lane = ? AND j.state = 'pending' ORDER BY j.priority DESC, j.item_id LIMIT ?",
                           (lane, n + len(waiting))).fetchall()
        ids = [r[0] for r in rows if r[0] not in waiting][:n]
        with transaction(con):
            con.executemany("UPDATE job SET state = 'running', updated_at = ? WHERE item_id = ?",
                            [(int(time.time()), i) for i in ids])
        return ids

    async def _process(self, con: sqlite3.Connection, lane: str, item_id: int, readrate: float | None,
                       s: dict[str, Any]) -> None:
        row = con.execute("SELECT title, show_title, season, episode, media, sub_detail FROM item WHERE id = ?",
                          (item_id,)).fetchone()
        self._active[item_id] = row["title"]
        try:
            cues, source = await self._fetch(lane, row, readrate, s)
            await asyncio.to_thread(self._write, item_id, cues, source, int(s["scene_gap_ms"]))
            self._retry_at.pop(item_id, None)
            self._since_vocab += 1
            self._done.append(time.monotonic())
        except asyncio.CancelledError:
            with transaction(con):
                con.execute("UPDATE job SET state = 'pending' WHERE item_id = ?", (item_id,))
            raise
        except Exception as e:
            self._fail(con, item_id, e)
        finally:
            self._active.pop(item_id, None)

    def _write(self, item_id: int, cues: list, source: str, gap_ms: int) -> None:
        """Index one item in one transaction on this thread's own connection (WAL: readers are not blocked).

        The crawler owns the outcome states of a job (indexed, none after an empty parse, failed); the sync owns
        pending and the no-track states (see plex/sync.py)."""
        con = self._con_factory()
        try:
            engine = self._deps.engine_factory(con)
            with transaction(con):
                self._deps.index_item(con, engine, item_id, cues, gap_ms=gap_ms)
                if cues:
                    con.execute("UPDATE item SET sub_state = 'indexed', sub_source = ? WHERE id = ?", (source, item_id))
                else:
                    self._set_outcome(con, item_id, "none", "The subtitle track had no usable lines.")
                    con.execute("UPDATE item SET sub_state = 'none', sub_source = NULL WHERE id = ?", (item_id,))
                con.execute("UPDATE job SET state = 'done', last_error = NULL, updated_at = ? WHERE item_id = ?",
                            (int(time.time()), item_id))
                settings.bump_generation(con)
        finally:
            con.close()

    @staticmethod
    def _set_outcome(con: sqlite3.Connection, item_id: int, state: str, reason: str) -> None:
        """Rewrite sub_detail in the shape the sync writes ({state, reason, track}), keeping the track."""
        row = con.execute("SELECT sub_detail FROM item WHERE id = ?", (item_id,)).fetchone()
        detail = json.loads(row[0]) if row and row[0] else {}
        detail.update({"state": state, "reason": reason})
        detail.setdefault("track", None)
        con.execute("UPDATE item SET sub_detail = ? WHERE id = ?", (json.dumps(detail), item_id))

    async def _fetch(self, lane: str, row: sqlite3.Row, readrate: float | None, s: dict[str, Any]) -> tuple[list, str]:
        track = (json.loads(row["sub_detail"]) if row["sub_detail"] else {}).get("track") or {}
        if lane == "api":
            data = await self._client.subtitle_bytes(track["key"])
            source = "sidecar" if track.get("external") else "plex"
        else:
            media = json.loads(row["media"])
            path = self._deps.map_path(media["file"], [tuple(m) for m in s["path_mappings"]])
            if path is None:
                raise RuntimeError("The media file is outside every configured path mapping.")
            data = await self._deps.extract_embedded(path, track["index"], readrate=readrate,
                                                     timeout_s=EXTRACT_TIMEOUT_S)
            source = "embedded"
        codec = "srt" if lane == "embedded" else track.get("codec")   # extraction always converts to SRT
        return self._deps.parse(data, codec, strip_sdh=bool(s["strip_sdh"])), source

    def _fail(self, con: sqlite3.Connection, item_id: int, exc: Exception) -> None:
        reason = f"Could not read the subtitles: {exc or type(exc).__name__}"
        log.warning("item %s: %s", item_id, reason)
        attempts = con.execute("SELECT attempts FROM job WHERE item_id = ?", (item_id,)).fetchone()[0] + 1
        failed = attempts > MAX_RETRIES
        with transaction(con):
            con.execute("UPDATE job SET state = ?, attempts = ?, last_error = ?, updated_at = ? WHERE item_id = ?",
                        ("failed" if failed else "pending", attempts, reason, int(time.time()), item_id))
            if failed:
                self._set_outcome(con, item_id, "failed", reason)
                con.execute("UPDATE item SET sub_state = 'failed' WHERE id = ?", (item_id,))
        if failed:
            self._retry_at.pop(item_id, None)
        else:
            delay = self._backoff[min(attempts, len(self._backoff)) - 1] if self._backoff else 0.0
            self._retry_at[item_id] = time.monotonic() + delay


def open_connection(cfg: Config) -> sqlite3.Connection:
    """The connection factory the app uses: the project's pragmas, an already-migrated database."""
    return connect(cfg.db_path)
