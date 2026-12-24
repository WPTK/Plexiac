"""Throw the search index away and queue every title to be read again, without touching anything the person owns.

What is index and what is owner data is declared in `db.OWNER_TABLES` and `db.INDEX_TABLES`. The rebuild runs in
place, in small transactions: a crash or a stop leaves a valid, partly reset index, and running it again finishes."""
from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from .. import settings
from ..db import transaction
from ..models import READER_STATE
from . import store

# Items per transaction. `bench/rebuild_bench.py` tries 25, 50, 100, 200 and 400 on 2,000 generated items (about a
# million lines, 118 MB). The longest single write grows with the chunk size and stays under a second up to 200 on
# that data. The search times measured in the same process do not separate the sizes: the bench shares one interpreter
# lock with the rebuild, so they say nothing for or against a smaller chunk. A larger chunk finishes sooner.
# shortcut: one size picked from a generated index, rerun the bench on a bigger one before raising it.
CHUNK = 50

# Raised when textnorm changes what it stores for text already indexed; the app then brings stored titles up to date.
NORM_VERSION = "2"
NORM_KEY = "norm_version"

# The update pass leaves the write lock free for TURN_S after holding it for HOLD_S in total. A writer waiting for the
# lock looks again at least every 0.1 s (SQLite's busy handler), so it gets in during that pause.
HOLD_S = 0.5
TURN_S = 0.11
STOP_CHECK_STEPS = 1000       # SQLite virtual machine steps between two looks at `stop`


def renormalise(con: sqlite3.Connection, *, engine: Any = None, stop: Callable[[], bool] = lambda: False) -> int:
    """Index again, from the stored lines, the titles whose words come out differently now. Nothing is fetched or
    read again. Runs once per NORM_VERSION; a stop leaves it to the next run. Returns how many titles changed."""
    changed = [0]
    # the scan of every line and the word list take long statements: SQLite itself asks `stop` and abandons them
    con.set_progress_handler(lambda: 1 if stop() else 0, STOP_CHECK_STEPS)
    try:
        _renormalise(con, engine, stop, changed)
    except sqlite3.OperationalError as e:
        if e.sqlite_errorcode != sqlite3.SQLITE_INTERRUPT:
            raise
    finally:
        con.set_progress_handler(None, 0)
    return changed[0]


def _renormalise(con: sqlite3.Connection, engine: Any, stop: Callable[[], bool], changed: list[int]) -> None:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (NORM_KEY,)).fetchone()
    if row and row[0] == NORM_VERSION:
        return
    if engine is None:
        from .sqlite_engine import SqliteTextIndex
        engine = SqliteTextIndex(con)
    # only lines with a character outside ASCII can differ
    ids = [r[0] for r in con.execute("SELECT DISTINCT item_id FROM cue WHERE length(text) != length(CAST(text AS BLOB))")]
    gap_ms = int(settings.get(con, "scene_gap_ms"))
    held = 0.0
    for item_id in ids:
        if stop():
            return
        # compared without the write lock: most titles come out the same
        if store.changed_lines(con, item_id, gap_ms=gap_ms) is None:
            continue
        with transaction(con):
            locked = time.monotonic()
            written = store.reindex_if_changed(con, engine, item_id, gap_ms=gap_ms)      # looks again under the lock
        changed[0] += written       # counted once committed: a stop can abandon the commit itself
        held += time.monotonic() - locked
        if held >= HOLD_S:
            time.sleep(TURN_S)
            held = 0.0
    if ids:      # not `changed`: a stopped run may have left the changes to this one and the word list to do
        store.refresh_vocab(con, engine)
    with transaction(con):
        con.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (NORM_KEY, NORM_VERSION))


def requeue_lane(item: sqlite3.Row, job_lane: str | None) -> str | None:
    """Where an item's text has to be read again: the lane of the job that reads it, or None when no job can.

    THE one place that decides this. It looks only at what was recorded about the item (its state, the chosen track,
    where its text came from), never at the index, which a rebuild has just emptied. A new way to get text adds its own
    branch here, and a test over every state and source keeps an item from being left marked as read with no text and
    no job."""
    if item["gone"]:
        return None
    detail = json.loads(item["sub_detail"]) if item["sub_detail"] else {}
    # the sync records which reader a title waits for; the source says which one made its text (the same name)
    reader = detail.get("reader") or item["sub_source"]
    if reader in READER_STATE:
        # A title with no usable subtitle track, for which an optional reader (pictures, captions, speech) can make
        # text. Its text exists only in the index, so a title that was read, failed, or is marked as waiting goes back
        # to the reader. One that is still waiting for it keeps its job, and one the reader found nothing in is not read
        # again: that would repeat hours of work for the same empty answer.
        return reader if item["sub_state"] in ("indexed", "failed", "pending") else None
    if item["sub_state"] not in ("indexed", "none", "failed", "pending"):
        return None               # bitmap, captions, foreign: decided from Plex's own metadata, not from the index
    if not detail.get("track"):
        return None               # nothing recorded to read (no subtitle track)
    return job_lane or ("embedded" if item["sub_source"] == "embedded" else "api")


