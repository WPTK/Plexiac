"""After a quiet index change the commonest words are matched in the background, so the first search for one of them
is answered from memory. The pass reads only, waits for quiet and stops when a search arrives or the app closes."""
from __future__ import annotations

import sqlite3
import threading
import time

import numpy as np
import pytest

from plexiac import db, settings
from plexiac.index import store
from plexiac.index.engine import was_interrupted
from plexiac.index.search import Searcher
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.web.threads import ThreadConnections
from test_index_support import add_item, add_library, index, say

WAIT = 5.0
QUIET = 0.3


class Spy:
    """Wraps the real engine; `hook(n, words)` runs after the n-th `match_phrase` made through it."""

    def __init__(self, inner, log, hook):
        self.inner, self.log, self.hook = inner, log, hook

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if name != "match_phrase":
            return attr

        def spied(words, *args, **kwargs):
            out = attr(words, *args, **kwargs)
            self.log.append((time.monotonic(), tuple(words), threading.current_thread().name))
            if self.hook:
                self.hook(len(self.log), words)
            return out
        return spied


class Rig:
    def __init__(self, con, path, quiet=0.0, words=3, factory=None):
        self.con, self.lib = con, add_library(con)
        self.engine = SqliteTextIndex(con)
        self.log: list = []
        self.hook = None
        self.readers = ThreadConnections(lambda: db.connect(path, readonly=True))
        self.now = [0.0]
        self.searcher = Searcher(
            con, self.engine, clock=lambda: self.now[0], connections=self.readers.get,
            engine_factory=factory or (
                lambda c: Spy(SqliteTextIndex(c), self.log, lambda n, w: self.hook and self.hook(n, w))),
            warm_common=words, warm_quiet_s=quiet)

    def first_warm_call(self):
        """For a hook: true right after the first match made by the warm-up thread."""
        return threading.current_thread().name == "common-warm" and             sum(1 for e in self.log if e[2] == "common-warm") == 1

    def fill(self, n=30):
        for i in range(n):
            index(self.con, self.engine, add_item(self.con, self.lib, f"Item {i}"), say(f"alpha beta gamma n{i}"))
        store.refresh_vocab(self.con, self.engine)

    def warmed(self):
        self.searcher.warm()
        assert self.searcher.wait_warm(WAIT)

    def match_statements(self, text):
        seen: list[str] = []
        self.searcher.con.set_trace_callback(seen.append)
        try:
            self.searcher.search(text, {})
        finally:
            self.searcher.con.set_trace_callback(None)
        return [s for s in seen if "MATCH" in s]


@pytest.fixture
def make_rig(con, tmp_path):
    rigs = []

    def make(**kw):
        r = Rig(con, tmp_path / "plexiac.db", **kw)
        rigs.append(r)
        return r
    yield make
    for r in rigs:
        r.searcher.close()
        r.readers.close_all()


def test_the_commonest_words_are_answered_from_memory_after_warm(make_rig):
    rig = make_rig()
    rig.fill()
    rig.warmed()
    assert rig.match_statements("alpha") == []
    assert rig.match_statements("beta") == []
    assert len(rig.match_statements("n7")) == 1      # a rare word was never matched ahead of time


def test_a_changed_index_drops_the_pinned_matches(make_rig):
    rig = make_rig()
    rig.fill()
    rig.warmed()
    index(rig.con, rig.engine, add_item(rig.con, rig.lib, "Late"), say("alpha"))
    rig.now[0] += 6.0                                # past index_refresh_s
    rig.searcher.search("alpha", {})                 # notices the change and starts the reload
    assert rig.searcher.wait_reload(WAIT)
    assert rig.searcher.search("alpha", {}).total_items == 31
    assert rig.searcher.wait_warm(WAIT)
    assert rig.searcher.search("alpha", {}).total_items == 31


def test_warm_never_runs_while_the_generation_is_moving(make_rig):
    rig = make_rig(quiet=QUIET)
    rig.fill()
    rig.searcher.warm()
    settings.bump_generation(rig.con)                # the index moves while the pass waits for quiet
    assert rig.searcher.wait_warm(WAIT)
    assert [e for e in rig.log if e[2] == "common-warm"] == []
    assert len(rig.match_statements("alpha")) == 1


def test_warm_waits_for_quiet_after_a_search_arrives(make_rig):
    rig = make_rig(quiet=QUIET)
    rig.fill()
    arrived = []

    def hook(n, words):
        if rig.first_warm_call():
            rig.searcher._refresh()                  # what every search does first
            arrived.append(time.monotonic())
    rig.hook = hook
    rig.searcher.warm()
    assert rig.searcher.wait_warm(WAIT)
    warm_calls = [e for e in rig.log if e[2] == "common-warm"]
    assert len(warm_calls) == 3 and arrived
    assert warm_calls[1][0] - arrived[0] >= QUIET * 0.8


def test_close_stops_the_pass_between_words(make_rig):
    rig = make_rig()
    rig.fill()
    closer = []

    def hook(n, words):
        if rig.first_warm_call():
            t = threading.Thread(target=rig.searcher.close)
            t.start()
            closer.append(t)
            assert rig.searcher._closing.wait(WAIT)
    rig.hook = hook
    rig.searcher.warm()
    assert rig.searcher.wait_warm(WAIT)
    closer[0].join(WAIT)
    assert len([e for e in rig.log if e[2] == "common-warm"]) == 1
    assert not rig.searcher._warm_thread.is_alive()


LONG_STATEMENT = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 300000000) SELECT count(*) FROM c"


class OneSlowWord:
    """An engine whose first match is one long statement on the pass's own connection, as a very common word can be;
    later matches return at once. `ended` is how long that first statement ran."""

    def __init__(self, started, ended):
        self.started, self.ended, self.first = started, ended, True

    def __call__(self, con):
        engine = SqliteTextIndex(con)
        engine.match_phrase = lambda words, prefix=False: self.match_phrase(con, words)
        return engine

    def match_phrase(self, con, words):
        if self.first and threading.current_thread().name == "common-warm":     # not Searcher.warm()'s own touch
            self.first = False
            self.started.set()
            t0 = time.monotonic()
            try:
                con.execute(LONG_STATEMENT).fetchall()
            except sqlite3.OperationalError as e:
                assert was_interrupted(e)
            finally:
                self.ended.append(time.monotonic() - t0)
        return np.empty(0, np.int64), np.empty(0, np.int32)


def test_a_search_arriving_ends_the_word_being_matched(make_rig):
    started, ended = threading.Event(), []
    rig = make_rig(factory=OneSlowWord(started, ended))
    rig.fill()
    rig.searcher.warm()
    assert started.wait(WAIT)
    rig.searcher._refresh()                          # a search arrives while the statement runs
    assert rig.searcher.wait_warm(WAIT * 2)
    assert ended and ended[0] < 1.0                  # the statement alone would run for many seconds


def test_close_ends_the_word_being_matched(make_rig):
    started, ended = threading.Event(), []
    rig = make_rig(factory=OneSlowWord(started, ended))
    rig.fill()
    rig.searcher.warm()
    assert started.wait(WAIT)
    t0 = time.monotonic()
    rig.searcher.close()
    assert time.monotonic() - t0 < 2.0
    assert not rig.searcher._warm_thread.is_alive()
