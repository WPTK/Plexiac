from __future__ import annotations

import random
from collections import Counter

import numpy as np
import pytest

from plexiac.index.facets import ItemFacets
from plexiac.models import MULTI_VALUED
from test_index_support import add_item, add_library

GENRES = ["Comedy", "Drama", "Horror"]
ACTORS = ["Ann Example", "Bo Sample", "Cy Fixture", "Di Demo"]
DECADES = [1980, 1995, 2004, 2018]


def build(con, n=120, seed=5):
    """A mixed library; returns the item rows as plain dicts for brute-force checks."""
    rng = random.Random(seed)
    films = add_library(con, "Films")
    shows = add_library(con, "Shows", "show")
    rows = {}
    for i in range(n):
        genres = rng.sample(GENRES, rng.choice([1, 2]))
        actors = rng.sample(ACTORS, rng.choice([0, 1, 2]))
        year = rng.choice(DECADES) + rng.randrange(10)
        episode = i % 2 == 0
        fields = dict(year=year, watched=rng.choice([0, 1]), hdr=rng.choice(["SDR", "HDR"]),
                      facets={"genre": genres, "actor": actors, "studio": rng.choice(["Studio One", "Studio Two"])},
                      n_tokens=100 + i)
        if episode:
            fields.update(kind="episode", show_title=rng.choice(["Example Show", "Other Show"]),
                          season=rng.choice([1, 2]), episode=i)
        item_id = add_item(con, shows if episode else films, f"Title {i}", **fields)
        rows[item_id] = {"genre": genres, "actor": actors, "hdr": fields["hdr"], "decade": f"{year // 10 * 10}s",
                         "watched": "watched" if fields["watched"] else "unwatched",
                         "library": "Shows" if episode else "Films"}
    return rows


def brute(rows, matched_ids, filters, skip):
    """Count items per value among `matched_ids` passing every filter but `skip`."""
    def passes(row):
        for facet, wanted in filters.items():
            if facet == skip or not wanted:
                continue
            have = row[facet] if facet in MULTI_VALUED else [row[facet]]
            if not set(have) & set(wanted):
                return False
        return True
    count = Counter()
    for item_id in matched_ids:
        if passes(rows[item_id]):
            have = rows[item_id][skip]
            count.update(have if skip in MULTI_VALUED else [have])
    return count


def test_counts_with_two_facets_selected_match_brute_force(con):
    rows = build(con)
    facets = ItemFacets.load(con)
    rng = random.Random(1)
    matched_ids = rng.sample(sorted(rows), 80)
    matched = np.zeros(len(facets), bool)
    matched[facets.rows(np.array(matched_ids))] = True
    filters = {"genre": ["Comedy", "Horror"], "hdr": ["HDR"], "actor": []}
    got = facets.counts(matched, filters)
    for facet in ("genre", "hdr", "decade", "watched", "actor", "library"):
        want = brute(rows, matched_ids, filters, facet)
        assert {v: c for v, c in got[facet] if c} == dict(want), facet


def test_a_facets_own_selection_does_not_narrow_its_own_counts(con):
    rows = build(con)
    facets = ItemFacets.load(con)
    everything = np.ones(len(facets), bool)
    got = dict(facets.counts(everything, {"genre": ["Comedy"]})["genre"])
    assert got == {g: sum(g in r["genre"] for r in rows.values()) for g in GENRES}


def test_mask_ors_values_and_ands_facets(con):
    rows = build(con)
    facets = ItemFacets.load(con)
    mask = facets.mask({"genre": ["Comedy", "Drama"], "hdr": ["HDR"]})
    want = {i for i, r in rows.items() if set(r["genre"]) & {"Comedy", "Drama"} and r["hdr"] == "HDR"}
    assert set(facets.ids[mask].tolist()) == want
    assert facets.mask({}) is None and facets.mask({"genre": []}) is None
    skipped = facets.mask({"genre": ["Comedy"], "hdr": ["HDR"]}, skip="genre")
    assert set(facets.ids[skipped].tolist()) == {i for i, r in rows.items() if r["hdr"] == "HDR"}
    assert not facets.mask({"genre": ["No Such Genre"]}).any()


