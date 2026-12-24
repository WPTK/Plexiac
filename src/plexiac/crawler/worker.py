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
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from plexiac import settings
from plexiac.config import Config
from plexiac.crawler.readers import HEAVY, LANE_SETTING, READERS, Dropped, ReadNow, ReadOpts
from plexiac.crawler.throttle import ORDER, PACES, Decision, Smoother, decide, read_pressure
from plexiac.db import connect, transaction
from plexiac.media.admission import DEFAULT_BUDGET_MB, Admission
from plexiac.models import READER_LANES, READER_STATE
from plexiac.subtitles.isolated import ReaderFailed
from plexiac.subtitles.parse import counts_frames
from plexiac.subtitles.streams import frame_rate

log = logging.getLogger(__name__)

MAX_RETRIES = 2              # a failed job is tried again twice, then marked failed
VOCAB_EVERY = 200            # refresh the typo vocabulary after this many newly indexed items
RATE_WINDOW_S = 300
PAUSED_BY_USER = "Paused from the status page."
WAITING_FOR_START = "Waiting for you to press Start reading in setup."
EXTRACT_TIMEOUT_S = 1800.0
UNKNOWN_LENGTH_S = 4 * 3600.0     # a title of unknown length is given the time a four hour title needs
SLOWEST_RATE = min(r for p in PACES.values() for r in p.readrate if r is not None)


def extract_limit_s(readrate: float | None, duration_ms: int) -> float:
    """Time one embedded read may take. FFmpeg reads at `readrate` times real time, so a read takes about
    length / rate; the limit is that plus a quarter and a minute, and never less than EXTRACT_TIMEOUT_S. With no rate
    (as fast as the disk allows) it stays the fixed limit."""
    if readrate is None:
        return EXTRACT_TIMEOUT_S
    length_s = duration_ms / 1000 if duration_ms > 0 else UNKNOWN_LENGTH_S
    return max(EXTRACT_TIMEOUT_S, length_s / readrate * 1.25 + 60)


def lane_limit_s(lane: str, readrate: float | None, duration_ms: int) -> float:
    """Time one job of a lane may take: the one limit the read itself and the stale sweep both use. The plain lanes keep
    `extract_limit_s`. Picture recognition adds an hour to it (one process per batch of pictures after the read), a
    caption read decodes the whole video (up to three times its length) and speech takes up to six times the length
    of the title, or three hours when that is less.
    shortcut: the multiples are estimates, not measured on a real library; lower them once each reader has run on one."""
    base = extract_limit_s(readrate, duration_ms)
    length_s = duration_ms / 1000 if duration_ms > 0 else UNKNOWN_LENGTH_S
    if lane == "ocr":
        return base + 3600.0
    if lane == "captions":
        return max(base, 3 * length_s)
    if lane == "speech":
        return max(3 * 3600.0, 6 * length_s)
    return base


# A job 'running' longer than this, and not ours, is put back to pending. A job's own limit can be longer (see
# _requeue_stale): a title read at the slowest rate is slow and healthy.
STALE_RUNNING_S = extract_limit_s(SLOWEST_RATE, 0) + 600.0
# The order lanes are claimed in: the small downloads, then subtitles inside the file, then the slow readers, which
# therefore run only when nothing else is waiting.
LANES = ("api", "embedded", *READER_LANES)
PLAIN_LANES = LANES[:2]
# The jobs the crawler may count and work on: the item is still in Plex and its library is switched on. A library
# switched off keeps its jobs, so nothing is lost if it is switched on again, but none of it is fetched or read.
WORKABLE = ("FROM job j JOIN item i ON i.id = j.item_id AND i.gone = 0 "
            "JOIN library l ON l.id = i.library_id AND l.enabled = 1 ")
WAITING = WORKABLE + "WHERE j.state IN ('pending', 'running') "     # not yet read; finished and failed jobs are not
WAITING_FOR_ROOM = "Waiting for memory while pictures and clips are made."
REASONS = {"": "Reading at full speed.", "plex": "Reading slowly while Plex is playing.",
           "machine": "Reading slowly while the machine is busy.", "blind": "Reading slowly while Plex is out of sight."}


