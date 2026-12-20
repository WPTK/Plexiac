from __future__ import annotations

import pytest

from plexiac.index import locator
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import add_item, add_library, index, say


@pytest.fixture
def engine(con):
    return SqliteTextIndex(con)


@pytest.fixture
def item(con):
    return add_item(con, add_library(con), "A Film")


def test_single_cue_match_has_times_and_text(con, engine, item):
    index(con, engine, item, say("Hello there.", "General Kenobi!", "You are a bold one."))
    total, found = locator.locate(con, item, ["general", "kenobi"])
    assert total == 1
    assert (found[0].seq, found[0].seq_end, found[0].start_ms, found[0].end_ms) == (1, 1, 3000, 4500)
    assert found[0].text == "General Kenobi!"


def test_phrase_across_two_and_three_cues_is_placed_on_the_right_cues(con, engine, item):
    index(con, engine, item, say("I have a", "bad feeling", "about this", "ok"))
    _, two = locator.locate(con, item, ["a", "bad", "feeling"])
    assert (two[0].seq, two[0].seq_end, two[0].text) == (0, 1, "I have a bad feeling")
    _, three = locator.locate(con, item, ["have", "a", "bad", "feeling", "about"])
    assert (three[0].seq, three[0].seq_end) == (0, 2)
    assert three[0].start_ms == 1000 and three[0].end_ms == 6500


def test_phrase_across_a_scene_gap_is_not_found(con, engine, item):
    index(con, engine, item, say("the end of one scene", "start of another", pause_ms={1: 10_000}))
    assert locator.locate(con, item, ["scene", "start"]) == (0, [])
    assert locator.locate(con, item, ["start", "of"])[0] == 1


def test_phrase_across_four_cues_is_not_placed(con, engine, item):
    index(con, engine, item, say("one", "two", "three", "four"))
    assert locator.locate(con, item, ["one", "two", "three", "four"]) == (0, [])
    assert locator.locate(con, item, ["one", "two", "three", "four"], max_span=4)[0] == 1
    assert locator.locate(con, item, ["one", "two", "three"])[0] == 1


def test_counts_all_occurrences_but_returns_only_the_limit(con, engine, item):
    index(con, engine, item, say(*["run away now"] * 7))
    total, found = locator.locate(con, item, ["run", "away"], limit=3)
    assert total == 7 and [o.seq for o in found] == [0, 1, 2]


def test_overlapping_and_repeated_words_are_counted_once_each(con, engine, item):
    index(con, engine, item, say("no no no"))
    assert locator.locate(con, item, ["no", "no"])[0] == 2


def test_words_match_whole_words_unless_prefix(con, engine, item):
    index(con, engine, item, say("a cat sat", "the catalogue", "cats"))
    assert locator.locate(con, item, ["cat"])[0] == 1
    total, found = locator.locate(con, item, ["cat"], prefix=True)
    assert (total, [o.seq for o in found]) == (3, [0, 1, 2])
    assert locator.locate(con, item, ["a", "cat"], prefix=True)[0] == 1


def test_timing_offset_is_applied(con, engine, item):
    con.execute("UPDATE item SET sub_offset_ms = -500 WHERE id = ?", (item,))
    index(con, engine, item, say("find me"))
    _, found = locator.locate(con, item, ["find"])
    assert (found[0].start_ms, found[0].end_ms) == (500, 2000)


def test_unknown_item_and_no_match(con, engine, item):
    assert locator.locate(con, 999, ["x"]) == (0, [])
    index(con, engine, item, say("something"))
    assert locator.locate(con, item, ["else"]) == (0, [])


def test_locator_agrees_with_the_engine_count(con, engine, item):
    index(con, engine, item, say("to be or not", "to be", "or not to be", "that is", "to be"))
    ids, counts = engine.match_phrase(["to", "be"])
    assert locator.locate(con, item, ["to", "be"])[0] == counts[0] == 4
    assert ids.tolist() == [item]


def test_near_finds_words_in_any_order_within_distance(con, engine, item):
    index(con, engine, item, say("the cat sat on", "the mat", "far far far far far far far far far far", "cat", "x",
                                 "then a long way to the mat"))
    total, found = locator.locate_near(con, item, ["mat", "cat"], 5)
    assert total == 1 and (found[0].seq, found[0].seq_end) == (0, 1)
    assert locator.locate_near(con, item, ["cat", "mat"], 40)[0] == 2
    assert locator.locate_near(con, item, ["cat", "dog"], 40) == (0, [])


def test_near_window_agrees_with_the_engine(con, engine, item):
    index(con, engine, item, say("alpha one two beta", "gamma"))
    for distance in range(0, 5):
        in_engine = len(engine.match_near(["alpha", "beta"], distance)[0]) > 0
        assert (locator.locate_near(con, item, ["alpha", "beta"], distance)[0] > 0) == in_engine, distance
