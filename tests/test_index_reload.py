"""The facet table is reloaded off the request path: a search made after the index changed is answered from the
old table while a background reload builds the new one. No test sleeps; threads are waited on with events."""
from __future__ import annotations

import threading

import numpy as np
import pytest

from plexiac import db, settings
from plexiac.index import store
from plexiac.index.facets import ItemFacets
from plexiac.index.maintenance import rebuild_index
from plexiac.index.search import Searcher
from plexiac.index.speller import Speller
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.web.threads import ThreadConnections
from test_index_support import add_item, add_library, index, say

WAIT = 5.0


class CountingEngine:
    """Wraps the real engine and counts `match_phrase` calls in a shared list."""

    def __init__(self, inner, calls):
        self.inner, self.calls = inner, calls

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if name != "match_phrase":
            return attr

        def counted(*args, **kwargs):
            self.calls[0] += 1
            return attr(*args, **kwargs)
        return counted


class Rig:
    """A searcher on per-thread read connections, with a controllable clock and an instrumented `ItemFacets.load`."""

    def __init__(self, con, path, monkeypatch):
        self.con, self.path, self.now = con, path, [0.0]
        self.lib = add_library(con)
        self.engine = SqliteTextIndex(con)
        self.readers = ThreadConnections(lambda: db.connect(path, readonly=True))
        self.searcher = Searcher(con, self.engine, clock=lambda: self.now[0], connections=self.readers.get,
                                 engine_factory=lambda c: CountingEngine(SqliteTextIndex(c), self.engine_calls))
        self.engine_calls = [0]
        self.calls = 0
        self.running = 0
        self.max_running = 0
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.gate.set()
        self.fail = set()               # call numbers that raise
        self.lock = threading.Lock()
        original = ItemFacets.load

        def load(cls, c):
            with self.lock:
                self.calls += 1
                number = self.calls
                self.running += 1
                self.max_running = max(self.max_running, self.running)
            try:
                if number > 1:
                    self.entered.set()
                    assert self.gate.wait(WAIT), "test never released the reload"
                if number in self.fail:
                    raise RuntimeError("reload failed")
                return original(c)
            finally:
                with self.lock:
                    self.running -= 1
        monkeypatch.setattr(ItemFacets, "load", classmethod(load))

    def film(self, title, tokens=0):
        item_id = add_item(self.con, self.lib, title, n_tokens=tokens)
        index(self.con, self.engine, item_id, say("hello world"))
        settings.bump_generation(self.con)      # as the sync that added the title does
        return item_id

    def tick(self):
        self.now[0] += 6.0           # past index_refresh_s

    def search(self):
        return self.searcher.search("hello world", {})

    def search_in_thread(self):
        out = []
        t = threading.Thread(target=lambda: out.append(self.search()), daemon=True)
        t.start()
        return t, out


@pytest.fixture
def rig(con, tmp_path, monkeypatch):
    r = Rig(con, tmp_path / "plexiac.db", monkeypatch)
    yield r
    r.gate.set()
    r.searcher.wait_reload(WAIT)
    r.readers.close_all()


def test_first_load_is_synchronous(rig):
    rig.film("A")
    rig.gate.clear()                 # would block any load numbered 2 or more; the first must not wait
    assert rig.search().total_items == 1
    assert rig.calls == 1 and not rig.entered.is_set()


def test_search_after_a_change_does_not_wait_for_the_reload(rig):
    rig.film("A")
    assert rig.search().total_items == 1
    rig.film("B")
    rig.gate.clear()
    rig.tick()
    t, out = rig.search_in_thread()
    t.join(2.0)                      # red on the old code: the search blocks inside the load
    try:
        assert not t.is_alive(), "the search waited for the facet reload"
        assert rig.entered.wait(WAIT)
        assert out[0].total_items == 1       # the old table: B is not in it yet, and is dropped cleanly
        assert rig.max_running == 1
    finally:
        rig.gate.set()
        t.join(WAIT)


