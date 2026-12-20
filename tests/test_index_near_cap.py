"""The near fallback verifies a bounded number of candidates, however many items FTS5 returns."""
from __future__ import annotations

import time

import pytest

from plexiac.index import sqlite_engine

NEAR_LIMIT = getattr(sqlite_engine, "NEAR_VERIFY_LIMIT", 300)
from plexiac.index.search import Searcher
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import add_item, add_library, index, say

N_ITEMS = 3000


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
    con.set_trace_callback(lambda s: seen.append(s) if "FROM transcript WHERE" in s else None)
    t0 = time.perf_counter()
    out = fn()
    ms = (time.perf_counter() - t0) * 1000
    con.set_trace_callback(None)
    return out, len(seen), ms


def test_near_verification_reads_are_capped(con, corpus):
    result, reads, ms = _reads(con, lambda: corpus.match_near(["the", "you"], 12))
    print(f"near: {reads} transcript reads, {ms:.0f} ms, {len(result[0])} items kept")
    assert reads <= NEAR_LIMIT
    assert len(result[0]) <= NEAR_LIMIT
    assert result[2] is True


def test_a_small_candidate_set_is_not_a_lower_bound(con):
    engine = SqliteTextIndex(con)
    item = add_item(con, add_library(con), "One")
    index(con, engine, item, say("the dog and you"))
    ids, _, lower = engine.match_near(["the", "you"], 12)
    assert ids.tolist() == [item] and lower is False


def test_search_reports_the_lower_bound(con, corpus):
    result = Searcher(con, corpus).search("the you", {})
    assert result.mode == "near"
    assert result.total_is_lower_bound is True
    assert result.total_items <= NEAR_LIMIT
