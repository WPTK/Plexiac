from __future__ import annotations

import numpy as np
import pytest

from plexiac import settings, textnorm
from plexiac.db import transaction
from plexiac.index import store
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import GAP_MS, add_item, add_library, index, say


@pytest.fixture
def engine(con):
    return SqliteTextIndex(con)


@pytest.fixture
def item(con):
    return add_item(con, add_library(con), "A Film")


def transcript(con, item_id):
    row = con.execute("SELECT norm, starts, seqs FROM transcript WHERE item_id = ?", (item_id,)).fetchone()
    return row["norm"], np.frombuffer(row["starts"], "<i4").tolist(), np.frombuffer(row["seqs"], "<i4").tolist()


def test_transcript_offsets_point_at_each_cues_first_word(con, engine, item):
    cues = say("Hello there!", "♪ ♪", "Don't PANIC", "ok")
    index(con, engine, item, cues)
    norm, starts, seqs = transcript(con, item)
    assert norm == " hello there dont panic ok "
    assert seqs == [0, 2, 3]            # the music-only cue is skipped
    assert [norm[s:].split(" ")[0] for s in starts] == ["hello", "dont", "ok"]


def test_gap_token_goes_between_cues_far_apart_only(con, engine, item):
    cues = say("one", "two", "three", "four", pause_ms={2: GAP_MS + 1000})
    index(con, engine, item, cues)
    norm, starts, _ = transcript(con, item)
    assert norm == " one two _ three four "
    assert norm[starts[2]:].startswith("three")
    # silence of exactly gap_ms is not a gap: the comparison is "more than" (default silence is 500 ms)
    index(con, engine, item, say("one", "two", pause_ms={1: GAP_MS - 500}))
    assert textnorm.GAP not in transcript(con, item)[0]


def test_item_counters_and_cue_rows(con, engine, item):
    index(con, engine, item, say("a b c", "", "d e"))
    row = con.execute("SELECT n_cues, n_tokens, indexed_at FROM item WHERE id = ?", (item,)).fetchone()
    assert (row["n_cues"], row["n_tokens"]) == (3, 5) and row["indexed_at"]
    assert con.execute("SELECT count(*) FROM cue WHERE item_id = ?", (item,)).fetchone()[0] == 3


def test_gap_tokens_are_not_counted_as_tokens(con, engine, item):
    index(con, engine, item, say("a b", "c", pause_ms={1: 10_000}))
    assert con.execute("SELECT n_tokens FROM item WHERE id = ?", (item,)).fetchone()[0] == 3


def test_reindexing_replaces_everything(con, engine, item):
    index(con, engine, item, say("old words here", "more old"))
    index(con, engine, item, say("fresh start"))
    assert [r[0] for r in con.execute("SELECT text FROM cue WHERE item_id = ?", (item,))] == ["fresh start"]
    assert transcript(con, item)[0] == " fresh start "
    assert not engine.has_term("old") and engine.has_term("fresh")


def test_remove_leaves_nothing_behind_and_is_idempotent(con, engine, item):
    index(con, engine, item, say("remember me"))
    store.remove_item(con, engine, item)
    store.remove_item(con, engine, item)
    assert con.execute("SELECT count(*) FROM cue").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM transcript").fetchone()[0] == 0
    assert not engine.has_term("remember")
    assert len(engine.match_phrase(["remember", "me"])[0]) == 0
    row = con.execute("SELECT n_cues, n_tokens, indexed_at FROM item WHERE id = ?", (item,)).fetchone()
    assert (row["n_cues"], row["n_tokens"], row["indexed_at"]) == (0, 0, None)


def test_item_with_no_searchable_text_has_no_document(con, engine, item):
    index(con, engine, item, say("♪ ♪"))
    assert engine.doc_count() == 0
    assert transcript(con, item)[1:] == ([], [])


def test_index_and_remove_bump_the_index_generation_only(con, engine, item):
    items, before = settings.generations(con)
    index(con, engine, item, say("x y"))
    mid = settings.generations(con)[1]
    store.remove_item(con, engine, item)
    assert before < mid < settings.generations(con)[1]
    assert settings.generations(con)[0] == items


def test_refresh_vocab_rebuilds_the_table(con, engine):
    lib = add_library(con)
    a, b = add_item(con, lib, "A"), add_item(con, lib, "B")
    index(con, engine, a, say("red green"))
    index(con, engine, b, say("red blue"))
    assert store.refresh_vocab(con, engine) == 3
    assert {r["term"]: r["docs"] for r in con.execute("SELECT * FROM vocab")} == {"red": 2, "green": 1, "blue": 1}
    store.remove_item(con, engine, b)
    first = store.vocab_generation(con)
    assert store.refresh_vocab(con, engine) == 2
    assert store.vocab_generation(con) == first + 1


def test_refresh_vocab_joins_a_transaction_in_progress(con, engine, item):
    index(con, engine, item, say("kept"))
    with transaction(con):
        assert store.refresh_vocab(con, engine) == 1