def test_next_search_after_the_swap_sees_the_new_table_and_cache_is_cleared_at_the_change(rig):
    a = rig.film("A", tokens=10)
    rig.search()
    calls = rig.engine_calls
    first = calls[0]
    rig.search()
    rig.search()
    assert calls[0] == first         # cached after the first
    b = rig.film("B", tokens=20)
    rig.gate.clear()
    rig.tick()
    before = calls[0]
    assert rig.search().total_items == 1
    assert rig.entered.wait(WAIT)
    assert calls[0] > before         # the change dropped the cache; the old table does not keep it alive
    rig.gate.set()
    assert rig.searcher.wait_reload(WAIT)
    result = rig.search()
    assert calls[0] > before        # cleared at the swap, so the engine is asked again
    assert sorted(h.item_id for h in result.hits) == [a, b]


def test_a_repeated_query_never_answers_from_a_match_made_before_the_change(rig):
    def remove(item_id):                        # what a sync does with a removed item
        with db.transaction(rig.con):
            rig.con.execute("UPDATE item SET gone = 1 WHERE id = ?", (item_id,))
            store.remove_item(rig.con, rig.engine, item_id)

    def answer():
        result = rig.search()
        return result.total_items, sorted(h.item_id for h in result.hits)

    a, b, c = rig.film("A"), rig.film("B"), rig.film("C")
    assert answer() == (3, [a, b, c])           # the match is cached
    remove(c)
    rig.gate.clear()                            # the facet reload is held: the old table is still in use
    rig.tick()
    assert answer() == (2, [a, b])
    assert rig.entered.wait(WAIT)
    remove(b)                                   # a second change while that reload is still running
    rig.tick()
    assert answer() == (1, [a])


def test_two_changes_during_one_reload_cause_exactly_one_more(rig):
    rig.film("A")
    rig.search()
    rig.film("B")
    rig.gate.clear()
    rig.tick()
    rig.search()
    assert rig.entered.wait(WAIT) and rig.calls == 2
    rig.film("C")
    rig.tick()
    rig.search()
    rig.film("D")
    rig.tick()
    rig.search()
    assert rig.calls == 2            # never a second reload while one runs
    rig.gate.set()
    assert rig.searcher.wait_reload(WAIT)
    rig.tick()
    rig.search()                     # the generation it loaded for is older than C and D: one more reload
    assert rig.searcher.wait_reload(WAIT)
    assert rig.calls == 3
    rig.tick()
    assert rig.search().total_items == 4
    assert rig.calls == 3            # nothing changed since: no further reload
    assert rig.max_running == 1


def test_a_failed_reload_keeps_searching_and_is_retried(rig):
    rig.film("A")
    rig.search()
    rig.film("B")
    rig.fail = {2}
    rig.tick()
    assert rig.search().total_items == 1
    assert rig.searcher.wait_reload(WAIT)
    assert rig.calls == 2
    rig.tick()
    assert rig.search().total_items == 1          # still the old table, and no crash
    assert rig.searcher.wait_reload(WAIT)
    assert rig.calls == 3                          # retried on a later check
    rig.tick()
    assert rig.search().total_items == 2


def test_without_a_connection_factory_the_reload_stays_synchronous(con):
    lib = add_library(con)
    engine = SqliteTextIndex(con)
    now = [0.0]
    s = Searcher(con, engine, clock=lambda: now[0])
    index(con, engine, add_item(con, lib, "A"), say("hello world"))
    assert s.search("hello world", {}).total_items == 1
    index(con, engine, add_item(con, lib, "B"), say("hello world"))
    now[0] = 6.0
    assert s.search("hello world", {}).total_items == 2
    assert s.wait_reload(WAIT)


OLD_SQL = ("SELECT i.*, l.title AS library_title FROM item i JOIN library l ON l.id = i.library_id "
           "WHERE i.gone = 0 AND l.enabled = 1 ORDER BY i.id")


class OldQuery:
    """A connection whose `execute` runs the pre-change `SELECT i.*` instead of whatever `load` asks for."""

    def __init__(self, con):
        self.con = con

    def execute(self, sql, *args):
        return self.con.execute(OLD_SQL, *args)


