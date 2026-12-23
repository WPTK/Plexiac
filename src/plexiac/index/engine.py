"""The one interface every search engine must implement.

The rest of the app only ever talks to a TextIndex. Today that is SQLite FTS5 (sqlite_engine.py); the documented
fallback is Tantivy. An engine indexes ONE document per item: the item's whole normalised transcript, with
textnorm.GAP tokens between cues that are far apart in time.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterable
from typing import Protocol

import numpy as np

# How long the "words close together" fallback may run before it hands back what it has, and says so. Longer finds
# the rare slow case but holds a worker thread and keeps the person waiting; shorter frees both sooner but leaves
# more answers marked incomplete. Typing is short because the next keystroke makes the answer stale anyway; a
# submitted search is asked for on purpose and may take longer.
NEAR_BUDGET_TYPING_S = 0.5
NEAR_BUDGET_SUBMIT_S = 2.0


class Stop:
    """When a caller wants engine work to end early: its deadline has passed, or its `cancel` event is set (the
    client went away). The budget class is a property of the request and is chosen by the caller, with `typing` or
    `submitted`; engines only ask `expired()`. The deadline runs from the moment the Stop is made."""

    def __init__(self, deadline_s: float | None = None, cancel: threading.Event | None = None):
        self.cancel = cancel if cancel is not None else threading.Event()
        self._deadline = None if deadline_s is None else time.monotonic() + deadline_s

    @classmethod
    def typing(cls, cancel: threading.Event | None = None) -> Stop:
        return cls(NEAR_BUDGET_TYPING_S, cancel)

    @classmethod
    def submitted(cls, cancel: threading.Event | None = None) -> Stop:
        return cls(NEAR_BUDGET_SUBMIT_S, cancel)

    def expired(self) -> bool:
        return self.cancel.is_set() or (self._deadline is not None and time.monotonic() >= self._deadline)


def was_interrupted(exc: sqlite3.Error) -> bool:
    """True for the error SQLite raises when a statement is abandoned because a Stop expired."""
    return isinstance(exc, sqlite3.OperationalError) and "interrupt" in str(exc).lower()


class TextIndex(Protocol):
    def replace(self, item_id: int, text: str) -> None:
        """Index `text` as the document for `item_id`, replacing any earlier one. Runs inside the caller's transaction."""

    def delete(self, item_id: int) -> None:
        """Remove the item's document. Deleting an unknown item is not an error."""

    def match_phrase(self, words: list[str], prefix: bool = False) -> tuple[np.ndarray, np.ndarray]:
        """Items containing the words adjacent and in order (last word as a prefix when `prefix`).
        Returns (item ids, int64) and (occurrences of the phrase in each item, int32), same length, any order."""
        ...

    def match_near(self, words: list[str], distance: int, stop: Stop | None = None
                   ) -> tuple[np.ndarray, np.ndarray, bool]:
        """Items where every distinct word occurs inside one scene, in any order, in a stretch of at most `distance` + 2
        tokens (at most `distance` tokens between the first and the last word, the other query words included).
        Returns (item ids), (a relevance score per item, float32, larger is better) and whether the answer is
        complete: every such item, unless `stop` expired first. Then the items are only ones that do match (a subset
        of the full answer, never a wrong item) and the last value is False."""
        ...

    def has_term(self, term: str) -> bool:
        """True when the exact term occurs anywhere in the index. Answered from the stored vocabulary, so it can be as
        stale as the last vocabulary refresh; a word it lacks is asked of the index itself."""
        ...

    def has_prefix(self, stem: str) -> bool:
        """True when some indexed term starts with `stem` (the GAP token excluded). A vocabulary lookup, not a
        document match. Same freshness as `has_term`."""
        ...

    def term_docs(self, term: str) -> int:
        """The number of items the exact term occurs in (0 when it is not in the index). As fresh as the last
        vocabulary refresh; it can lag after items are removed."""
        ...

    def terms(self, min_docs: int = 1) -> Iterable[tuple[str, int]]:
        """Every indexed term with the number of items it occurs in (the GAP token excluded)."""
        ...

    def doc_count(self) -> int:
        """Number of indexed items."""
        ...