def _queue(con: sqlite3.Connection, item_id: int, item: sqlite3.Row, lane: str, now: int) -> None:
    """Put one title back in the queue of its lane with a clean count of attempts (inside the caller's transaction)."""
    detail = json.loads(item["sub_detail"])
    # a title waiting for a reader is shown in the state it was decided to have, as the sync leaves it
    state = READER_STATE.get(lane, "pending")
    detail["state"] = READER_STATE.get(lane, lane)
    if lane not in READER_STATE:
        detail.pop("reason", None)
    con.execute("UPDATE item SET sub_state = ?, sub_detail = ? WHERE id = ?", (state, json.dumps(detail), item_id))
    con.execute("INSERT INTO job(item_id, lane, state, attempts, last_error, updated_at) VALUES (?, ?, 'pending', 0, NULL, ?) "
                "ON CONFLICT(item_id) DO UPDATE SET lane = excluded.lane, state = 'pending', attempts = 0, "
                "last_error = NULL, updated_at = excluded.updated_at", (item_id, lane, now))


def retry_failed(con: sqlite3.Connection, *, older_than_s: float = 0) -> int:
    """Queue the titles that could not be read once more. Returns how many. `older_than_s` leaves out the ones whose
    last attempt is more recent than that."""
    now = int(time.time())
    with transaction(con):
        rows = con.execute("SELECT i.id, i.gone, i.sub_state, i.sub_source, i.sub_detail, j.lane FROM job j "
                           "JOIN item i ON i.id = j.item_id WHERE j.state = 'failed' AND i.sub_state = 'failed' "
                           "AND i.gone = 0 AND j.updated_at <= ?", (now - older_than_s,)).fetchall()
        lanes = [(r, lane) for r in rows if (lane := requeue_lane(r, r["lane"]))]
        for r, lane in lanes:
            _queue(con, r["id"], r, lane, now)
    return len(lanes)


def _reset_chunk(con: sqlite3.Connection, engine: Any, ids: list[int]) -> int:
    """One transaction. Returns how many items were queued to be read again."""
    queued = 0
    now = int(time.time())
    with transaction(con):
        for item_id in ids:
            store.remove_item(con, engine, item_id)
            item = con.execute("SELECT gone, sub_state, sub_source, sub_detail FROM item WHERE id = ?", (item_id,)).fetchone()
            job = con.execute("SELECT lane, state FROM job WHERE item_id = ?", (item_id,)).fetchone()
            lane = requeue_lane(item, job[0] if job else None)
            if lane:
                _queue(con, item_id, item, lane, now)
                queued += 1
            elif not item["gone"] and (item["sub_state"] == "indexed" or (item["sub_state"] == "pending" and not (job and job[1] in ("pending", "running")))):
                # Marked as read, or waiting, but nothing recorded says how to read it, so no job can. Not left
                # that way: the next sync decides it afresh (its fingerprint no longer matches).
                con.execute("UPDATE item SET sub_state = 'pending', sub_fingerprint = NULL WHERE id = ?", (item_id,))
    return queued


def rebuild_index(con: sqlite3.Connection, *, chunk: int = CHUNK, progress: Callable[[int, int], None] | None = None,
                  engine: Any = None) -> dict[str, int]:
    """Empty the index and queue every title for reading again. Returns {"items": n, "queued": n}.

    Safe to stop at any point and to run again (it starts over and finishes). Searches are never blocked for longer
    than one chunk. `progress(done, total)` runs after each chunk."""
    if engine is None:
        from .sqlite_engine import SqliteTextIndex
        engine = SqliteTextIndex(con)
    settings.reading_started(con)      # an install that only counted as started because of its jobs keeps counting
    ids = [r[0] for r in con.execute("SELECT id FROM item ORDER BY id")]
    queued = 0
    for start in range(0, len(ids), chunk):
        queued += _reset_chunk(con, engine, ids[start:start + chunk])
        if progress:
            progress(min(start + chunk, len(ids)), len(ids))
    with transaction(con):
        for table in ("cue", "transcript"):
            con.execute(f"DELETE FROM {table} WHERE item_id NOT IN (SELECT id FROM item)")  # noqa: S608 - only fixed names from this file are built into the text; values are bound
        for (orphan,) in con.execute("SELECT id FROM doc_docsize WHERE id NOT IN (SELECT id FROM item)").fetchall():
            engine.delete(orphan)
        store.refresh_vocab(con, engine)
        settings.bump_index_generation(con)
    return {"items": len(ids), "queued": queued}