def test_load_gives_the_same_table_with_fewer_columns(con):
    films, shows = add_library(con, "Films"), add_library(con, "Shows", "show")
    add_library(con, "Hidden", enabled=0)
    big = '{"file": "' + "x" * 500 + '"}'
    for i in range(30):
        fields = dict(year=1980 + i, watched=int(i % 3 == 0), hdr=["SDR", "HDR10"][i % 2],
                      resolution=["1080", "4k"][i % 3 > 0], sub_source=["embedded", "sidecar", "plex"][i % 3],
                      n_tokens=50 + i, media=big, sub_detail=big,
                      facets={"genre": ["Comedy", "Drama"][: 1 + i % 2], "actor": ["Ann Example"] * (i % 3),
                              "studio": f"Studio {i % 4}"})
        episode = i % 2 == 0
        if episode:
            fields.update(kind="episode", show_title=f"Show {i % 3}", season=1 + i % 2, episode=i)
        add_item(con, shows if episode else films, f"Title {i}", **fields)
    add_item(con, films, "Gone", gone=1)
    new, old = ItemFacets.load(con), ItemFacets.load(OldQuery(con))
    assert len(new) == len(old) == 30
    for name in ("ids", "n_tokens", "title_rank"):
        assert np.array_equal(getattr(new, name), getattr(old, name))
    assert new._facets.keys() == old._facets.keys()
    for name, facet in new._facets.items():
        other = old._facets[name]
        assert facet.values == other.values
        for attr in ("codes", "entry_row", "entry_code", "rank"):
            a, b = getattr(facet, attr), getattr(other, attr)
            assert (a is None) == (b is None)
            if a is not None:
                assert np.array_equal(a, b)


def test_an_empty_table_is_reloaded_on_the_spot(rig):
    """The warm-up before the first sync loads an empty table. The first search after items exist must not be
    answered from it: on a fresh install that search would say nothing was found."""
    assert rig.search().total_items == 0
    rig.film("A")
    rig.tick()
    assert rig.search().total_items == 1
    assert rig.searcher.wait_reload(0)           # nothing was left to a background reload


def test_a_match_made_before_a_swap_is_not_kept_after_it(rig, monkeypatch):
    """A search that read the index before a change, and finishes after the table was swapped, must not put its
    match back into the cache the swap just emptied: the next identical search would be answered without the new
    item for as long as the entry lived."""
    rig.film("A")
    rig.film("B")
    assert rig.search().total_items == 2
    rig.film("warm-up")                           # empty the cache through one ordinary swap
    rig.tick()
    rig.gate.clear()                              # the reload is held, so this search's own match is made before the swap
    rig.search()
    rig.gate.set()
    assert rig.searcher.wait_reload(WAIT)         # swapped: that match is gone, and the held search below must compute
    computed, release, first = threading.Event(), threading.Event(), [True]
    original = SqliteTextIndex.match_phrase

    def held(self, *args, **kwargs):
        out = original(self, *args, **kwargs)
        if first[0]:                              # only the first call: it has read the index, then it is held
            first[0] = False
            computed.set()
            assert release.wait(WAIT), "the test never released the held search"
        return out
    monkeypatch.setattr(SqliteTextIndex, "match_phrase", held)
    t, out = rig.search_in_thread()
    assert computed.wait(WAIT)
    try:
        rig.film("C")                             # the index changes while that search is in flight
        rig.tick()
        rig.search()                              # starts the reload
        assert rig.searcher.wait_reload(WAIT)     # swapped: the cache was emptied
    finally:
        release.set()
        t.join(WAIT)
    assert not t.is_alive() and out[0].total_items == 3     # A, B and warm-up: what that search read
    rig.tick()
    assert rig.search().total_items == 4          # not the held search's stale match


# The spelling index follows the same rule: after a vocabulary refresh the old one answers until the new one is ready.

class SpellerLoads:
    """Instruments `Speller.load`: the first load runs, later ones wait for `gate`."""

    def __init__(self, monkeypatch):
        self.calls, self.fail = 0, set()
        self.entered, self.gate = threading.Event(), threading.Event()
        self.threads = []
        original = Speller.load

        def load(cls, con, *args, **kwargs):
            self.calls += 1
            number = self.calls
            self.threads.append(threading.current_thread())
            if number > 1:
                self.entered.set()
                assert self.gate.wait(WAIT), "test never released the speller load"
            if number in self.fail:
                raise RuntimeError("load failed")
            return original(con, *args, **kwargs)
        monkeypatch.setattr(Speller, "load", classmethod(load))


