"""The near fallback never matches across a scene gap."""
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


def test_locate_near_does_not_span_a_scene_gap(con, engine, item):
    index(con, engine, item, say("i said dont", "go", pause_ms={1: 20000}))
    assert locator.locate_near(con, item, ["dont", "go"], 12) == (0, [])


def test_the_engine_drops_a_near_match_that_only_exists_across_a_gap(con, engine, item):
    index(con, engine, item, say("i said dont", "go", pause_ms={1: 20000}))
    assert engine.match_near(["dont", "go"], 12)[0].tolist() == []


def test_the_same_words_inside_one_scene_are_found(con, engine, item):
    index(con, engine, item, say("i said dont", "please go"))
    ids, _, _ = engine.match_near(["dont", "go"], 12)
    assert ids.tolist() == [item]
    assert locator.locate_near(con, item, ["dont", "go"], 12)[0] == 1


def test_a_later_gap_free_window_still_counts(con, engine, item):
    index(con, engine, item, say("dont", "go", "far away", "dont go", pause_ms={1: 20000, 2: 20000}))
    assert engine.match_near(["dont", "go"], 12)[0].tolist() == [item]
    total, found = locator.locate_near(con, item, ["dont", "go"], 12)
    assert total == 1 and found[0].seq == 3
