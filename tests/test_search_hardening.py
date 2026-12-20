"""Findings from the M1 review: query length, the match cache across a vocabulary refresh, one counting rule."""
from __future__ import annotations

import pytest

from plexiac.index import store
from plexiac.index.search import MAX_QUERY_CHARS, MAX_QUERY_WORDS, Searcher
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import add_item, add_library, index, say


@pytest.fixture
def engine(con):
    return SqliteTextIndex(con)


@pytest.fixture
def lib(con):
    return add_library(con)


def test_an_overlong_query_is_cut_and_says_so(con, engine, lib):
    index(con, engine, add_item(con, lib, "A"), say("the harbor is closed"))
    s = Searcher(con, engine)
    r = s.search("teh " * 2000, {})
    assert r.truncated and len(r.used_text.split()) <= MAX_QUERY_WORDS
    r = s.search("word " * 40, {})
    assert r.truncated
    r = s.search("x" * (MAX_QUERY_CHARS + 50), {})
    assert r.truncated
    assert not s.search("the harbor", {}).truncated
    assert not s.search("word " * MAX_QUERY_WORDS, {}).truncated or len("word " * MAX_QUERY_WORDS) > MAX_QUERY_CHARS


def test_a_no_correction_outcome_does_not_outlive_a_vocabulary_refresh(con, engine, lib):
    for title in ("A", "B"):
        index(con, engine, add_item(con, lib, title), say("the harbor is closed"))
    s = Searcher(con, engine)
    assert s.search("harbr", {}).mode == "none"          # the vocabulary is still empty: nothing to correct against
    store.refresh_vocab(con, engine)
    r = s.search("harbr", {})
    assert r.mode == "corrected" and r.used_text == "harbor"


def test_total_and_per_item_occurrences_use_one_rule(con, engine, lib):
    # one narrow placement (one cue) and one wide one (four cues): the engine counts both
    item = add_item(con, lib, "A")
    index(con, engine, item, say("alpha beta gamma delta", "filler", "alpha", "beta", "gamma", "delta"))
    r = Searcher(con, engine).search("alpha beta gamma delta", {})
    hit = r.hits[0]
    assert r.total_occurrences == 2 and hit.occurrences == 2
    assert 1 + len(hit.more) <= hit.occurrences          # `more` lists placements within the span only


def test_the_query_cap_cuts_at_whitespace_not_inside_a_word():
    from plexiac.index.search import cap_query
    text = "alpha " * 60
    cut = cap_query(text)
    assert len(cut) <= MAX_QUERY_CHARS and cut.split() == ["alpha"] * len(cut.split())
    assert cap_query("x" * 300) == "x" * MAX_QUERY_CHARS                  # one long word: nothing to cut at
    assert cap_query("short query") == "short query"
    edge = "b" * 199 + " " + "wordafter"
    assert cap_query(edge) == "b" * 199