@pytest.fixture
def loads(rig, monkeypatch):
    held = SpellerLoads(monkeypatch)
    yield held
    held.gate.set()
    rig.searcher.close()


def words(rig, *lines):
    """Two items with these lines (the speller ignores a word found in only one) and a vocabulary refresh."""
    for n in range(2):
        item_id = add_item(rig.con, rig.lib, f"{lines[0]} {n}")
        index(rig.con, rig.engine, item_id, say(*lines))
    store.refresh_vocab(rig.con, rig.engine)


def ask(rig, text):
    out = []
    t = threading.Thread(target=lambda: out.append(rig.searcher.search(text, {})), daemon=True)
    t.start()
    t.join(2.0)
    assert not t.is_alive(), "the search waited for the speller load"
    return out[0]


def test_search_after_a_vocabulary_refresh_does_not_wait_for_the_speller(rig, loads):
    words(rig, "breakfast")
    rig.searcher.warm()
    assert loads.calls == 1 and loads.threads == [threading.current_thread()]       # startup still loads on the spot
    words(rig, "lighthouse")
    rig.tick()
    try:
        assert ask(rig, "breakfst").used_text == "breakfast"      # the old speller answers
        assert loads.entered.wait(WAIT)
        assert ask(rig, "lighthuse").mode == "none"               # it does not know the new word yet
        assert loads.calls == 2                                   # one load at a time
    finally:
        loads.gate.set()
    assert rig.searcher.wait_speller(WAIT)
    assert ask(rig, "lighthuse").used_text == "lighthouse"        # the old speller's "none" was not kept
    assert loads.calls == 2


def test_a_correction_made_by_the_old_speller_is_not_kept_after_the_swap(rig, loads, monkeypatch):
    words(rig, "breakfast")
    rig.searcher.warm()
    words(rig, "lighthouse")
    rig.tick()
    computed, release, first = threading.Event(), threading.Event(), [True]
    original = Speller.suggest

    def held(self, *args, **kwargs):
        out = original(self, *args, **kwargs)
        if first[0]:
            first[0] = False
            computed.set()
            assert release.wait(WAIT), "the test never released the held search"
        return out
    monkeypatch.setattr(Speller, "suggest", held)
    out = []
    t = threading.Thread(target=lambda: out.append(rig.searcher.search("lighthuse", {})), daemon=True)
    t.start()
    try:
        assert computed.wait(WAIT)                   # the old speller has answered: no suggestion
        loads.gate.set()
        assert rig.searcher.wait_speller(WAIT)       # swapped
    finally:
        loads.gate.set()
        release.set()
        t.join(WAIT)
    assert out[0].mode == "none"
    assert ask(rig, "lighthuse").used_text == "lighthouse"


def test_a_failed_speller_load_keeps_the_old_one_and_is_retried_later(rig, loads):
    words(rig, "breakfast")
    rig.searcher.warm()
    words(rig, "lighthouse")
    loads.fail = {2}
    loads.gate.set()
    rig.tick()
    assert ask(rig, "breakfst").used_text == "breakfast"
    assert rig.searcher.wait_speller(WAIT) and loads.calls == 2
    ask(rig, "breakfsat")
    assert rig.searcher.wait_speller(WAIT) and loads.calls == 2       # not on every search
    rig.tick()
    ask(rig, "brekfast")
    assert rig.searcher.wait_speller(WAIT) and loads.calls == 3
    assert ask(rig, "lighthuse").used_text == "lighthouse"


def test_an_empty_speller_is_reloaded_on_the_spot_and_close_stops_the_thread(rig, loads):
    rig.searcher.warm()                              # before the first sync: an empty vocabulary
    loads.gate.set()
    words(rig, "breakfast")
    rig.tick()
    assert ask(rig, "breakfst").used_text == "breakfast"
    words(rig, "lighthouse")
    rig.tick()
    ask(rig, "lighthuse")
    assert rig.searcher.wait_speller(WAIT)
    background = loads.threads[-1]
    assert background.name == "speller-reload"
    rig.searcher.close()
    assert not background.is_alive()



