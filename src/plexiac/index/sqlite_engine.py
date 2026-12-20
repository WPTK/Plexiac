"""The TextIndex implementation on SQLite FTS5 (the `doc` table from db.py)."""
from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterator

import numpy as np

from .. import textnorm
from . import locator

# FTS5's built-in bm25() constants. They cannot be changed, which is why ranking is redone in search.py.
FTS_K1 = 1.2
FTS_B = 0.75
NEAR_VERIFY_LIMIT = 300   # most candidates of a near query whose transcript is read; the rest are dropped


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

    def match_near(self, words: list[str], distance: int,
                   verify_limit: int = NEAR_VERIFY_LIMIT) -> tuple[np.ndarray, np.ndarray, bool]:
        """Items with all the words within `distance` tokens, in any order, inside one scene.

        FTS5's NEAR counts the scene-gap token like any other token, so it can match across a gap. Each candidate is
        therefore checked against the stored transcript, and kept only when at least one gap-free window exists.
        A query of common words matches nearly every item, so candidates are taken best score first and at most
        `verify_limit` of them are read; the rest are dropped and the third value (a lower bound) is True.
        """
        phrases = " ".join(f'"{w}"' for w in words)
        query = f"NEAR({phrases}, {max(0, int(distance))})" if len(words) > 1 else phrases
        rows = self.con.execute("SELECT rowid, bm25(doc) FROM doc WHERE doc MATCH ? ORDER BY bm25(doc)",
                                (query,)).fetchall()
        lower_bound = False
        if len(words) > 1 and rows:
            stored = {r[0] for r in self.con.execute("SELECT item_id FROM transcript")}
            kept, reads = [], 0
            for r in rows:
                if r[0] not in stored:
                    kept.append(r)
                    continue
                if reads >= verify_limit:
                    lower_bound = True
                    break
                reads += 1
                if locator.has_near_window(self.con, r[0], words, distance):
                    kept.append(r)
            rows = kept
        ids = np.fromiter((r[0] for r in rows), np.int64, len(rows))
        scores = np.fromiter((-r[1] for r in rows), np.float32, len(rows))
        return ids, scores, lower_bound

    def has_term(self, term: str) -> bool:
        if term == textnorm.GAP:
            return False
        return self.con.execute("SELECT 1 FROM temp.doc_terms WHERE term = ?", (term,)).fetchone() is not None

    def term_docs(self, term: str) -> int:
        if term == textnorm.GAP:
            return 0
        row = self.con.execute("SELECT doc FROM temp.doc_terms WHERE term = ?", (term,)).fetchone()
        return row[0] if row else 0

    def terms(self, min_docs: int = 1) -> Iterator[tuple[str, int]]:
        cur = self.con.execute("SELECT term, doc FROM temp.doc_terms WHERE doc >= ? AND term != ?",
                               (min_docs, textnorm.GAP))
        yield from map(tuple, cur)

    def doc_count(self) -> int:
        return self.con.execute("SELECT count(*) FROM doc_docsize").fetchone()[0]
