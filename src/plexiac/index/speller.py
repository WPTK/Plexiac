"""Typo correction against the index's own vocabulary. A word the index knows is never changed."""
from __future__ import annotations

import heapq
import sqlite3
from collections.abc import Iterable, Iterator

import numpy as np
from rapidfuzz import process
from rapidfuzz.distance import OSA

from .engine import TextIndex

MIN_WORD_LEN = 3        # shorter unknown words are left alone: nearly any short string is one edit from many words
SHORT_WORD_LEN = 8      # words shorter than this may be one edit away, longer ones two
RARE_DOCS = 3           # a typed word found in at most this many items may be a misspelling that exists in the library
SUGGEST_RATIO = 50      # ... when a neighbour is in at least this many times as many items
SUGGEST_MIN_DOCS = 20   # ... and in at least this many items


_MUL, _MIX, _MASK = 1_000_003, 0x9E3779B97F4A7C15, (1 << 64) - 1


def _max_dist(typed_len: int) -> int:
    return 1 if typed_len < SHORT_WORD_LEN else 2


def _reaches(dist: int, length: int) -> bool:
    """Whether any typed word looked up at `dist` edits can be near a term of this length."""
    return any(_max_dist(n) == dist and n >= MIN_WORD_LEN for n in range(length - dist, length + dist + 1))