# ---- an index write patches the table instead of loading it again -------------------------------------------------

def read_as(rig, item_id, source, *lines):
    """What the crawler writes for one title, in one transaction on a connection of its own (another process)."""
    other = db.connect(rig.path)
    try:
        with db.transaction(other):
            index(other, SqliteTextIndex(other), item_id, say(*lines))
            other.execute("UPDATE item SET sub_state = 'indexed', sub_source = ? WHERE id = ?", (source, item_id))
    finally:
        other.close()


def seen(rig, searcher=None):
    """The answer of a search: (hits in order, facet counts)."""
    result = (searcher or rig.searcher).search("hello world", {})
    return [h.item_id for h in result.hits], result.facets


def settle(rig):
    """A search after the refresh interval, then another once any background work is done."""
    rig.tick()
    seen(rig)
    assert rig.searcher.wait_reload(WAIT)
    return seen(rig)


def test_an_index_write_shows_the_new_title_and_its_counts_without_loading_the_table_again(rig):
    a = rig.film("A")
    b = add_item(rig.con, rig.lib, "B")          # synced, not read yet
    assert seen(rig)[0] == [a]
    old = rig.searcher._facets
    before = old.n_tokens.copy()
    read_as(rig, b, "embedded", "hello world " + "and more words " * 20)
    hits, facets = settle(rig)
    assert hits == [a, b]                        # the longer text ranks second: its length was read
    assert facets["sub_source"] == [("embedded", 1)]
    assert rig.calls == 1
    assert (hits, facets) == seen(rig, Searcher(rig.con, rig.engine))       # as a fresh load answers
    assert rig.searcher._facets is not old and np.array_equal(old.n_tokens, before)     # the old table was not touched


def test_removing_a_title_from_the_index_is_seen_without_loading_the_table_again(rig):
    a, b = add_item(rig.con, rig.lib, "A"), add_item(rig.con, rig.lib, "B")
    read_as(rig, a, "sidecar", "hello world")
    read_as(rig, b, "plex", "hello world")
    assert seen(rig)[1]["sub_source"] == [("plex", 1), ("sidecar", 1)]
    with db.transaction(rig.con):
        rig.con.execute("UPDATE item SET sub_source = NULL WHERE id = ?", (b,))
        store.remove_item(rig.con, rig.engine, b)
    hits, facets = settle(rig)
    assert hits == [a] and facets["sub_source"] == [("sidecar", 1)]
    assert rig.calls == 1
    assert (hits, facets) == seen(rig, Searcher(rig.con, rig.engine))


def test_a_rebuild_of_the_index_is_seen_without_loading_the_table_again(rig):
    a = add_item(rig.con, rig.lib, "A")
    read_as(rig, a, "sidecar", "hello world")
    assert seen(rig)[0] == [a]
    rebuild_index(rig.con)
    assert settle(rig)[0] == []
    assert rig.calls == 1


@pytest.mark.parametrize("change", ["metadata", "library"])
def test_a_metadata_or_library_change_loads_the_table_again(rig, change):
    rig.film("A")
    seen(rig)
    with db.transaction(rig.con):
        if change == "metadata":
            rig.con.execute("UPDATE item SET year = 1999")
        else:
            rig.con.execute("UPDATE library SET title = 'Cinema'")
        settings.bump_generation(rig.con)
    facets = settle(rig)[1]
    assert facets["year" if change == "metadata" else "library"] == [("1999" if change == "metadata" else "Cinema", 1)]
    assert rig.calls == 2


def test_rows_that_are_no_longer_the_same_items_are_loaded_again(rig):
    a = rig.film("A")
    seen(rig)
    b = add_item(rig.con, rig.lib, "B")          # a row nobody announced
    read_as(rig, b, "plex", "hello world")
    assert sorted(settle(rig)[0]) == [a, b]
    assert rig.calls == 2
