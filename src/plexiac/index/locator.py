"""From items to exact cues: find a query inside an item's normalised transcript and map it back to cues."""
from __future__ import annotations

import sqlite3

import numpy as np

from .. import textnorm
from ..models import CueText, Occurrence


class _Transcript:
    """One item's transcript row plus what is needed to turn a character range into cues and times."""

    def __init__(self, con: sqlite3.Connection, item_id: int):
        row = con.execute("SELECT norm, starts, seqs FROM transcript WHERE item_id = ?", (item_id,)).fetchone()
        self.con, self.item_id = con, item_id
        self.norm: str = row["norm"] if row else ""
        self.starts = np.frombuffer(row["starts"], "<i4") if row else np.empty(0, "<i4")
        self.seqs = np.frombuffer(row["seqs"], "<i4") if row else np.empty(0, "<i4")
        off = con.execute("SELECT sub_offset_ms FROM item WHERE id = ?", (item_id,)).fetchone()
        self.offset_ms = off[0] if off else 0

    def cue_index(self, char_pos: np.ndarray) -> np.ndarray:
        """Index (into starts and seqs) of the cue each character position falls in."""
        return np.searchsorted(self.starts, char_pos, side="right") - 1

    def occurrences(self, spans: list[tuple[int, int]], words: list[str], *, prefix: bool = False,
                    near: bool = False) -> list[Occurrence]:
        """Build Occurrences for (first cue index, last cue index) pairs, reading the cue rows once. `words` is
        what was searched; it is used to mark the matched stretches in the cue text."""
        wanted = sorted({int(s) for a, b in spans for s in self.seqs[a:b + 1]})
        if not wanted:
            return []   # an item that vanished or was re-indexed since the caller looked: nothing to place
        marks = ",".join("?" * len(wanted))
        rows = {r["seq"]: r for r in self.con.execute(
            f"SELECT seq, start_ms, end_ms, text FROM cue WHERE item_id = ? AND seq IN ({marks})",
            (self.item_id, *wanted))}
        out = []
        for a, b in spans:
            seqs = [int(s) for s in self.seqs[a:b + 1]]
            if any(s not in rows for s in seqs):   # the item was re-indexed between reading its transcript and its cues
                continue
            first, last = rows[seqs[0]], rows[seqs[-1]]
            texts = [rows[s]["text"] for s in seqs]
            per_cue = textnorm.find_marks(texts, words, prefix=prefix, near=near)
            cues, joined, shift = [], [], 0
            for s, text, marks in zip(seqs, texts, per_cue, strict=True):
                cues.append(CueText(s, rows[s]["start_ms"] + self.offset_ms, rows[s]["end_ms"] + self.offset_ms,
                                    text, tuple(marks)))
                joined += [(a + shift, b + shift) for a, b in marks]
                shift += textnorm.utf16_offset(text, len(text)) + 1      # the joining space
            out.append(Occurrence(seq=seqs[0], seq_end=seqs[-1], start_ms=first["start_ms"] + self.offset_ms,
                                  end_ms=last["end_ms"] + self.offset_ms, text=" ".join(texts),
                                  marks=tuple(joined), cues=tuple(cues)))
        return out


def locate(con: sqlite3.Connection, item_id: int, words: list[str], *, prefix: bool = False, max_span: int | None = 3,
           limit: int = 50) -> tuple[int, list[Occurrence]]:
    """Every place the word run occurs in the item: (how many, the first `limit` of them).

    A match that runs across more than `max_span` cues is rejected (None: no limit). GAP tokens cannot be inside a match
    because query words never contain one."""
    t = _Transcript(con, item_id)
    needle = " " + " ".join(words) + ("" if prefix else " ")
    found: list[tuple[int, int]] = []      # (first character, last character) of each match
    at = t.norm.find(needle)
    while at != -1:
        end = t.norm.find(" ", at + len(needle) if prefix else at + len(needle) - 1)
        found.append((at + 1, end - 1))
        at = t.norm.find(needle, at + 1)   # one step on, so overlapping matches ("a a" in "a a a") count
    if not found:
        return 0, []
    first = t.cue_index(np.array([f[0] for f in found]))
    last = t.cue_index(np.array([f[1] for f in found]))
    spans = [(int(a), int(b)) for a, b in zip(first, last, strict=True) if max_span is None or b - a + 1 <= max_span]
    return len(spans), t.occurrences(spans[:limit], words, prefix=prefix)


def _near_windows(norm: str, words: list[str], distance: int) -> list[tuple[int, int]]:
    """The (first character, last character) of each near window in a normalised transcript."""
    wanted = set(words)       # shortcut: a repeated query word is needed only once, when to match FTS5's NEAR
    tokens = norm.split(" ")[1:-1]
    char = 1
    scenes: list[list[tuple[int, str, int]]] = [[]]   # per scene: (token index, word, first character) of each hit
    for i, token in enumerate(tokens):
        if token == textnorm.GAP:
            scenes.append([])      # a window never spans a scene gap
        elif token in wanted:
            scenes[-1].append((i, token, char))
        char += len(token) + 1
    max_tokens = len(wanted) + distance     # FTS5: at most `distance` other tokens between the words
    windows: list[tuple[int, int]] = []
    for hits in scenes:
        left = 0
        have: dict[str, int] = {}
        for right, (pos, word, _) in enumerate(hits):
            have[word] = have.get(word, 0) + 1
            while len(have) == len(wanted):
                while have[hits[left][1]] > 1:       # drop a repeat at the left edge so the window is the tightest
                    have[hits[left][1]] -= 1
                    left += 1
                if pos - hits[left][0] + 1 <= max_tokens:
                    windows.append((hits[left][2], hits[right][2] + len(hits[right][1]) - 1))
                    have, left = {}, right + 1       # the next window starts after this one
                    break
                del have[hits[left][1]]
                left += 1
    return windows


def has_near_window(con: sqlite3.Connection, item_id: int, words: list[str], distance: int) -> bool:
    """True when the item has at least one gap-free near window. Reads only the normalised transcript."""
    row = con.execute("SELECT norm FROM transcript WHERE item_id = ?", (item_id,)).fetchone()
    return bool(row) and bool(_near_windows(row[0], words, distance))


def locate_near(con: sqlite3.Connection, item_id: int, words: list[str], distance: int,
                limit: int = 50) -> tuple[int, list[Occurrence]]:
    """Windows where all the words occur within `distance` tokens of each other, in any order. Windows do not
    overlap and never span a scene gap; each is the shortest stretch from one wanted word to another that
    holds every word."""
    t = _Transcript(con, item_id)
    windows = _near_windows(t.norm, words, distance)
    if not windows:
        return 0, []
    first = t.cue_index(np.array([w[0] for w in windows]))
    last = t.cue_index(np.array([w[1] for w in windows]))
    spans = [(int(a), int(b)) for a, b in zip(first, last, strict=True)]
    return len(spans), t.occurrences(spans[:limit], words, near=True)
