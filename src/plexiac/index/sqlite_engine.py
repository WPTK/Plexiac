"""The TextIndex implementation on SQLite FTS5 (the `doc` table from db.py)."""
from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

import numpy as np

from .. import textnorm
from . import locator
from .engine import Stop, was_interrupted

# FTS5's built-in bm25() constants. They cannot be changed, which is why ranking is redone in search.py.
FTS_K1 = 1.2
FTS_B = 0.75

# Near matching (see _settle): the slack values tried after `distance` itself, in the order 4, 2, 0, 7, and how many
# undecided candidates are read rather than spending another FTS5 statement on them. The order was tuned by measuring
# how many candidates stay undecided (so how many transcripts are read) on real dialogue, not derived: 4 and 2 come
# first, 0 (the words side by side) third, 7 last. It is not "most settling first"; do not reorder without
# re-measuring. A near query runs at most 2 + len(SLACK_ORDER) FTS5 statements.
SLACK_ORDER = (4, 2, 0, 7)
READ_BATCH = 500
# A Stop is asked every this many SQLite virtual machine steps while a statement runs: often enough to end one within
# a few milliseconds, rare enough that the Python callback costs nothing measurable.
STOP_CHECK_STEPS = 1000


def _varint(buf: bytes, pos: int = 0) -> tuple[int, int]:
    """Decode one SQLite varint (big-endian, 1 to 9 bytes). Returns (value, next position)."""
    value = 0
    for i in range(8):
        byte = buf[pos + i]
        value = (value << 7) | (byte & 0x7F)
        if byte < 0x80:
            return value, pos + i + 1
    return (value << 8) | buf[pos + 8], pos + 9


def _idf(n_docs: int, n_hit: int) -> float:
    """FTS5's idf for a phrase found in n_hit of n_docs rows, floored like FTS5 does. The statistics of a contentless
    table can be stale after deletes (n_hit above n_docs), which would put a non-positive number under the log."""
    ratio = (n_docs - n_hit + 0.5) / (n_hit + 0.5)
    return max(1e-6, math.log(ratio)) if ratio > 0 else 1e-6


def _quote(words: list[str]) -> str:
    return '"' + " ".join(words) + '"'