def reader_on(lane: str, s: dict[str, Any]) -> bool:
    """An optional reader works when its switch is on and this version has the reader."""
    return bool(s[LANE_SETTING[lane]]) and lane in READERS


def switched_off_readers(s: dict[str, Any]) -> list[str]:
    return [lane for lane in READER_LANES if not reader_on(lane, s)]


def _without(lanes: list[str]) -> str:
    return "AND j.lane NOT IN (" + ", ".join("?" * len(lanes)) + ") " if lanes else ""


def waiting_to_read(con: sqlite3.Connection) -> int:
    """Jobs not yet read, for every page that says reading is unfinished. A job of an optional reader that is switched
    off waits without end, so it is not counted: a finished library must not look unfinished. (The embedded lane keeps
    counting when it is off, as it always has.)"""
    off = switched_off_readers(settings.all(con))
    return con.execute("SELECT COUNT(*) " + WAITING + _without(off), off).fetchone()[0]


EMBEDDED_OFF = "Reading subtitles inside video files is switched off."
EMPTY_READ = {"ocr": "Read the pictures and found no text.", "captions": "Read the captions and found no text.",
              "speech": "Listened and found no speech."}
# What a title says once a reader made its text, so the coverage list shows where the words came from.
MADE_FROM = {"speech": "The text was made from the speech."}


from plexiac.plex.connection import PlexNotConfigured  # noqa: E402,F401  (stays importable from here)


@dataclass(frozen=True)
class Claim:
    """What a job looked like when the crawler took it: the write is dropped when sync has changed any of it."""
    item_id: int
    lane: str
    fingerprint: str | None
    stamp: int            # the job's updated_at at claim time; a job sync replaced has another one


@dataclass
class Deps:
    """The functions this module needs from the other modules, with the contract's signatures."""
    parse: Callable[..., list]
    extract_embedded: Callable[..., Awaitable[bytes]]
    index_item: Callable[..., None]
    refresh_vocab: Callable[..., int]
    engine_factory: Callable[[sqlite3.Connection], Any]
    local_path: Callable[..., Path | None]   # (cfg, mappings, plex path, library folders); None: not allowed
    file_streams: Callable[[Path], Awaitable[list[dict]]]     # what ffprobe finds in the file; empty: it could not tell

    @classmethod
    def default(cls) -> Deps:
        from plexiac.index.sqlite_engine import SqliteTextIndex
        from plexiac.index.store import index_item, refresh_vocab
        from plexiac.plex.sync import local_path
        from plexiac.subtitles.extract import extract_embedded
        from plexiac.subtitles.isolated import parse_isolated
        from plexiac.subtitles.streams import file_streams
        return cls(parse_isolated, extract_embedded, index_item, refresh_vocab, SqliteTextIndex, local_path,
                   file_streams)


def default_client_factory(cfg: Config, con_factory: Callable[[], sqlite3.Connection]) -> Callable[[], Any]:
    """Builds PlexClient from the saved or configured connection; see plex/connection.py."""
    from plexiac.plex.connection import default_client_factory as make
    return make(cfg, con_factory)


