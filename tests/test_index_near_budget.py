"""The near fallback ends when its Stop does: by deadline or by cancel, mid-statement or between transcripts. What it
returns then is a subset of the full answer, marked incomplete, and an incomplete answer is never cached."""
from __future__ import annotations

import sqlite3
import threading
import time

import numpy as np

from plexiac import db
from plexiac.index import engine as engine_module
from plexiac.index import sqlite_engine
from plexiac.index.engine import NEAR_BUDGET_SUBMIT_S, NEAR_BUDGET_TYPING_S, Stop
from plexiac.index.search import Searcher
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.web.threads import ThreadConnections
from test_index_near_cap import N_ITEMS, _three_word_items, corpus  # noqa: F401  (corpus is a fixture)
from test_index_support import add_item, add_library, index, say


def test_the_budgets_are_half_a_second_typing_and_two_seconds_submitted():
    assert (NEAR_BUDGET_TYPING_S, NEAR_BUDGET_SUBMIT_S) == (0.5, 2.0)
    assert Stop.typing()._deadline - time.monotonic() <= NEAR_BUDGET_TYPING_S
    assert Stop.submitted()._deadline - time.monotonic() > NEAR_BUDGET_TYPING_S


class _EachTranscriptRead:
    """A connection that calls `on_row` as each transcript row is handed out, before it is scanned."""

    def __init__(self, con, on_row):
        self._con, self._on_row, self.rows = con, on_row, 0

    def __getattr__(self, name):
        return getattr(self._con, name)

    def execute(self, sql, params=()):
        cur = self._con.execute(sql, params)
        if "FROM transcript" not in sql:
            return cur

        def rows():
            for row in cur:
                self.rows += 1
                self._on_row()
                yield row
        return rows()


def test_the_adversarial_corpus_answers_within_two_seconds_and_says_so(con):
    """Words that meet only across a scene gap: every candidate is read and none matches. Scanning a real transcript
    takes about 3.5 ms; here each read costs 2 ms of waiting instead, so the full answer takes 10 s and not the
    minutes it would take to build 5,000 real transcripts."""
    _three_word_items(con, 5000, "alpha beta", "gamma", pause_ms={1: 20_000})
    engine = SqliteTextIndex(_EachTranscriptRead(con, lambda: time.sleep(0.002)))
    t0 = time.perf_counter()
    ids, _, complete = engine.match_near(["alpha", "beta", "gamma"], 12, Stop(deadline_s=2.0))
    seconds = time.perf_counter() - t0
    print(f"near with a 2 s budget: {seconds:.2f} s, complete={complete}")
    assert seconds < 2.5
    assert complete is False
    assert set(ids.tolist()) <= set(SqliteTextIndex(con).match_near(["alpha", "beta", "gamma"], 12)[0].tolist())


def test_a_finished_search_under_the_budget_is_complete_and_equal_to_the_unbounded_answer(con, corpus):  # noqa: F811
    unbounded = corpus.match_near(["the", "you"], 12)
    ids, scores, complete = corpus.match_near(["the", "you"], 12, Stop(deadline_s=60))
    assert complete is True and unbounded[2] is True
    assert sorted(ids.tolist()) == sorted(unbounded[0].tolist()) and len(ids) == N_ITEMS
    assert scores.tolist() == unbounded[1].tolist()


def test_a_cancel_event_stops_work_within_one_row(con):
    _three_word_items(con, sqlite_engine.READ_BATCH + 100, "alpha beta", "gamma", pause_ms={1: 20_000})
    cancel = threading.Event()
    wrapped = _EachTranscriptRead(con, cancel.set)
    ids, _, complete = SqliteTextIndex(wrapped).match_near(["alpha", "beta", "gamma"], 12, Stop(cancel=cancel))
    assert complete is False and ids.tolist() == []
    assert wrapped.rows <= 2


def test_a_budget_hit_inside_an_fts_statement_is_interrupted(con, corpus, monkeypatch):  # noqa: F811
    class FlipsInsideTheStatement(Stop):
        """False for the check before the first statement, True from the next one on (SQLite's own step check)."""
        calls = 0

        def expired(self):
            self.calls += 1
            return self.calls > 1

    seen: list[bool] = []
    real = sqlite_engine.was_interrupted
    monkeypatch.setattr(sqlite_engine, "was_interrupted", lambda e: seen.append(real(e)) or seen[-1])
    stop = FlipsInsideTheStatement()
    ids, _, complete = corpus.match_near(["the", "you"], 12, stop)
    assert complete is False and ids.tolist() == []
    assert seen == [True]            # the first statement was abandoned part way, not between statements
    # The connection is usable and holds no leftover handler or interrupt: a plain search and a plain match work.
    assert con.execute("SELECT 1").fetchone()[0] == 1
    assert len(corpus.match_near(["the", "you"], 12)[0]) == N_ITEMS
    assert Searcher(con, corpus).search("the you", {}).total_items == N_ITEMS


