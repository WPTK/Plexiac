"""The title filter and the lines of one title: what the Filter sheet lists and what "N lines" opens."""
from __future__ import annotations

import pytest

from plexiac.index import store
from plexiac.index.facets import ItemFacets
from plexiac.index.search import Searcher
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.models import FACETS
from test_index_support import add_item, add_library, index, say


@pytest.fixture
def world(con):
    engine = SqliteTextIndex(con)
    films, shows = add_library(con, "Films"), add_library(con, "Shows", "show")
    ids = {}

    def put(key, library, title, lines, **fields):
        ids[key] = add_item(con, library, title, **fields)
        index(con, engine, ids[key], say(*lines))

    put("film", films, "Harbor Film", ["The harbor is closed.", "Nobody knows.", "Close the harbor."], year=2001)
    put("bare", films, "Harbor Reel", ["The harbor again."])
    put("e1", shows, "Pilot", ["The harbor is open."], kind="episode", show_title="Example Show", season=1, episode=1)
    put("e2", shows, "Second", ["Harbor lights.", "The harbor, the harbor."], kind="episode", show_title="Example Show",
        season=1, episode=2)
    put("other", shows, "Opener", ["Nothing about it."], kind="episode", show_title="Other Show", season=1, episode=1)
    store.refresh_vocab(con, engine)
    return Searcher(con, engine), ids


def test_a_title_is_the_show_for_an_episode_and_the_name_with_its_year_for_a_film(con, world):
    facets = ItemFacets.load(con)
    values = {facets.ids[r]: facets._facets["title"].values[facets._facets["title"].codes[r]] for r in range(len(facets))}
    _, ids = world
    assert values[ids["film"]] == "Harbor Film (2001)" and values[ids["bare"]] == "Harbor Reel"
    assert values[ids["e1"]] == values[ids["e2"]] == "Example Show"


def test_the_title_filter_narrows_films_and_shows_together(world):
    searcher, ids = world
    both = searcher.search("harbor", {"title": ["Example Show", "Harbor Film (2001)"]})
    assert {h.item_id for h in both.hits} == {ids["film"], ids["e1"], ids["e2"]}
    assert "title" not in both.facets                                      # a filter only, never a counted facet
    assert set(searcher.search("harbor", {}).facets) <= set(FACETS) - {"title"}


def test_the_sheet_lists_every_title_with_its_matching_lines(world):
    searcher, _ = world
    got = searcher.title_counts("harbor", {})
    assert got["unit"] == "lines"
    assert [(t["value"], t["kind"], t["lines"]) for t in got["titles"]] == [
        ("Example Show", "episode", 4), ("Harbor Film (2001)", "movie", 2), ("Harbor Reel", "movie", 1)]
    assert got["totals"] == {"all": 7, "movie": 3, "episode": 4}


def test_the_sheet_keeps_other_filters_but_offers_the_other_kind_and_titles(world):
    searcher, _ = world
    got = searcher.title_counts("harbor", {"kind": ["movie"], "title": ["Harbor Reel"], "hdr": ["HDR"]})
    assert {t["value"] for t in got["titles"]} == set()                       # no item has that picture setting
    got = searcher.title_counts("harbor", {"kind": ["movie"], "title": ["Harbor Reel"]})
    assert {t["value"] for t in got["titles"]} == {"Example Show", "Harbor Film (2001)", "Harbor Reel"}


def test_a_near_match_counts_titles_not_lines(world):
    searcher, _ = world
    got = searcher.title_counts("lights harbor", {})
    assert got["unit"] == "titles" and all(t["lines"] == 1 for t in got["titles"])
    assert got["totals"]["all"] == len(got["titles"])


def test_with_no_words_every_title_is_listed_once(world):
    searcher, _ = world
    got = searcher.title_counts("", {})
    assert got["unit"] == "titles" and sum(t["lines"] for t in got["titles"]) == 5


def test_the_lines_of_one_title_are_every_match_in_order_and_cut_at_the_limit(world):
    searcher, ids = world
    got = searcher.lines("harbor", ids["e2"])
    assert got["mode"] == "exact" and got["total"] == 3 == len(got["lines"])
    assert [o.start_ms for o in got["lines"]] == sorted(o.start_ms for o in got["lines"])
    assert all(o.marks for o in got["lines"])
    cut = searcher.lines("harbor", ids["e2"], limit=2)
    assert cut["total"] == 3 and len(cut["lines"]) == 2


def test_the_lines_of_a_title_follow_the_same_correction_as_the_search(world):
    searcher, ids = world
    typo = searcher.lines("harbr", ids["film"])
    assert typo["mode"] == "corrected" and typo["used_text"] == "harbor" and typo["total"] == 2
    assert searcher.lines("harbr", ids["film"], exact=True)["mode"] == "none"
    assert searcher.lines("", ids["film"])["lines"] == []
    assert searcher.lines("harbor", ids["other"])["lines"] == []