class Crawler:
    def __init__(self, cfg: Config, con_factory: Callable[[], sqlite3.Connection], client_factory: Callable[[], Any],
                 *, deps: Deps | None = None,
                 backoff: tuple[float, ...] = (30.0, 120.0), tick_s: float = 2.0, room: Admission | None = None):
        self.room = room or Admission(DEFAULT_BUDGET_MB, 1)     # memory the optional readers' children share with renders
        self._cfg = cfg
        self._con_factory = con_factory
        self._client_factory = client_factory
        self._deps = cast(Deps, deps)          # None only until run() fills it in, before any job
        self._backoff = backoff
        self._tick_s = tick_s
        self._con: sqlite3.Connection | None = None
        self._client: Any = None
        self._manual_pause = False
        self._pause_reason = PAUSED_BY_USER
        self._pause_event = asyncio.Event()      # set by pause(), so a running batch notices at once
        self._sessions: list[dict] = []
        self._load: float | None = None
        self._smoother = Smoother()
        self._latest: dict[str, Any] = {}        # the settings of the last decision, for `_read_now`
        self._pace_seen: str | None = None
        self._sessions_at = float("-inf")
        self._retry_at: dict[int, float] = {}
        self._active: dict[int, str] = {}       # item id -> title, for the status page
        self._claimed: set[int] = set()         # items this crawler has claimed and not yet finished with
        self._reader: tuple[asyncio.Task, Claim] | None = None     # the one reader job running beside the plain lanes
        self._since_vocab = 0
        self._done: deque[float] = deque()
        self._state = "starting"
        self._reason = ""
        self._why = ""
        self._sessions_ok = True
        self._load_failing = False        # the last resource-statistics call failed: log the first failure, not each poll
        self._errors = 0
        self._error_delay_s = 5.0

    # -- control -------------------------------------------------------------------------------------------------

    def pause(self, reason: str = PAUSED_BY_USER) -> None:
        self._manual_pause = True
        self._pause_reason = reason
        self._pause_event.set()
        if self._reader is not None:
            self._reader[0].cancel()            # the task puts its job back to pending; _tick waits for it
        self._set("paused", reason)             # status() is read straight after; the next tick would be late

    def resume(self) -> None:
        self._manual_pause = False
        self._pause_event.clear()
        if self._reason == self._pause_reason:
            self._set("starting", "")

    def status(self) -> dict[str, Any]:
        """State (running, slowed, paused, idle, stopped), why, the item being worked on, jobs per lane, rate."""
        cutoff = time.monotonic() - RATE_WINDOW_S
        while self._done and self._done[0] < cutoff:
            self._done.popleft()
        con = self._con or self._con_factory()
        try:
            s = settings.all(con)
            embedded_on = s["embedded_lane_enabled"]
            readers = {lane: reader_on(lane, s) for lane in READER_LANES}
            lanes = {lane: {"pending": 0, "running": 0, "done": 0, "failed": 0} for lane in LANES}
            for lane, state, n in con.execute("SELECT j.lane, j.state, COUNT(*) " + WORKABLE + "GROUP BY j.lane, j.state"):
                lanes[lane][state] = n
        finally:
            if con is not self._con:
                con.close()
        # One 'current' line. A plain job leads (it is what a person waits for); a reader job running beside it is
        # named once more in `also_reading`, so the page can say both.
        reading = self._reader[1].item_id if self._reader else None
        plain = next(((i, t) for i, t in self._active.items() if i != reading), None)
        reader = (reading, self._active[reading]) if reading in self._active else None
        current = plain or reader
        state, reason, why = self._state, self._reason, self._why
        if reader and self.room.background_waits():      # no program of the reader's is running: it is not being read
            reader, current = None, plain
            if not plain and state in ("running", "slowed"):
                state, reason, why = "idle", WAITING_FOR_ROOM, ""
        return {"state": state, "reason": reason, "why": why,
                "current": {"item_id": current[0], "title": current[1]} if current else None,
                "also_reading": reader[1] if plain and reader else None,
                "lanes": lanes, "readers": readers, "embedded_lane_enabled": embedded_on,
                "embedded_lane_note": None if embedded_on else EMBEDDED_OFF,
                "errors": self._errors, "items_per_minute": round(len(self._done) * 60 / RATE_WINDOW_S, 1)}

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
                try:
                    await self._tick(con)
                except Exception:   # one bad tick never ends the crawler; it is logged, counted and tried again
                    self._errors += 1
                    log.exception("crawler loop error")
                    await asyncio.sleep(self._error_delay_s)
        finally:
            await self._stop_reader()       # cancelled and back to pending before the connection goes
            self._state, self._reason = "stopped", "The crawler is not running."
            self._con = None
            con.close()
            client, self._client = self._client, None
            if client is not None and hasattr(client, "aclose"):
                with contextlib.suppress(Exception):
                    await asyncio.shield(client.aclose())

    def _set(self, state: str, reason: str) -> None:
        self._state, self._reason = state, reason
        if state not in ("running", "slowed"):
            self._why = ""

    async def _tick(self, con: sqlite3.Connection) -> None:
        s = settings.all(con)
        await self._reap_reader(s)
        if self._manual_pause:
            self._set("paused", self._pause_reason)
            return await asyncio.sleep(self._tick_s)
        if not s["crawler_enabled"]:
            await self._stop_reader()
            self._set("paused", "The crawler is turned off in the settings.")
            return await asyncio.sleep(self._tick_s)
        if self._client is None:
            try:
                self._client = self._client_factory()
            except Exception as e:
                self._set("paused", str(e) or "Plex is not set up yet.")
                return await asyncio.sleep(self._tick_s)
        await self._poll_sessions(s)
        await self._sweep_stale()
        decision = self._decision(s)
        jobs = await self._claim_first(PLAIN_LANES if decision.api else PLAIN_LANES[1:], decision.files, s)
        if not jobs and self._reader is None:
            # Only when the plain lanes have nothing to claim right now, and never a second reader job.
            for job in await self._claim_first(READER_LANES, 1, s):
                self._reader = (asyncio.create_task(self._process(con, job, decision.readrate, s)), job)
        if jobs:
            self._announce(decision)
            await self._run_jobs(con, jobs, decision, decision.readrate, s)
        elif self._reader is not None:
            self._announce(decision)
            await asyncio.sleep(self._tick_s)
        else:
            await self._idle(con, decision, switched_off_readers(s))
        if self._since_vocab >= VOCAB_EVERY:
            await self._refresh_vocab()

    async def _claim_first(self, lanes: tuple[str, ...], n: int, s: dict[str, Any]) -> list[Claim]:
        """Claim up to n jobs from the first of these lanes that has any, skipping lanes that are switched off."""
        for lane in lanes:
            if not self._lane_on(lane, s):
                continue
            waiting = {i for i, t in list(self._retry_at.items()) if t > time.monotonic()}
            jobs = await self._off_loop(self._claim, lane, n if lane not in HEAVY else 1, waiting)
            if jobs:
                return jobs
        return []

    async def _reap_reader(self, s: dict[str, Any]) -> None:
        """Notice a reader job that ended, and end one whose switch was turned off meanwhile."""
        if self._reader is None:
            return
        task, job = self._reader
        if not task.done() and reader_on(job.lane, s):
            return
        await self._stop_reader()      # also for one that ended: cancelled by pause() before it started, its job is still claimed
        if not task.cancelled() and task.exception() is not None:        # _process never raises; this is a bug, not a job
            self._errors += 1
            log.error("reader job ended with an error", exc_info=task.exception())

    async def _stop_reader(self) -> None:
        """Cancel the reader job if it still runs and wait until it is back to pending (its child processes end with it)."""
        reader, self._reader = self._reader, None
        if reader is not None:
            reader[0].cancel()
            await asyncio.gather(reader[0], return_exceptions=True)
            if reader[1].item_id in self._claimed:     # cancelled before it started: it never reached its own clean-up
                await self._record(self._requeue, reader[1])
                self._claimed.discard(reader[1].item_id)

    @staticmethod
    def _lane_on(lane: str, s: dict[str, Any]) -> bool:
        if lane == "api":
            return True              # the pace decides it (`Decision.api`), not a switch
        return reader_on(lane, s) if lane in HEAVY else bool(s[LANE_SETTING[lane]])

    def _read_now(self) -> ReadNow:
        """The read rate and thread count that fit the level now, for a reader already running (`ReadOpts.live`)."""
        d = self._decision(self._latest)
        return ReadNow(d.readrate, 2 if d.action == "full" else 1)

    def _decision(self, s: dict[str, Any]) -> Decision:
        """The verdict of the last poll, with the numbers of the pace chosen now."""
        self._latest = s
        return Decision.of(s["reading_pace"], self._smoother.action, self._smoother.why)

    async def _run_jobs(self, con: sqlite3.Connection, jobs: list[Claim], decision: Decision, readrate: float | None,
                        s: dict[str, Any]) -> None:
        """Run the batch, polling sessions on their own timer. The status sentence follows every change of level or
        cause. When reading drops below the level the batch started at, the embedded extractions are cancelled and put
        back to pending, to restart at the new read rate and file count. Api downloads in flight finish. A manual pause
        cancels every read in flight, puts the jobs back to pending (no attempt counted) and ends the batch."""
        shown = (decision.action, decision.why)
        tasks = {asyncio.create_task(self._process(con, c, readrate, s)): c for c in jobs}
        paused = asyncio.create_task(self._pause_event.wait())
        try:
            while True:
                pending = {t for t in tasks if not t.done()}
                if not pending:
                    break
                if not self._manual_pause:
                    if paused.done():        # paused and resumed before this pass looked: wait for the next pause
                        paused = asyncio.create_task(self._pause_event.wait())
                    await asyncio.wait(pending | {paused}, timeout=max(0.01, float(s["sessions_poll_s"])),
                                       return_when=asyncio.FIRST_COMPLETED)
                if self._manual_pause:
                    for t in pending:
                        t.cancel()
                    await asyncio.wait(tasks)
                    break
                if all(t.done() for t in tasks):
                    break
                s = settings.all(con)        # a pace changed while the batch runs counts from the next poll
                await self._poll_sessions(s, force=True)
                now = self._decision(s)
                if (now.action, now.why) != shown:
                    shown = (now.action, now.why)
                    self._announce(now)
                if ORDER[now.action] > ORDER[decision.action]:
                    for t, c in tasks.items():
                        if c.lane == "embedded" and not t.done():
                            t.cancel()
                    await asyncio.wait(tasks)
                    break
        finally:
            paused.cancel()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for c in jobs:       # a task cancelled before it started never reached its own clean-up
                if c.item_id in self._claimed:
                    await self._record(self._requeue, c)
                    self._claimed.discard(c.item_id)

    def _announce(self, decision: Decision) -> None:
        if self._manual_pause:           # the status keeps saying paused until resume()
            return
        self._why = decision.why
        self._set("running" if decision.action == "full" else "slowed", REASONS[decision.why])

    async def _idle(self, con: sqlite3.Connection, decision: Decision, switched_off: list[str]) -> None:
        """Nothing was claimed. Jobs of an optional reader that is switched off wait without end, so they do not count
        as work: a finished library says so."""
        if con.execute("SELECT 1 " + WAITING + "AND j.state = 'pending' " + _without(switched_off) + "LIMIT 1",
                       switched_off).fetchone() is None:
            await self._refresh_vocab()
            self._set("idle", "Nothing is waiting to be indexed.")
        else:
            self._announce(decision)
        await asyncio.sleep(self._tick_s)

    async def _poll_sessions(self, s: dict[str, Any], *, force: bool = False) -> None:
        if not force and time.monotonic() - self._sessions_at < s["sessions_poll_s"]:
            return
        self._sessions_at = time.monotonic()
        try:
            self._sessions = await self._client.sessions()
            self._sessions_ok = True
        except Exception as e:   # cannot see playback: reading is slowed instead of assuming nobody watches
            log.warning("could not read Plex sessions: %s", e)
            self._sessions, self._sessions_ok = [], False
        self._load = await self._read_load()
        if s["reading_pace"] != self._pace_seen:     # a new pace starts from its own numbers, not the old verdict
            self._pace_seen, self._smoother = s["reading_pace"], Smoother()
        asked = decide(self._sessions, self._load, s["reading_pace"], blind=not self._sessions_ok)
        self._smoother.settle(asked)

    async def _read_load(self) -> float | None:
        """Processor use of the machine Plex runs on: Plex's own statistics, else the Linux pressure file, else
        unknown. Never raises."""
        try:
            load = await self._client.host_cpu()
            self._load_failing = False
            if load is not None:
                return load
        except Exception as e:
            if not self._load_failing:
                log.warning("could not read Plex resource statistics: %s", e)
            self._load_failing = True
        return await asyncio.to_thread(read_pressure)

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

    async def _off_loop(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run a database write on a worker thread with its own connection, so a lock wait never stalls the loop."""
        def run() -> Any:
            con = self._con_factory()
            try:
                return fn(con, *args)
            finally:
                con.close()
        return await asyncio.to_thread(run)

    async def _sweep_stale(self) -> None:
        """Return to pending any job that has been 'running' far longer than an extraction may take and is not one
        of this crawler's own claims (a write that failed and left it behind)."""
        try:
            await self._off_loop(self._requeue_stale, frozenset(self._claimed))
        except Exception:
            self._errors += 1
            log.exception("could not sweep stale running jobs")

    @staticmethod
    def _requeue_stale(con: sqlite3.Connection, mine: frozenset[int]) -> int:
        now = time.time()
        cutoff = int(now - (EXTRACT_TIMEOUT_S + 600.0))     # the shortest limit any title has; its own limit decides below
        rows = con.execute("SELECT j.item_id, j.updated_at, i.duration_ms, j.lane FROM job j JOIN item i ON i.id = j.item_id "
                           "WHERE j.state = 'running' AND j.updated_at < ?", (cutoff,)).fetchall()
        # a long title read at the slowest rate legitimately takes longer than the floor: it gets its own limit, which
        # depends on the lane (no lane's limit is below the floor, so the cutoff above never hides a stale job)
        stale = [r[0] for r in rows if r[0] not in mine
                 and now - r[1] > lane_limit_s(r[3], SLOWEST_RATE, r[2] or 0) + 600.0]
        if not stale:
            return 0          # the usual case: no write lock is taken
        with transaction(con):
            for i in stale:
                con.execute("UPDATE job SET state = 'pending' WHERE item_id = ? AND state = 'running' AND updated_at < ?",
                            (i, cutoff))
        if stale:
            log.warning("returned %d stale running job(s) to pending", len(stale))
        return len(stale)

    def _claim(self, con: sqlite3.Connection, lane: str, n: int, waiting: set[int]) -> list[Claim]:
        """Mark up to n pending jobs of the lane as running, highest priority first, skipping ones backing off.
        Each claim remembers the item's subtitle fingerprint and the job's stamp, so a stale result can be spotted."""
        rows = con.execute("SELECT j.item_id " + WORKABLE +
                           "WHERE j.lane = ? AND j.state = 'pending' ORDER BY j.priority DESC, j.item_id LIMIT ?",
                           (lane, n + len(waiting))).fetchall()
        ids = [r[0] for r in rows if r[0] not in waiting][:n]
        stamp = int(time.time())
        claims: list[Claim] = []
        with transaction(con):
            for i in ids:
                cur = con.execute("UPDATE job SET state = 'running', updated_at = ? WHERE item_id = ? AND state = 'pending'",
                                  (stamp, i))
                fp = con.execute("SELECT sub_fingerprint FROM item WHERE id = ?", (i,)).fetchone()
                if cur.rowcount:
                    claims.append(Claim(i, lane, fp[0] if fp else None, stamp))
        self._claimed.update(c.item_id for c in claims)
        return claims

    async def _process(self, con: sqlite3.Connection, claim: Claim, readrate: float | None, s: dict[str, Any]) -> None:
        """Never raises except to pass a cancellation on: whatever goes wrong is logged and counted against the job."""
        item_id = claim.item_id
        try:
            row = con.execute("SELECT title, show_title, season, episode, media, sub_detail, duration_ms, "
                              "(SELECT locations FROM library WHERE id = item.library_id) AS locations "
                              "FROM item WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                return
            self._active[item_id] = row["title"]
            cues, source = await self._fetch(claim.lane, row, readrate, s, lambda: self._mine(con, claim))
            if await asyncio.to_thread(self._write, claim, cues, source, int(s["scene_gap_ms"])):
                self._retry_at.pop(item_id, None)
                self._since_vocab += 1
                self._done.append(time.monotonic())
        except asyncio.CancelledError:
            await self._record(self._requeue, claim)     # whatever happens there, the cancellation goes on
            raise
        except Dropped:
            await self._record(self._requeue, claim)     # no attempt counted
        except Exception as e:
            outcome = await self._record(self._fail, claim, e)
            if outcome is not None:
                self._schedule_retry(item_id, *outcome)
        finally:
            self._active.pop(item_id, None)
            self._claimed.discard(item_id)

    async def _record(self, fn: Callable[..., Any], claim: Claim, *args: Any) -> Any:
        """Write a job's outcome off the loop. A failing write is logged and counted, never raised: the job then stays
        'running' until the stale sweep returns it to pending. A cancellation of this task still propagates."""
        try:
            return await asyncio.shield(self._off_loop(fn, claim, *args))
        except asyncio.CancelledError:
            raise
        except Exception:
            self._errors += 1
            log.exception("item %s: could not record the outcome of a job", claim.item_id)
            return None

    @staticmethod
    def _mine(con: sqlite3.Connection, claim: Claim) -> bool:
        """True while the job is still the one that was claimed and the item is unchanged and not gone."""
        row = con.execute("SELECT 1 FROM job j JOIN item i ON i.id = j.item_id WHERE j.item_id = ? AND j.state = 'running' "
                          "AND j.updated_at = ? AND i.gone = 0 AND i.sub_fingerprint IS ?",
                          (claim.item_id, claim.stamp, claim.fingerprint)).fetchone()
        return row is not None

    @staticmethod
    def _requeue(con: sqlite3.Connection, claim: Claim) -> None:
        """Put a cancelled job back to pending without counting an attempt (only if it is still the claimed one)."""
        with transaction(con):
            con.execute("UPDATE job SET state = 'pending' WHERE item_id = ? AND state = 'running' AND updated_at = ?",
                        (claim.item_id, claim.stamp))

    def _write(self, claim: Claim, cues: list, source: str, gap_ms: int) -> bool:
        """Index one item in one transaction on this thread's own connection (WAL: readers are not blocked).

        Nothing is written unless, inside the transaction, the item is not gone, its fingerprint is what it was at
        claim time and the same job is still running; otherwise the result is dropped (sync has queued a fresh job).
        Returns whether it was written.

        The crawler owns the outcome states of a job (indexed, none after an empty parse, failed); the sync owns
        pending and the no-track states (see plex/sync.py)."""
        item_id = claim.item_id
        con = self._con_factory()
        try:
            engine = self._deps.engine_factory(con)
            with transaction(con):
                if not self._mine(con, claim):
                    log.info("item %s: result dropped, the item changed while it was being read", item_id)
                    return False
                self._deps.index_item(con, engine, item_id, cues, gap_ms=gap_ms)
                if cues:
                    con.execute("UPDATE item SET sub_state = 'indexed', sub_source = ? WHERE id = ?", (source, item_id))
                    if claim.lane in MADE_FROM:
                        self._set_outcome(con, item_id, "indexed", MADE_FROM[claim.lane])
                elif claim.lane in HEAVY:
                    # No text came out of a title that has no other way to be read: it keeps the state it had (so a
                    # picture or caption label stays), says why, and its job is done so it is not read again.
                    state = READER_STATE[claim.lane]
                    self._set_outcome(con, item_id, state, EMPTY_READ[claim.lane])
                    con.execute("UPDATE item SET sub_state = ?, sub_source = NULL WHERE id = ?", (state, item_id))
                else:
                    self._set_outcome(con, item_id, "none", "The subtitle track had no usable lines.")
                    con.execute("UPDATE item SET sub_state = 'none', sub_source = NULL WHERE id = ?", (item_id,))
                con.execute("UPDATE job SET state = 'done', last_error = NULL, updated_at = ? WHERE item_id = ?",
                            (int(time.time()), item_id))
            return True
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

    async def _fetch(self, lane: str, row: sqlite3.Row, readrate: float | None, s: dict[str, Any],
                     wanted: Callable[[], bool] = lambda: True) -> tuple[list, str]:
        track = (json.loads(row["sub_detail"]) if row["sub_detail"] else {}).get("track") or {}
        fps = None
        if lane == "api":
            data = await self._client.subtitle_bytes(track["key"])
            source = "sidecar" if track.get("external") else "plex"
            if counts_frames(data):
                # a file that states its own rate needs no video, so one that cannot be reached is not an error here
                with contextlib.suppress(RuntimeError):
                    fps = frame_rate(await self._deps.file_streams(self._local_file(row, s)))
        else:
            reader = READERS[lane]           # a lane without a reader is never claimed (see _lane_on)
            media = json.loads(row["media"])
            path = self._local_file(row, s)
            track = {**track, "audio_index": media.get("audio_index"),      # the audio the speech reader listens to
                     "languages": s["subtitle_languages"], "prefer_sdh": s["prefer_sdh"]}
            threads = 2 if lane in HEAVY and self._decision(s).action == "full" else 1
            # A heavy reader is slowed while it runs (`ReadOpts.live`), so its limit is the stale sweep's: the slowest pace.
            limit = lane_limit_s(lane, SLOWEST_RATE if lane in HEAVY else readrate, row["duration_ms"] or 0)
            data = await reader(self._deps, path, {**track, "media": media}, ReadOpts(readrate, limit, threads, self._read_now, self.room, wanted))
            source = lane
        codec = track.get("codec") if lane == "api" else "srt"        # every other reader hands back SRT
        # off the loop, and in the reader process: a file that hangs the parser fails this job, not the server
        cues = await asyncio.to_thread(self._deps.parse, data, codec, strip_sdh=bool(s["strip_sdh"]),
                                       **({"fps": fps} if fps else {}))
        return cues, source

    def _local_file(self, row: sqlite3.Row, s: dict[str, Any]) -> Path:
        mappings = [tuple(m) for m in s["path_mappings"]]
        locations = json.loads(row["locations"] or "[]")
        path = self._deps.local_path(self._cfg, mappings, json.loads(row["media"])["file"], locations)
        if path is None:
            from plexiac.plex.sync import path_failure_reason
            raise RuntimeError(path_failure_reason(self._cfg, mappings, locations))
        return path

    @staticmethod
    def _fail(con: sqlite3.Connection, claim: Claim, exc: Exception) -> tuple[bool, int] | None:
        """Count a failed attempt. Returns (failed for good, attempts so far), or None when the job is no longer ours."""
        item_id = claim.item_id
        reason = f"Could not read the subtitles: {exc or type(exc).__name__}"
        # the kind of error only: its text can quote a line of the subtitles, and logs get pasted into bug reports
        log.warning("item %s: %s%s", item_id, reason, f" [{exc.kind}]" if isinstance(exc, ReaderFailed) and exc.kind else "")
        with transaction(con):
            row = con.execute("SELECT attempts FROM job WHERE item_id = ? AND state = 'running' AND updated_at = ?",
                              (item_id, claim.stamp)).fetchone()
            if row is None:        # sync deleted or replaced the job meanwhile: nothing of ours left to mark
                return None
            attempts = row[0] + 1
            failed = attempts > MAX_RETRIES
            con.execute("UPDATE job SET state = ?, attempts = ?, last_error = ?, updated_at = ? WHERE item_id = ?",
                        ("failed" if failed else "pending", attempts, reason, int(time.time()), item_id))
            if failed:
                Crawler._set_outcome(con, item_id, "failed", reason)
                con.execute("UPDATE item SET sub_state = 'failed' WHERE id = ?", (item_id,))
        return failed, attempts

    def _schedule_retry(self, item_id: int, failed: bool, attempts: int) -> None:
        if failed:
            self._retry_at.pop(item_id, None)
        else:
            delay = self._backoff[min(attempts, len(self._backoff)) - 1] if self._backoff else 0.0
            self._retry_at[item_id] = time.monotonic() + delay


def open_connection(cfg: Config) -> sqlite3.Connection:
    """The connection factory the app uses: the project's pragmas, an already-migrated database."""
    return connect(cfg.db_path)