def _parts(length: int, dist: int) -> list[tuple[int, int]]:
    """`dist + 1` nearly equal slices of a term of `length` letters; none for a term too short to be in reach."""
    if length <= dist:
        return []
    return [(length * i // (dist + 1), length * (i + 1) // (dist + 1)) for i in range(dist + 1)]


def _seed(dist: int, length: int, part: int) -> int:
    return (length * 16 + dist * 4 + part) * _MIX & _MASK


def _key(seed: int, piece: str) -> int:
    h = seed
    for char in piece:
        h = (h * _MUL + ord(char)) & _MASK
    return (h * _MIX & _MASK) >> 32


class Speller:
    """Terms with their item counts, behind a partition index so a lookup reads only the words that can be near.

    A word within `dist` edits of the typed one, cut into `dist + 1` parts, has a part that no substitution, insertion,
    deletion or inner swap touched. That part is in the typed word, moved by at most `dist` places; only a swap of two
    neighbours across one of its ends can have changed its first or last letter. So each term is filed under its parts,
    a lookup asks for every such reading of the typed word, and the terms found are measured. Keys are 32-bit hashes:
    a collision only adds a word to measure."""

    def __init__(self, terms: Iterable[tuple[str, int]]):
        self._words: list[str] = []
        counts: list[int] = []
        for term, docs in terms:    # the pairs are not kept: that many tuples set off full garbage collections
            self._words.append(term)
            counts.append(docs)
        self._docs = np.asarray(counts, np.int32)
        lengths = np.fromiter(map(len, self._words), np.int64, len(self._words))
        by_len = np.argsort(lengths, kind="stable")
        filed = [np.empty(0, np.uint64)]                               # key in the high half, word number in the low
        for length, count in zip(*(a.tolist() for a in np.unique(lengths, return_counts=True)), strict=True):
            members, by_len = by_len[:count], by_len[count:]
            dists = [d for d in (1, 2) if _reaches(d, length)]
            if not dists:
                continue
            letters = "".join([self._words[i] for i in members.tolist()]).encode("utf-32-le", "surrogatepass")
            codes = np.frombuffer(letters, "<u4").reshape(count, length)
            for dist in dists:
                for part, (start, end) in enumerate(_parts(length, dist)):
                    h = np.full(count, _seed(dist, length, part), np.uint64)
                    for column in range(start, end):
                        h = h * np.uint64(_MUL) + codes[:, column]      # wraps at 64 bits, as _key does
                    h = h * np.uint64(_MIX) >> np.uint64(32)
                    filed.append(h << np.uint64(32) | members.astype(np.uint64))
        entries = np.concatenate(filed)
        entries.sort()
        self._keys = (entries >> np.uint64(32)).astype(np.uint32)
        self._ids = entries.astype(np.uint32).astype(np.int32)          # the low half

    @classmethod
    def load(cls, con: sqlite3.Connection, min_docs: int = 2) -> Speller:
        """Build from the vocab table, keeping terms found in at least `min_docs` items so a typo that occurs in
        one subtitle file is never offered."""
        cur = con.execute("SELECT term, docs FROM vocab WHERE docs >= ?", (min_docs,))
        return cls((r[0], r[1]) for r in cur)

    def __len__(self) -> int:
        return len(self._words)

    def _near_ids(self, word: str, dist: int) -> np.ndarray:
        """Every term within `dist` edits of `word` (and some that are not)."""
        n = len(word)
        probes: set[int] = set()
        for length in range(n - dist, n + dist + 1):
            delta = n - length
            shifts = [s for s in range(-dist, dist + 1) if abs(s) + abs(delta - s) <= dist]
            for part, (start, end) in enumerate(_parts(length, dist)):
                seed, size = _seed(dist, length, part), end - start
                for at in (start + s for s in shifts):
                    if at < 0 or at + size > n:
                        continue
                    piece = word[at:at + size]
                    heads = [piece[0]]
                    if start and at:
                        heads.append(word[at - 1])                  # swapped with the letter before the part
                    for head in heads:
                        read = head + piece[1:]
                        probes.add(_key(seed, read))
                        if end < length and at + size < n:          # swapped with the letter after the part
                            probes.add(_key(seed, read[:-1] + word[at + size]))
        wanted = np.fromiter(probes, np.uint32, len(probes))
        spans = zip(self._keys.searchsorted(wanted, "left").tolist(),
                    self._keys.searchsorted(wanted, "right").tolist(), strict=True)
        found = [self._ids[lo:hi] for lo, hi in spans if hi > lo]
        return np.unique(np.concatenate(found)) if found else self._ids[:0]

    def suggest(self, word: str, limit: int = 3, min_docs: int = 0) -> list[str]:
        """Terms within edit distance 1 (words under 8 letters) or 2, closest first, then most common. With
        `min_docs`, only terms found in at least that many items."""
        if len(word) < MIN_WORD_LEN:
            return []
        max_dist = _max_dist(len(word))
        ids = self._near_ids(word, max_dist)
        ids = ids[self._docs[ids] >= min_docs]
        words = [self._words[i] for i in ids.tolist()]
        found = [(int(dist), -int(self._docs[ids[at]]), term)
                 for term, dist, at in process.extract(word, words, scorer=OSA.distance, score_cutoff=max_dist,
                                                       limit=None)
                 if dist > 0]
        return [term for _, _, term in heapq.nsmallest(limit, found)]


def did_you_mean(words: list[str], engine: TextIndex, speller: Speller) -> tuple[list[str], list[dict[str, str]]] | None:
    """A suggested spelling of a query whose words all exist in the index, never applied by itself. A word found in at
    most RARE_DOCS items is swapped for its closest neighbour (the usual edit distance) found in at least
    SUGGEST_MIN_DOCS items and SUGGEST_RATIO times as many as the typed word. Returns (the words, the swaps) or None."""
    out, changes = list(words), []
    for i, word in enumerate(words):
        docs = engine.term_docs(word)
        if not 0 < docs <= RARE_DOCS:
            continue            # unknown words are the normal correction path's; common words are never doubted
        better = speller.suggest(word, 1, min_docs=max(SUGGEST_MIN_DOCS, SUGGEST_RATIO * docs))
        if better:
            out[i] = better[0]
            changes.append({"from": word, "to": better[0]})
    return (out, changes) if changes else None


def candidates(words: list[str], engine: TextIndex, speller: Speller, cap: int = 10) -> Iterator[list[str]]:
    """Corrected versions of the query, best first, at most `cap`. Known words stay as they are; each unknown
    word is replaced by one of its suggestions. Nothing is yielded when an unknown word has no suggestion."""
    options: list[list[str]] = []
    any_unknown = False
    for word in words:
        known = engine.has_term(word)
        any_unknown |= not known
        options.append([word] if known else speller.suggest(word))
        if not options[-1]:
            return
    if not any_unknown:
        return  # nothing to correct
    # Best-first over choices: a state is the rank picked for each word; cost is the sum of ranks.
    start = tuple([0] * len(options))
    heap = [(0, start)]
    seen = {start}
    emitted = 0
    while heap and emitted < cap:
        cost, state = heapq.heappop(heap)
        yield [options[i][r] for i, r in enumerate(state)]
        emitted += 1
        for i, r in enumerate(state):
            if r + 1 < len(options[i]):
                nxt = (*state[:i], r + 1, *state[i + 1:])
                if nxt not in seen:
                    seen.add(nxt)
                    heapq.heappush(heap, (cost + 1, nxt))
