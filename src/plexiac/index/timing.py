"""Subtitle timing: the one place the per-item offset (`item.sub_offset_ms`) meets the cue times in the database.

Cues are stored as the subtitle file gave them. A person can nudge a whole item earlier or later, and everything that
shows or looks up a cue time goes through these functions, so no caller can forget the nudge. A test fails when
`sub_offset_ms` appears anywhere else in the package (see tests/test_index_timing.py).
"""
from __future__ import annotations

import sqlite3


def shown(cue_ms: int, offset_ms: int | None) -> int:
    """A stored cue time as the person sees it."""
    return cue_ms + (offset_ms or 0)


def item_offset(con: sqlite3.Connection, item_id: int) -> int:
    row = con.execute("SELECT sub_offset_ms FROM item WHERE id = ?", (item_id,)).fetchone()
    return (row[0] or 0) if row else 0


def seq_at(con: sqlite3.Connection, item_id: int, t_ms: int, offset_ms: int | None) -> int | None:
    """The last cue whose shown start is at or before `t_ms`, or None when none has started yet."""
    row = con.execute("SELECT seq FROM cue WHERE item_id = ? AND start_ms + ? <= ? ORDER BY seq DESC LIMIT 1",
                      (item_id, offset_ms or 0, t_ms)).fetchone()
    return row[0] if row else None


def cues_between(con: sqlite3.Connection, item_id: int, start_ms: int, end_ms: int,
                 offset_ms: int | None = None) -> list[tuple[int, int, str]]:
    """The cues shown at any moment of [start_ms, end_ms), as (shown start, shown end, text) in order. Times are as the
    person sees them (the offset is applied here, once), not clipped to the span. `offset_ms` None reads the item's own."""
    offset = item_offset(con, item_id) if offset_ms is None else offset_ms
    rows = con.execute("SELECT start_ms, end_ms, text FROM cue WHERE item_id = ? AND start_ms + ? < ? AND end_ms + ? > ? "
                       "ORDER BY start_ms, seq", (item_id, offset, end_ms, offset, start_ms)).fetchall()
    return [(shown(r[0], offset), shown(r[1], offset), r[2]) for r in rows]
