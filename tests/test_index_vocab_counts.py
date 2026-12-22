"""Vocabulary questions (known word, known stem, items per word) are answered from the stored vocabulary."""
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
def lib(con):
    return add_library(con)


def _fill(con, engine, lib, n=60):
    for i in range(n):
        index(con, engine, add_item(con, lib, f"Item {i}"), say(f"alpha beta gamma number {i}"))
    store.refresh_vocab(con, engine)


def test_three_common_words_typed_one_key_at_a_time_run_no_vocabulary_walk(con, engine, lib):
    _fill(con, engine, lib)
    seen: list[str] = []
    con.set_trace_callback(seen.append)
    typed = "alpha beta gamma"
    for end in range(1, len(typed) + 1):
        Searcher(con, engine).search(typed[:end], {}, prefix=True)
    con.set_trace_callback(None)
    walks = [s for s in seen if "doc_terms" in s]
    assert walks == []


def test_a_word_indexed_after_the_refresh_is_still_known(con, engine, lib):
    _fill(con, engine, lib, 5)
    index(con, engine, add_item(con, lib, "Late"), say("zorblax arrived"))
    assert engine.has_term("zorblax") and engine.term_docs("zorblax") == 1 and engine.has_prefix("zorb")
    assert not engine.has_term("nosuchword") and engine.term_docs("nosuchword") == 0 and not engine.has_prefix("qqq")


def test_counts_lag_only_until_the_next_refresh(con, engine, lib):
    _fill(con, engine, lib, 5)
    ids = [r[0] for r in con.execute("SELECT id FROM item ORDER BY id LIMIT 2")]
    for item_id in ids:
        store.remove_item(con, engine, item_id)
    assert engine.term_docs("alpha") == 5          # the stored count, as of the last refresh
    store.refresh_vocab(con, engine)
    assert engine.term_docs("alpha") == 3
