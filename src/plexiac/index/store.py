"""Writing an item into the index: cue rows, the normalised transcript and the search document."""
from __future__ import annotations

import sqlite3
import time

import numpy as np

from .. import settings, textnorm
from ..db import transaction
from ..models import Cue
from .engine import TextIndex

VOCAB_GENERATION_KEY = "vocab_generation"   # bumped by refresh_vocab; the speller reloads when it changes


def _transcript(cues: list[Cue], gap_ms: int) -> tuple[str, list[int], list[int], int]:
    """(transcript, the offset of each cue's first word, those cues' seqs, the number of words).

    The transcript is the cue texts, normalised and joined by single spaces. When a cue starts more than `gap_ms`
    after the previous kept cue ended, a GAP token goes between them so a phrase cannot match across a scene break.
    """
    parts: list[str] = []
    starts: list[int] = []
    seqs: list[int] = []
    pos = 1                      # the transcript opens with one space
    prev_end: int | None = None
    n_tokens = 0
    for cue in cues:
        norm = textnorm.norm_text(cue.text)
        if not norm:
            continue
        if prev_end is not None and cue.start_ms - prev_end > gap_ms:
            parts.append(textnorm.GAP)
            pos += len(textnorm.GAP) + 1
        parts.append(norm)
        starts.append(pos)
        seqs.append(cue.seq)
        pos += len(norm) + 1
        n_tokens += norm.count(" ") + 1
        prev_end = cue.end_ms
    return " " + " ".join(parts) + " ", starts, seqs, n_tokens


def index_item(con: sqlite3.Connection, engine: TextIndex, item_id: int, cues: list[Cue], *, gap_ms: int) -> None:
    """Replace everything stored for the item. Runs in the caller's transaction."""
    transcript, starts, seqs, n_tokens = _transcript(cues, gap_ms)
    con.execute("DELETE FROM cue WHERE item_id = ?", (item_id,))
    con.executemany("INSERT INTO cue(item_id, seq, start_ms, end_ms, text) VALUES (?, ?, ?, ?, ?)",
                    [(item_id, c.seq, c.start_ms, c.end_ms, c.text) for c in cues])
    con.execute("INSERT OR REPLACE INTO transcript(item_id, norm, starts, seqs) VALUES (?, ?, ?, ?)",
                (item_id, transcript, np.asarray(starts, "<i4").tobytes(), np.asarray(seqs, "<i4").tobytes()))
    if starts:
        engine.replace(item_id, transcript)
    else:
        engine.delete(item_id)   # nothing searchable: do not count an empty document in the statistics
    con.execute("UPDATE item SET n_cues = ?, n_tokens = ?, indexed_at = ? WHERE id = ?",
                (len(cues), n_tokens, int(time.time()), item_id))
    settings.bump_index_generation(con)


def changed_lines(con: sqlite3.Connection, item_id: int, *, gap_ms: int) -> list[Cue] | None:
    """The stored lines when they no longer give the stored words, else None. Reads only."""
    stored = con.execute("SELECT norm FROM transcript WHERE item_id = ?", (item_id,)).fetchone()
    cues = [Cue(*r) for r in con.execute("SELECT seq, start_ms, end_ms, text FROM cue WHERE item_id = ? ORDER BY seq",
                                         (item_id,))]
    return None if stored is None or _transcript(cues, gap_ms)[0] == stored[0] else cues


def reindex_if_changed(con: sqlite3.Connection, engine: TextIndex, item_id: int, *, gap_ms: int) -> bool:
    """Index the stored lines again when they no longer give the stored words. Runs in the caller's transaction.
    When the title was read stays as it was."""
    cues = changed_lines(con, item_id, gap_ms=gap_ms)
    if cues is None:
        return False
    read_at = con.execute("SELECT indexed_at FROM item WHERE id = ?", (item_id,)).fetchone()[0]
    index_item(con, engine, item_id, cues, gap_ms=gap_ms)
    con.execute("UPDATE item SET indexed_at = ? WHERE id = ?", (read_at, item_id))
    return True


def remove_item(con: sqlite3.Connection, engine: TextIndex, item_id: int) -> None:
    """Remove the item's cues, transcript and search document. Safe to call twice."""
    con.execute("DELETE FROM cue WHERE item_id = ?", (item_id,))
    con.execute("DELETE FROM transcript WHERE item_id = ?", (item_id,))
    engine.delete(item_id)
    con.execute("UPDATE item SET n_cues = 0, n_tokens = 0, indexed_at = NULL WHERE id = ?", (item_id,))
    settings.bump_index_generation(con)


def refresh_vocab(con: sqlite3.Connection, engine: TextIndex) -> int:
    """Rebuild the vocab table from the engine's terms. Returns the number of terms."""
    def rebuild() -> int:
        con.execute("DELETE FROM vocab")
        con.executemany("INSERT INTO vocab(term, docs) VALUES (?, ?)", engine.terms(1))
        con.execute("INSERT INTO meta(key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE "
                    "SET value = CAST(value AS INTEGER) + 1", (VOCAB_GENERATION_KEY,))
        return con.execute("SELECT count(*) FROM vocab").fetchone()[0]

    if con.in_transaction:
        return rebuild()
    with transaction(con):
        return rebuild()


def vocab_generation(con: sqlite3.Connection) -> int:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (VOCAB_GENERATION_KEY,)).fetchone()
    return int(row[0]) if row else 0