def test_selected_values_are_listed_even_outside_the_top_or_with_zero_items(con):
    build(con)
    facets = ItemFacets.load(con)
    everything = np.ones(len(facets), bool)
    out = facets.counts(everything, {"actor": ["Di Demo"]}, top=1)["actor"]
    assert len(out) == 2 and "Di Demo" in dict(out)
    none = np.zeros(len(facets), bool)
    assert facets.counts(none, {"genre": ["Horror"]}) == {"genre": [("Horror", 0)]}


def test_counts_are_sorted_by_count_then_value_and_cut_to_top(con):
    build(con)
    facets = ItemFacets.load(con)
    out = facets.counts(np.ones(len(facets), bool), {}, top=2)["genre"]
    assert len(out) == 2
    assert out == sorted(out, key=lambda vc: (-vc[1], vc[0]))


def test_value_formats_for_season_decade_watched_and_kind(con):
    lib = add_library(con, "Shows", "show")
    add_item(con, lib, "Pilot", kind="episode", show_title="Example Show", season=2, episode=1, year=1994, watched=1)
    facets = ItemFacets.load(con)
    got = facets.counts(np.ones(1, bool), {})
    assert got["season"] == [("Example Show - S02", 1)]
    assert got["decade"] == [("1990s", 1)] and got["year"] == [("1994", 1)]
    assert got["watched"] == [("watched", 1)] and got["kind"] == [("episode", 1)]
    assert "sub_source" not in got          # items without a value add no entry


def test_only_present_items_in_enabled_libraries_are_loaded(con):
    on, off = add_library(con, "On"), add_library(con, "Off", enabled=0)
    keep = add_item(con, on, "Keep")
    add_item(con, on, "Gone", gone=1)
    add_item(con, off, "Hidden")
    facets = ItemFacets.load(con)
    assert facets.ids.tolist() == [keep]
    assert facets.rows(np.array([keep, 99, 0])).tolist() == [0, -1, -1]


def test_empty_database_loads(con):
    facets = ItemFacets.load(con)
    assert len(facets) == 0 and facets.rows(np.array([1])).tolist() == [-1]
    assert facets.counts(np.zeros(0, bool), {}) == {}


def test_title_rank_orders_shows_by_season_and_episode(con):
    lib = add_library(con, "Shows", "show")
    b = add_item(con, lib, "Second", kind="episode", show_title="Example Show", season=1, episode=2)
    a = add_item(con, lib, "First", kind="episode", show_title="Example Show", season=1, episode=1)
    z = add_item(con, lib, "A Film")
    facets = ItemFacets.load(con)
    ordered = facets.ids[np.argsort(facets.title_rank)].tolist()
    assert ordered == [z, a, b]


def test_counts_with_filters_build_each_filter_mask_once(con, monkeypatch):
    build(con)
    facets = ItemFacets.load(con)
    matched = np.ones(len(facets), bool)
    built: list[tuple[str, tuple[str, ...]]] = []
    real = ItemFacets._compute_mask
    monkeypatch.setattr(ItemFacets, "_compute_mask",
                        lambda self, name, wanted: (built.append((name, tuple(wanted))), real(self, name, wanted))[1])
    filters = {"genre": ["Comedy", "Horror"], "hdr": ["HDR"]}
    facets.counts(matched, filters)
    facets.counts(matched, {"genre": ["Horror", "Comedy"], "hdr": ["HDR"]})
    assert len(built) == 2


def test_a_cached_mask_cannot_be_changed_by_a_caller(con):
    build(con)
    facets = ItemFacets.load(con)
    m = facets.mask({"genre": ["Comedy"]})
    assert not m.flags.writeable
    with pytest.raises(ValueError):
        m[0] = True
    assert (m & np.ones(len(facets), bool)).sum() == m.sum()


def test_counts_after_the_memo_equal_brute_force(con):
    rows = build(con)
    facets = ItemFacets.load(con)
    matched_ids = sorted(rows)[::2]
    matched = np.zeros(len(facets), bool)
    matched[facets.rows(np.array(matched_ids))] = True
    for filters in ({"genre": ["Comedy", "Horror"], "hdr": ["HDR"]}, {"genre": ["Horror", "Comedy"], "hdr": ["HDR"]}) * 2:
        got = facets.counts(matched, filters)
        for facet in ("genre", "hdr", "decade", "actor"):
            assert {v: c for v, c in got[facet] if c} == dict(brute(rows, matched_ids, filters, facet)), facet
