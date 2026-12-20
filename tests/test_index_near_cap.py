"""The near fallback is exact: filtering never loses an item, facet counts agree with the filtered results, and
transcripts are read only for candidates the FTS5 steps leave undecided."""
from __future__ import annotations

import time

import pytest

from plexiac import db
from plexiac.index import sqlite_engine
from plexiac.index.search import Searcher
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import add_item, add_library, index, say

N_ITEMS = 3000
N_STRONG = 400      # more strong candidates than any fixed verification budget would cover


@pytest.fixture
def corpus(con):
    engine = SqliteTextIndex(con)
    lib = add_library(con)
    for i in range(N_ITEMS):
        item = add_item(con, lib, f"Item {i}")
        index(con, engine, item, say(f"the dog sat {i}", "and you went home"))
    con.commit()
    return engine


def _reads(con, fn):
    seen: list[str] = []
    con.set_trace_callback(lambda s: seen.append(s) if "FROM transcript" in s else None)
    t0 = time.perf_counter()
    out = fn()
    ms = (time.perf_counter() - t0) * 1000
    con.set_trace_callback(None)
    return out, len(seen), ms


def test_candidates_that_cannot_straddle_a_gap_are_kept_without_reading_them(con, corpus):
    (ids, _), reads, ms = _reads(con, lambda: corpus.match_near(["the", "you"], 12))
    print(f"near: {reads} transcript queries, {ms:.0f} ms, {len(ids)} items kept")
    assert len(ids) == N_ITEMS and reads == 0


class _Counting:
    """A connection that counts FTS5 statements and transcript rows read through it."""

    def __init__(self, con):
        self._con, self.fts, self.transcripts = con, 0, 0

    def execute(self, sql, params=()):
        cur = self._con.execute(sql, params)
        self.fts += "MATCH" in sql
        if "FROM transcript" in sql:
            rows = cur.fetchall()
            self.transcripts += len(rows)
            return iter(rows)
        return cur


def _three_word_items(con, n, *lines, pause_ms):
    engine = SqliteTextIndex(con)
    lib = add_library(con)
    for i in range(n):
        index(con, engine, add_item(con, lib, f"Item {i}"), say(*lines, pause_ms=pause_ms))
    con.commit()


def test_spread_words_next_to_a_scene_gap_are_settled_without_reading_transcripts(con):
    """Three words two tokens apart, with a scene gap right after them: no single tight or loose FTS5 step settles
    them, a step in between does."""
    n = 1500
    _three_word_items(con, n, "alpha one two beta three four gamma", "later words here", pause_ms={1: 20_000})
    counting = _Counting(con)
    ids, _ = SqliteTextIndex(counting).match_near(["alpha", "beta", "gamma"], 12)
    print(f"near: {counting.fts} FTS5 statements, {counting.transcripts} transcripts read")
    assert len(ids) == n
    assert counting.transcripts <= sqlite_engine.READ_BATCH
    assert counting.fts <= 2 + len(sqlite_engine.SLACK_ORDER)


def test_words_that_meet_only_across_a_gap_are_read_after_one_fruitless_step(con):
    """The worst case: FTS5 cannot tell a clump that holds a gap from a clump beside one, so these candidates are read.
    A tighter step that settles fewer than READ_BATCH ends the steps, and nothing is returned or lost."""
    n = sqlite_engine.READ_BATCH + 100
    _three_word_items(con, n, "alpha beta", "gamma", pause_ms={1: 20_000})
    counting = _Counting(con)
    ids, _ = SqliteTextIndex(counting).match_near(["alpha", "beta", "gamma"], 12)
    print(f"near: {counting.fts} FTS5 statements, {counting.transcripts} transcripts read")
    assert ids.tolist() == []
    assert counting.fts == 3             # the candidates, the step at `distance`, one tighter step; none settles any
    assert counting.transcripts == n


def test_search_over_many_candidates_is_complete(con, corpus):
    result = Searcher(con, corpus).search("the you", {})
    assert (result.mode, result.total_items) == ("near", N_ITEMS)


def _small_items(con, engine, lib):
    """Small items whose words are near in one scene (expected), plus one whose words only meet across a gap."""
    filler = [f"filler line {i} with several more words" for i in range(30)]
    near = [add_item(con, lib, f"Small near {i}", facets={"genre": [g]}) for i, g in enumerate(("Comedy", "Drama"))]
    for item in near:
        index(con, engine, item, say(*filler, "the dog ran off with one banana", *filler))
    across = add_item(con, lib, "Small across", facets={"genre": ["Comedy"]})
    index(con, engine, across, say(*filler, "the dog ran", "banana", *filler, pause_ms={31: 20_000}))
    return sorted(near)


@pytest.fixture
def libraries(con):
    engine = SqliteTextIndex(con)
    big = add_library(con, "Big")
    for i in range(N_STRONG):     # short documents with both words: every one scores above the small ones
        index(con, engine, add_item(con, big, f"Big {i}", facets={"genre": ["Comedy"]}), say(f"dog {i} banana"))
    expected = _small_items(con, engine, add_library(con, "Small"))
    con.commit()
    return engine, expected


def test_a_filtered_near_search_returns_what_the_filtered_items_alone_would(con, libraries, tmp_path):
    engine, expected = libraries
    filtered = Searcher(con, engine).search("banana dog", {"library": ["Small"]})
    assert filtered.mode == "near"
    assert sorted(h.item_id for h in filtered.hits) == expected
    assert filtered.total_items == len(expected)

    alone = db.open_database(tmp_path / "alone.db")       # the same small items in a library of their own
    try:
        alone_engine = SqliteTextIndex(alone)
        alone_ids = _small_items(alone, alone_engine, add_library(alone, "Small"))
        result = Searcher(alone, alone_engine).search("banana dog", {})
        assert (result.mode, len(alone_ids), result.total_items) == ("near", len(expected), filtered.total_items)
    finally:
        alone.close()


def test_near_facet_counts_equal_the_results_after_ticking_them(con, libraries):
    engine, expected = libraries
    s = Searcher(con, engine)
    everything = s.search("banana dog", {})
    assert everything.total_items == N_STRONG + len(expected)
    shown = dict(everything.facets["library"])
    assert shown == {"Big": N_STRONG, "Small": len(expected)}
    for value, count in shown.items():
        assert s.search("banana dog", {"library": [value]}).total_items == count
    assert s.search("banana dog", {"library": ["Big", "Small"]}).total_items == sum(shown.values())
    small = s.search("banana dog", {"library": ["Small"]})
    for genre, count in dict(small.facets["genre"]).items():
        assert s.search("banana dog", {"library": ["Small"], "genre": [genre]}).total_items == count
    assert dict(small.facets["genre"]) == {"Comedy": 1, "Drama": 1}
