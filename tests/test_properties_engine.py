"""Property tests for the search engine and the cue locator, each checked against a plain Python reference over token
lists. A corpus is a few items of a few tokens from a tiny vocabulary, so phrases, prefixes, repeats and scene gaps
all happen often. Hypothesis shrinks a failure to the smallest corpus and query that show it."""
from __future__ import annotations

import pytest

pytest.importorskip("hypothesis")
from contextlib import contextmanager

from hypothesis import given
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from plexiac import db
from plexiac.index import locator, sqlite_engine
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import GAP, _load, add_item, add_library, index, reference, say

VOCAB = ["a", "ab", "abc", "b", "ba", "c"]    # "a" starts three of them, so a prefix query is not just an exact one
MAX_TOKENS = 40       # counts are exact up to here (also held on random documents of 200 tokens when this was written)

tokens = st.sampled_from([*VOCAB, GAP])
docs = st.lists(st.lists(tokens, max_size=MAX_TOKENS), min_size=1, max_size=6)
phrase = st.lists(st.sampled_from(VOCAB), min_size=1, max_size=3)
near_words = st.lists(st.sampled_from(VOCAB), min_size=2, max_size=4)


@contextmanager
def engine_on(corpus: list[list[str]]):
    con = db.connect(":memory:")
    db.migrate(con)
    try:
        _load(con, corpus)
        yield con, SqliteTextIndex(con)
    finally:
        con.close()


def runs(toks: list[str], words: list[str], prefix: bool) -> int:
    """How many times the word run occurs, overlapping runs included; the last word is a stem when `prefix`."""
    n = len(words)
    count = 0
    for i in range(len(toks) - n + 1):
        part = toks[i:i + n]
        if part[:-1] == words[:-1] and (part[-1].startswith(words[-1]) if prefix else part[-1] == words[-1]):
            count += part[-1] != GAP
    return count


def expected_phrase(corpus, words, prefix):
    return {i: c for i, toks in enumerate(corpus, 1) if (c := runs(toks, words, prefix))}


@given(corpus=docs, words=phrase, prefix=st.booleans())
def test_phrase_and_prefix_match_the_reference(corpus, words, prefix):
    with engine_on(corpus) as (_, engine):
        ids, counts = engine.match_phrase(words, prefix)
    assert dict(zip(map(int, ids), map(int, counts), strict=True)) == expected_phrase(corpus, words, prefix)


@given(corpus=docs, words=near_words, distance=st.integers(0, 8), read_batch=st.sampled_from([0, None]))
def test_near_matches_the_reference(corpus, words, distance, read_batch):
    """`read_batch` 0 makes the engine settle everything FTS5 can before reading any transcript; the default decides
    these small corpora by reading them. The locator's own check of the same rule is held to the same answer."""
    saved = sqlite_engine.READ_BATCH
    if read_batch is not None:
        sqlite_engine.READ_BATCH = read_batch
    try:
        with engine_on(corpus) as (con, engine):
            got = {int(i) for i in engine.match_near(words, distance)[0]}
            everything = list(range(1, len(corpus) + 1))
            dropped, unread = locator.items_without_near_window(con, everything, words, distance)
            assert not unread                                   # no time limit was given, so every transcript is read
            located = set(everything) - dropped
    finally:
        sqlite_engine.READ_BATCH = saved
    expected = {i for i, toks in enumerate(corpus, 1) if reference(toks, words, distance)}
    assert got == expected
    assert located == expected


@given(corpus=docs, words=phrase, prefix=st.booleans())
def test_locator_count_matches_the_reference(corpus, words, prefix):
    with engine_on(corpus) as (con, _):
        for i, toks in enumerate(corpus, 1):
            total, _found = locator.locate(con, i, words, prefix=prefix, max_span=None)
            assert total == runs(toks, words, prefix)


cue_lines = st.lists(st.lists(st.sampled_from(VOCAB), min_size=1, max_size=5).map(" ".join), min_size=1, max_size=8)


@given(lines=cue_lines, words=phrase, prefix=st.booleans(), distance=st.integers(0, 6))
def test_occurrences_are_in_order_and_inside_the_item(lines, words, prefix, distance):
    """Every place the locator returns is a real span of cues, with its start before its end, in transcript order."""
    con = db.connect(":memory:")
    db.migrate(con)
    try:
        engine = SqliteTextIndex(con)
        item = add_item(con, add_library(con), "Film")
        cues = say(*lines)
        index(con, engine, item, cues)
        seqs = {c.seq for c in cues}
        for total, found in (locator.locate(con, item, words, prefix=prefix, max_span=None),
                             locator.locate_near(con, item, [*words, "c"], distance)):
            assert len(found) <= total
            assert [o.seq for o in found] == sorted(o.seq for o in found)
            for o in found:
                assert o.start_ms <= o.end_ms
                assert o.seq in seqs and o.seq <= o.seq_end <= max(seqs)
                assert [c.seq for c in o.cues] == list(range(o.seq, o.seq_end + 1))
    finally:
        con.close()


def test_phrase_counts_stay_exact_to_the_documented_boundary():
    """The engine solves a count from a bm25 score and says very large counts drift. This pins where: a document of 200
    tokens that is one repeated word still counts exactly. If it ever drifts, MAX_TOKENS above is the safe size."""
    corpus = [["a"] * 200, ["b"] * 3 + ["a"] * 5]
    with engine_on(corpus) as (_, engine):
        ids, counts = engine.match_phrase(["a"])
    assert dict(zip(map(int, ids), map(int, counts), strict=True)) == {1: 200, 2: 5}


class EngineFollowsChurn(RuleBasedStateMachine):
    """Items are replaced and deleted at random; after every step the engine still answers as the reference does over
    the live items. Deleting from a contentless FTS5 table leaves its statistics stale, which the count recovery has
    to survive."""

    def __init__(self):
        super().__init__()
        self.con = db.connect(":memory:")
        db.migrate(self.con)
        self.engine = SqliteTextIndex(self.con)
        self.live: dict[int, list[str]] = {}

    def teardown(self):
        self.con.close()

    @rule(item=st.integers(1, 5), toks=st.lists(tokens, max_size=MAX_TOKENS))
    def replace(self, item, toks):
        norm = " " + " ".join(toks) + " "
        self.engine.replace(item, norm)
        self.con.execute("DELETE FROM transcript WHERE item_id = ?", (item,))
        self.con.execute("INSERT INTO transcript(item_id, norm, starts, seqs) VALUES (?, ?, x'', x'')", (item, norm))
        self.live[item] = toks

    @rule(item=st.integers(1, 5))
    def delete(self, item):
        self.engine.delete(item)
        self.con.execute("DELETE FROM transcript WHERE item_id = ?", (item,))
        self.live.pop(item, None)

    @invariant()
    def answers_follow_the_live_items(self):
        for words, prefix in ((["a"], False), (["a"], True), (["ab", "c"], False), (["b", "a"], True)):
            ids, counts = self.engine.match_phrase(words, prefix)
            got = dict(zip(map(int, ids), map(int, counts), strict=True))
            want = {i: c for i, toks in self.live.items() if (c := runs(toks, words, prefix))}
            assert got == want
        for words, distance in ((["a", "b"], 1), (["ab", "c", "a"], 3)):
            got = {int(i) for i in self.engine.match_near(words, distance)[0]}
            assert got == {i for i, toks in self.live.items() if reference(toks, words, distance)}


test_engine_follows_churn = EngineFollowsChurn.TestCase