def test_an_unrelated_sql_error_is_not_swallowed_as_a_stop():
    assert not engine_module.was_interrupted(sqlite3.OperationalError("disk I/O error"))
    assert engine_module.was_interrupted(sqlite3.OperationalError("interrupted"))


def test_an_incomplete_answer_is_flagged_and_never_cached(con):
    _three_word_items(con, 50, "alpha one beta", "gamma", pause_ms={1: 20_000})
    searcher = Searcher(con, SqliteTextIndex(con))
    expired = Stop(deadline_s=0)
    cut = searcher.search("alpha beta gamma", {}, stop=expired)
    assert cut.incomplete is True and cut.total_items == 0
    whole = searcher.search("alpha beta gamma", {})          # a later request, no stop: computed again, not reused
    assert whole.incomplete is False
    assert whole.total_items == 0 and whole.mode == "none"
    assert searcher.search("alpha beta gamma", {}, stop=expired).incomplete is False   # now cached, complete


def test_a_cancelled_search_that_found_some_returns_only_real_matches(con):
    engine = SqliteTextIndex(con)
    lib = add_library(con)
    for i in range(sqlite_engine.READ_BATCH + 50):
        index(con, engine, add_item(con, lib, f"Item {i}"), say("the dog sat", "and you went home"))
    con.commit()
    full = Searcher(con, engine).search("the you", {})
    cut = Searcher(con, engine).search("the you", {}, stop=Stop(deadline_s=0))
    assert full.incomplete is False and cut.incomplete is True
    assert {h.item_id for h in cut.hits} <= {h.item_id for h in full.hits}


class _SlowNear:
    """An engine whose near match works in 10 ms steps and gives up when its Stop expires; counts live callers."""

    def __init__(self, inner, tally=None):
        self._inner = inner
        self._tally = tally if tally is not None else self
        if tally is None:
            self.live, self.peak, self._lock = 0, 0, threading.Lock()

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def match_near(self, words, distance, stop=None):
        t = self._tally
        with t._lock:
            t.live += 1
            t.peak = max(t.peak, t.live)
        try:
            end = time.monotonic() + 5
            while time.monotonic() < end and not (stop and stop.expired()):
                time.sleep(0.01)
            return np.empty(0, np.int64), np.empty(0, np.float32), not (stop and stop.expired())
        finally:
            with t._lock:
                t.live -= 1


def test_typing_a_ten_word_line_holds_one_live_worker_and_at_most_one_finishing(con, tmp_path):
    """Each keystroke's request is cancelled when the next one starts (as the web layer's watcher does): at any moment
    one near computation is live plus at most one still finishing its current 10 ms step."""
    tally = _SlowNear(SqliteTextIndex(con))        # only carries the counters; every thread gets its own engine
    readers = ThreadConnections(lambda: db.connect(tmp_path / "plexiac.db", readonly=True))
    searcher = Searcher(con, tally, connections=readers.get,
                        engine_factory=lambda c: _SlowNear(SqliteTextIndex(c), tally))
    slow = tally
    words = ["zqa", "zqb", "zqc", "zqd", "zqe", "zqf", "zqg", "zqh", "zqi", "zqj"]
    stops = [Stop(cancel=threading.Event()) for _ in words]
    threads = []
    for i in range(len(words)):
        if i:
            stops[i - 1].cancel.set()      # the person typed on: the previous request has no reader
        text = " ".join(words[: i + 2 - (i == len(words) - 1)])
        t = threading.Thread(target=searcher.search, args=(text, {}), kwargs={"prefix": True, "stop": stops[i]})
        t.start()
        threads.append(t)
        time.sleep(0.05)                   # long enough for this request to be inside its near match
    for t in threads[:-1]:
        t.join(5)
    assert slow.live == 1                  # only the current keystroke's computation is still live
    assert slow.peak <= 2
    stops[-1].cancel.set()
    threads[-1].join(5)
    assert slow.live == 0
    readers.close_all()


def test_a_cancelled_request_s_near_search_returns_early_through_the_real_searcher(con):
    """The cancel event reaches the engine through `Searcher.search`: the request ends after at most two transcript
    reads (the 5,000-candidate answer would take them all) and says it may be missing results."""
    _three_word_items(con, sqlite_engine.READ_BATCH + 100, "alpha beta", "gamma", pause_ms={1: 20_000})
    cancel = threading.Event()
    wrapped = _EachTranscriptRead(con, cancel.set)
    result = Searcher(con, SqliteTextIndex(wrapped)).search("alpha beta gamma", {}, stop=Stop(cancel=cancel))
    assert result.incomplete is True and result.total_items == 0
    assert wrapped.rows <= 2
