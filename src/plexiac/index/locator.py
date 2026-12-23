"""From items to exact cues: find a query inside an item's normalised transcript and map it back to cues."""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterator

import numpy as np

from .. import textnorm
from ..models import CueText, Occurrence
from . import timing
from .engine import Stop, was_interrupted


class _Transcript:
    """One item's transcript row plus what is needed to turn a character range into cues and times."""

    def __init__(self, con: sqlite3.Connection, item_id: int):
        row = con.execute("SELECT norm, starts, seqs FROM transcript WHERE item_id = ?", (item_id,)).fetchone()
        self.con, self.item_id = con, item_id
        self.norm: str = row["norm"] if row else ""
        self.starts = np.frombuffer(row["starts"], "<i4") if row else np.empty(0, "<i4")
        self.seqs = np.frombuffer(row["seqs"], "<i4") if row else np.empty(0, "<i4")
        self.offset_ms = timing.item_offset(con, item_id)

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
            f"SELECT seq, start_ms, end_ms, text FROM cue WHERE item_id = ? AND seq IN ({marks})",  # noqa: S608 - only '?' marks are built into the text; values are bound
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
                cues.append(CueText(s, timing.shown(rows[s]["start_ms"], self.offset_ms),
                                    timing.shown(rows[s]["end_ms"], self.offset_ms), text, tuple(marks)))
                joined += [(a + shift, b + shift) for a, b in marks]
                shift += textnorm.utf16_offset(text, len(text)) + 1      # the joining space
            out.append(Occurrence(seq=seqs[0], seq_end=seqs[-1], start_ms=timing.shown(first["start_ms"], self.offset_ms),
                                  end_ms=timing.shown(last["end_ms"], self.offset_ms), text=" ".join(texts),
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


def _near_windows(norm: str, words: list[str], distance: int) -> Iterator[tuple[int, int]]:
    """The (first character, last character) of each near window in a normalised transcript, in order. A wanted word
    may be a phrase of several. Only the wanted ones and GAP tokens are visited (one regex scan), and windows are
    produced as they are found, so a caller that needs just one stops reading there."""
    wanted = set(words)       # a repeated one is needed only once, as in the engine's NEAR query
    if any(" " in w for w in wanted):
        yield from _phrase_windows(norm, wanted, distance)
        return
    pattern = re.compile(" (" + "|".join(map(re.escape, sorted(wanted))) + "|" + re.escape(textnorm.GAP) + ")(?= )")
    max_tokens = distance + 2               # the near rule, FTS5's NEAR: first to last word at most distance + 2 tokens
    hits: list[tuple[int, str, int]] = []   # in the current scene: (token index, word, first character) of each hit
    have: dict[str, int] = {}
    left = 0
    token, counted = -1, 0                  # index of the token at `counted`, kept by counting the spaces before it
    for m in pattern.finditer(norm):
        token += norm.count(" ", counted, m.start() + 1)
        counted = m.start() + 1
        word = m.group(1)
        if word == textnorm.GAP:
            hits, have, left = [], {}, 0     # a window never spans a scene gap
            continue
        hits.append((token, word, counted))
        have[word] = have.get(word, 0) + 1
        while len(have) == len(wanted):
            while have[hits[left][1]] > 1:       # drop a repeat at the left edge so the window is the tightest
                have[hits[left][1]] -= 1
                left += 1
            if token - hits[left][0] + 1 <= max_tokens:
                yield hits[left][2], counted + len(word) - 1
                have, left = {}, len(hits)       # the next window starts after this one
                break
            del have[hits[left][1]]
            left += 1


def _phrase_windows(norm: str, words: set[str], distance: int) -> Iterator[tuple[int, int]]:
    """`_near_windows` when a wanted one is a phrase: the same windows, with more work at every hit."""
    wanted = sorted(words, key=len, reverse=True)
    length = {w: w.count(" ") + 1 for w in wanted}
    # the longest that starts at a place is found; the shorter ones starting there are its beginnings
    also = {w: [v for v in wanted if (w + " ").startswith(v + " ")] for w in wanted}
    pattern = re.compile(" (?=(" + "|".join(map(re.escape, [*wanted, textnorm.GAP])) + ") )")
    last: dict[str, tuple[int, int, int]] = {}   # in the current scene: word -> (token index, first and last character)
    token, counted = -1, 0                  # index of the token at `counted`, kept by counting the spaces before it
    for m in pattern.finditer(norm):
        token += norm.count(" ", counted, m.start() + 1)
        counted = m.start() + 1
        if m.group(1) == textnorm.GAP:
            last = {}                        # a window never spans a scene gap
            continue
        for word in also[m.group(1)]:
            last[word] = (token, counted, counted + len(word) - 1)
            # FTS5's NEAR rule: from the end of each to the start of the latest, at most `distance` tokens between
            if len(last) == len(wanted) and all(token - (at + length[w]) <= distance for w, (at, _, _) in last.items()):
                yield min(v[1] for v in last.values()), max(v[2] for v in last.values())
                last = {}                    # the next window starts after this one
                break


def items_without_near_window(con: sqlite3.Connection, item_ids: list[int], words: list[str], distance: int,
                              stop: Stop | None = None) -> tuple[set[int], set[int]]:
    """Of `item_ids`, those whose stored transcript has no gap-free near window, read in one query, and those not
    read because `stop` expired first: (dropped, unread). An item with no transcript row is not dropped. The stop is
    asked before every transcript, and a statement it interrupts ends the read the same way."""
    dropped: set[int] = set()
    seen: set[int] = set()
    try:
        rows = con.execute("SELECT item_id, norm FROM transcript WHERE item_id IN (SELECT value FROM json_each(?))",
                           (json.dumps(item_ids),))
        for item_id, norm in rows:
            if stop is not None and stop.expired():
                return dropped, set(item_ids) - seen
            seen.add(item_id)
            if next(_near_windows(norm, words, distance), None) is None:
                dropped.add(item_id)
    except sqlite3.OperationalError as e:
        if not was_interrupted(e):
            raise
        return dropped, set(item_ids) - seen
    return dropped, set()


def locate_near(con: sqlite3.Connection, item_id: int, words: list[str], distance: int,
                limit: int = 50) -> tuple[int, list[Occurrence]]:
    """Windows where every distinct word occurs, in any order, in a stretch of at most `distance` + 2 tokens (the rule
    SqliteTextIndex.match_near matches items by). Windows do not overlap and never span a scene gap; each is the
    shortest stretch from one wanted word to another that holds every word."""
    t = _Transcript(con, item_id)
    windows = list(_near_windows(t.norm, words, distance))
    if not windows:
        return 0, []
    first = t.cue_index(np.array([w[0] for w in windows]))
    last = t.cue_index(np.array([w[1] for w in windows]))
    spans = [(int(a), int(b)) for a, b in zip(first, last, strict=True)]
    return len(spans), t.occurrences(spans[:limit], words, near=True)