class SqliteTextIndex:
    """One contentless FTS5 document per item. Phrase counts are recovered from bm25(); see match_phrase."""

    def __init__(self, con: sqlite3.Connection):
        self.con = con
        # A per-connection view of the index's terms; temp, so a read-only database file still works.
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.doc_terms USING fts5vocab(main, doc, 'row')")

    def replace(self, item_id: int, text: str) -> None:
        self.delete(item_id)
        self.con.execute("INSERT INTO doc(rowid, t) VALUES (?, ?)", (item_id, text))

    def delete(self, item_id: int) -> None:
        self.con.execute("DELETE FROM doc WHERE rowid = ?", (item_id,))

    def _averages(self) -> tuple[int, float]:
        """(rows, mean tokens per row) as FTS5's own statistics record has them, which is what bm25() uses.
        Deleting a document from a contentless table does not update that record, so after churn it can
        be stale; reading the same record keeps the count recovery exact anyway."""
        row = self.con.execute("SELECT block FROM doc_data WHERE id = 1").fetchone()
        if row is None:
            return 0, 1.0
        block = bytes(row[0])
        n_rows, pos = _varint(block)
        n_tokens, _ = _varint(block, pos)
        return n_rows, (n_tokens / n_rows if n_rows else 1.0)

    def match_phrase(self, words: list[str], prefix: bool = False) -> tuple[np.ndarray, np.ndarray]:
        """Items containing the phrase, with how many times.

        FTS5 has no phrase counter, so the count is solved from the score. For one phrase FTS5 returns
        -idf * tf * (k1 + 1) / (tf + K) with K = k1 * (1 - b + b * dl / avgdl), hence
        tf = S * K / (k1 + 1 - S) for S = -score / idf. Exact for ordinary counts; for words that occur
        hundreds of times in one item the unrounded value drifts, so very large counts are approximate.
        """
        match = _quote(words) + (" *" if prefix else "")
        # One read snapshot for the hits and the statistics: a crawler thread may commit between two separate reads,
        # and the count recovery needs the statistics bm25() used. A savepoint starts a deferred transaction when none
        # is open (WAL readers keep their first snapshot) and nests inside one that is.
        self.con.execute("SAVEPOINT match_phrase")
        try:
            rows = self.con.execute(
                "SELECT doc.rowid, bm25(doc), z.sz FROM doc JOIN doc_docsize z ON z.id = doc.rowid WHERE doc MATCH ?",
                (match,)).fetchall()
            n_docs, avgdl = self._averages() if rows else (0, 1.0)
        finally:
            self.con.execute("RELEASE match_phrase")
        if not rows:
            return np.empty(0, np.int64), np.empty(0, np.int32)
        n_hit = len(rows)
        idf = _idf(n_docs, n_hit)
        ids = np.fromiter((r[0] for r in rows), np.int64, n_hit)
        score = np.fromiter((-r[1] for r in rows), np.float64, n_hit)
        dl = np.fromiter((_varint(bytes(r[2]))[0] for r in rows), np.float64, n_hit)
        s = score / idf
        k = FTS_K1 * (1 - FTS_B + FTS_B * dl / avgdl)
        tf = s * k / np.maximum(FTS_K1 + 1 - s, 1e-9)
        return ids, np.maximum(1, np.rint(tf)).astype(np.int32)

    @contextmanager
    def _watching(self, stop: Stop | None) -> Iterator[None]:
        """Abandon any statement run inside the block once `stop` expires (it then raises "interrupted"). The check
        runs on the calling thread between SQLite steps, so nothing can reach a later statement, as a timer calling
        `interrupt()` from another thread could."""
        if stop is None:
            yield
            return
        self.con.set_progress_handler(stop.expired, STOP_CHECK_STEPS)
        try:
            yield
        finally:
            self.con.set_progress_handler(None, 0)

    def match_near(self, words: list[str], distance: int, stop: Stop | None = None
                   ) -> tuple[np.ndarray, np.ndarray, bool]:
        """Items where every distinct word occurs inside one scene, in a stretch of at most `distance` + 2 tokens.

        That is FTS5's own NEAR(p1 ... pm, distance) rule: one position per phrase within a span whose largest minus
        smallest position is at most distance + 1, whatever m is (a repeated phrase shares a position), so the
        candidates are NEAR(words, distance). FTS5 counts the scene-gap token like any other token, so a candidate may
        match only across a gap; see `_settle` for how candidates are decided. Every candidate is decided, so the
        result never depends on how many there are or which ones a filter keeps.

        When `stop` expires first, the answer holds the candidates already decided as matches and leaves out those not
        yet decided: a subset of the full answer, with `complete` False. A statement running at that moment is
        abandoned (the connection stays usable; checked inside a SAVEPOINT in WAL mode).
        """
        wanted = list(dict.fromkeys(words))
        near = max(0, int(distance))
        phrases = " ".join(f'"{w}"' for w in wanted)
        query = f"NEAR({phrases}, {near})" if len(wanted) > 1 else phrases
        rows: list = []
        left_out: set[int] = set()      # candidates not known to match: decided against, or not decided in time
        complete = True
        # One read snapshot for every statement below, as in match_phrase.
        self.con.execute("SAVEPOINT match_near")
        try:
            with self._watching(stop):
                if stop is not None and stop.expired():
                    complete = False
                else:
                    try:
                        rows = self.con.execute("SELECT rowid, bm25(doc) FROM doc WHERE doc MATCH ? ORDER BY bm25(doc)",
                                                (query,)).fetchall()
                    except sqlite3.OperationalError as e:
                        if not was_interrupted(e):
                            raise
                        complete = False
                    if len(wanted) > 1 and rows:
                        left_out, stopped = self._settle({r[0] for r in rows}, phrases, len(wanted), near, stop)
                        complete = not stopped
                        if left_out and complete:
                            dropped, unread = locator.items_without_near_window(self.con, sorted(left_out), wanted,
                                                                                near, stop)
                            left_out, complete = dropped | unread, not unread
        finally:
            self.con.execute("RELEASE match_near")
        rows = [r for r in rows if r[0] not in left_out]
        ids = np.fromiter((r[0] for r in rows), np.int64, len(rows))
        scores = np.fromiter((-r[1] for r in rows), np.float32, len(rows))
        return ids, scores, complete

    def _settle(self, candidates: set[int], phrases: str, m: int, distance: int,
                stop: Stop | None = None) -> tuple[set[int], bool]:
        """The candidates FTS5 cannot settle, to be decided by reading their transcripts, and whether `stop` ended
        the settling early (then the set holds every candidate not yet settled as a match).

        A clump of the words within k that holds a gap is also a clump of the words and a GAP within k, so a candidate
        in NEAR(words, k) and not in NEAR(words GAP, k), for any k up to `distance`, has a gap-free match. k is tried
        as `distance`, then m - 2 + e for the slack e (other tokens among the m words) in SLACK_ORDER, one statement
        per value, until at most READ_BATCH candidates are left (one statement costs about as much as reading that
        many transcripts). Some candidates no step can settle: when every clump, at every k, has a gap inside or right
        beside it, only positions tell a match from a non-match."""
        doubtful = set(candidates)
        gap = f'"{textnorm.GAP}"'
        single = " " not in phrases.replace('" "', "")      # no phrase of several words, which could overlap another
        for k in (distance, *(m - 2 + e for e in SLACK_ORDER if m - 2 + e < distance)):
            if len(doubtful) <= READ_BATCH:
                break
            if stop is not None and stop.expired():
                return doubtful, True
            try:
                if k == distance:      # every candidate is in NEAR(words, k) already: one statement, for the gap
                    doubtful &= self._ids(f"NEAR({phrases} {gap}, {k})")
                elif k == m - 2 and single:       # the words side by side leave no room for a gap: one statement, no gap test
                    doubtful -= self._ids(f"NEAR({phrases}, {k})")
                else:
                    doubtful -= self._ids(f"NEAR({phrases}, {k}) NOT NEAR({phrases} {gap}, {k})")
            except sqlite3.OperationalError as e:
                if not was_interrupted(e):
                    raise
                return doubtful, True
        return doubtful, False

    def _ids(self, query: str) -> set[int]:
        return {r[0] for r in self.con.execute("SELECT rowid FROM doc WHERE doc MATCH ?", (query,))}

    def has_prefix(self, stem: str) -> bool:
        if not stem:
            return False
        upper = stem[:-1] + chr(ord(stem[-1]) + 1)     # the first string after every term that starts with `stem`
        # The stored vocabulary first; a stem it lacks may still start a word newer than the last refresh.
        for table in ("vocab", "temp.doc_terms"):
            if self.con.execute(f"SELECT 1 FROM {table} WHERE term >= ? AND term < ? AND term != ? LIMIT 1",  # noqa: S608 - only fixed names from this file are built into the text; values are bound
                                (stem, upper, textnorm.GAP)).fetchone():
                return True
        return False

    def has_term(self, term: str) -> bool:
        if term == textnorm.GAP:
            return False
        return self.term_docs(term) > 0

    def term_docs(self, term: str) -> int:
        """Items the exact term occurs in, from the stored vocabulary table (see store.refresh_vocab).

        Refresh rule: a count is as fresh as the last vocabulary refresh, which is at most 200 items behind while
        the crawler runs and current when a pass ends. A word missing from the table is asked of the index itself,
        so absent and brand-new words are exact (they have no or a short list of items to read). A count can lag
        after items are removed; it only decides whether a word is rare or known and never changes which items match.
        The vocabulary holds about 234,000 words on a large library, and reading a common word's list from the
        index costs time in proportion to its length."""
        if term == textnorm.GAP:
            return 0
        row = self.con.execute("SELECT docs FROM vocab WHERE term = ?", (term,)).fetchone()
        if row:
            return row[0]
        row = self.con.execute("SELECT doc FROM temp.doc_terms WHERE term = ?", (term,)).fetchone()
        return row[0] if row else 0

    def terms(self, min_docs: int = 1) -> Iterator[tuple[str, int]]:
        cur = self.con.execute("SELECT term, doc FROM temp.doc_terms WHERE doc >= ? AND term != ?",
                               (min_docs, textnorm.GAP))
        yield from map(tuple, cur)

    def doc_count(self) -> int:
        return self.con.execute("SELECT count(*) FROM doc_docsize").fetchone()[0]
