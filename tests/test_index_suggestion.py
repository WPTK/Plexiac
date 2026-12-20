"""'Did you mean': a rare, known word is offered a common neighbour; the typed results are never changed."""
from __future__ import annotations

import pytest

from plexiac.index import store
from plexiac.index.search import Searcher
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import add_item, add_library, index, say


@pytest.fixture
def engine(con):
    return SqliteTextIndex(con)


@pytest.fixture
def corpus(con, engine):
    """60 items with the common word, one with a misspelling of it, one with a rare name and one with a mid-count word."""
    lib = add_library(con)
    for i in range(60):
        item = add_item(con, lib, f"Common {i}")
        index(con, engine, item, say(f"he is definitely not here {i}", "mister thornfield waited"))
    typo = add_item(con, lib, "Typo")
    index(con, engine, typo, say("she is definately not going"))
    rare = add_item(con, lib, "Rare")
    index(con, engine, rare, say("the zorblax arrived"))
    for i in range(5):
        item = add_item(con, lib, f"Mid {i}")
        index(con, engine, item, say("a thornfeld visit"))
    store.refresh_vocab(con, engine)
    return typo


def test_a_rare_known_misspelling_gets_a_suggestion_and_keeps_its_own_results(con, engine, corpus):
    r = Searcher(con, engine).search("definately not", {})
    assert r.mode == "exact" and [h.item_id for h in r.hits] == [corpus] and r.total_items == 1
    assert r.suggestion == {"text": "definitely not", "changes": [{"from": "definately", "to": "definitely"}],
                            "total_items": 60}


def test_it_also_applies_when_the_typed_query_found_nothing(con, engine, corpus):
    r = Searcher(con, engine).search("definately not here", {})       # no item holds the typed phrase
    assert r.total_items == 0
    assert r.suggestion and r.suggestion["text"] == "definitely not here" and r.suggestion["total_items"] == 60


def test_the_suggestion_count_follows_the_filters(con, engine, corpus):
    con.execute("UPDATE item SET kind = 'episode' WHERE title LIKE 'Common 1%'")      # 11 items
    r = Searcher(con, engine).search("definately not", {"kind": ["episode"]})
    assert r.suggestion and r.suggestion["total_items"] == 11


def test_a_rare_name_with_no_common_neighbour_gets_none(con, engine, corpus):
    assert Searcher(con, engine).search("zorblax", {}).suggestion is None


def test_a_common_word_is_never_doubted(con, engine, corpus):
    assert Searcher(con, engine).search("definitely not", {}).suggestion is None
    assert Searcher(con, engine).search("thornfeld", {}).suggestion is None       # 5 items: not rare


def test_a_neighbour_must_be_much_more_common(con, engine, corpus):
    # "thornfeld" is in 5 items, "thornfield" in 60, but 5 items is above RARE_DOCS, so only a rare word is doubted
    assert Searcher(con, engine).search("thornfeld", {}).suggestion is None


def test_prefix_mode_never_doubts_the_unfinished_last_word(con, engine, corpus):
    s = Searcher(con, engine)
    assert s.search("definately", {}, prefix=True).suggestion is None
    r = s.search("definately not", {}, prefix=True)           # the finished word before it still can be
    assert r.suggestion and r.suggestion["changes"] == [{"from": "definately", "to": "definitely"}]
    assert r.suggestion["text"] == "definitely not"


def test_the_suggestion_is_in_the_api_payload(con, engine, corpus):
    import dataclasses
    payload = dataclasses.asdict(Searcher(con, engine).search("definately not", {}))
    assert payload["suggestion"]["text"] == "definitely not" and payload["total_is_lower_bound"] is False


def test_an_exact_search_offers_no_suggestion(con, engine, corpus):
    r = Searcher(con, engine).search("definately not", {}, exact=True)
    assert r.mode == "exact" and r.total_items == 1 and r.suggestion is None
