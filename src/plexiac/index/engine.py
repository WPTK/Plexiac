"""The one interface every search engine must implement.

The rest of the app only ever talks to a TextIndex. Today that is SQLite FTS5 (sqlite_engine.py); the documented
fallback is Tantivy. An engine indexes ONE document per item: the item's whole normalised transcript, with
textnorm.GAP tokens between cues that are far apart in time.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol

import numpy as np


class TextIndex(Protocol):
    def replace(self, item_id: int, text: str) -> None:
        """Index `text` as the document for `item_id`, replacing any earlier one. Runs inside the caller's transaction."""

    def delete(self, item_id: int) -> None:
        """Remove the item's document. Deleting an unknown item is not an error."""

    def match_phrase(self, words: list[str], prefix: bool = False) -> tuple[np.ndarray, np.ndarray]:
        """Items containing the words adjacent and in order (last word as a prefix when `prefix`).
        Returns (item ids, int64) and (occurrences of the phrase in each item, int32), same length, any order."""

    def match_near(self, words: list[str], distance: int) -> tuple[np.ndarray, np.ndarray]:
        """Items where every distinct word occurs inside one scene, in any order, in a stretch of at most `distance` + 2
        tokens (at most `distance` tokens between the first and the last word, the other query words included).
        Returns (item ids) and (a relevance score per item, float32, larger is better): every such item."""

    def has_term(self, term: str) -> bool:
        """True when the exact term occurs anywhere in the index. Answered from the stored vocabulary, so it can be as
        stale as the last vocabulary refresh; a word it lacks is asked of the index itself."""

    def has_prefix(self, stem: str) -> bool:
        """True when some indexed term starts with `stem` (the GAP token excluded). A vocabulary lookup, not a
        document match. Same freshness as `has_term`."""

    def term_docs(self, term: str) -> int:
        """The number of items the exact term occurs in (0 when it is not in the index). As fresh as the last
        vocabulary refresh; it can lag after items are removed."""

    def terms(self, min_docs: int = 1) -> Iterable[tuple[str, int]]:
        """Every indexed term with the number of items it occurs in (the GAP token excluded)."""

    def doc_count(self) -> int:
        """Number of indexed items."""
