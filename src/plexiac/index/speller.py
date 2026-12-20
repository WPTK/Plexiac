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


class Speller:
    """Terms grouped by length (an edit can only change the length by its distance), each with its item count."""

    def __init__(self, terms: Iterable[tuple[str, int]]):
        by_len: dict[int, tuple[list[str], list[int]]] = {}
        for term, docs in terms:
            words, counts = by_len.setdefault(len(term), ([], []))
            words.append(term)
            counts.append(docs)
        self._words = {n: w for n, (w, _) in by_len.items()}
        self._docs = {n: np.asarray(c, np.int32) for n, (_, c) in by_len.items()}

    @classmethod
    def load(cls, con: sqlite3.Connection, min_docs: int = 2) -> Speller:
        """Build from the vocab table, keeping terms found in at least `min_docs` items so a typo that occurs in
        one subtitle file is never offered."""
        cur = con.execute("SELECT term, docs FROM vocab WHERE docs >= ?", (min_docs,))
        return cls((r[0], r[1]) for r in cur)

    def __len__(self) -> int:
        return sum(len(w) for w in self._words.values())

    def suggest(self, word: str, limit: int = 3) -> list[str]:
        """Terms within edit distance 1 (words under 8 letters) or 2, closest first, then most common."""
        if len(word) < MIN_WORD_LEN:
            return []
        max_dist = 1 if len(word) < SHORT_WORD_LEN else 2
        found: list[tuple[int, int, str]] = []
        for n in range(len(word) - max_dist, len(word) + max_dist + 1):
            words = self._words.get(n)
            if not words:
                continue
            for term, dist, idx in process.extract(word, words, scorer=OSA.distance, score_cutoff=max_dist,
                                                    limit=None):
                if dist > 0:
                    found.append((int(dist), -int(self._docs[n][idx]), term))
        return [term for _, _, term in heapq.nsmallest(limit, found)]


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
    start = (0,) * len(options)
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
