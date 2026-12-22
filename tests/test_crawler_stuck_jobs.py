"""A job never stays 'running' because a bookkeeping write failed, and a cancellation is never swallowed."""
from __future__ import annotations

import asyncio
import sqlite3
import threading
import time

import pytest

from plexiac import db, settings
from plexiac.crawler import worker
from plexiac.crawler.worker import Claim, Crawler
from test_crawler_support import FakeClient, FakeDeps, add_item, add_library
from test_crawler_worker import make, running, states, until


@pytest.fixture
def path(tmp_path, con):
    return tmp_path / "plexiac.db"


def set_job(path, item, state, age_s):
    c = db.connect(path)
    c.execute("UPDATE job SET state = ?, updated_at = ? WHERE item_id = ?", (state, int(time.time() - age_s), item))
    c.close()


async def test_a_job_left_running_for_too_long_is_returned_to_pending_and_done(path, con):
    crawler = make(path, FakeDeps())
    async with running(crawler):
        await asyncio.sleep(0.1)      # the crawler is up: its start-up reset has already happened
        item = add_item(con, add_library(con), "A")
        set_job(path, item, "running", worker.STALE_RUNNING_S + 60)
        await until(lambda: states(path)[item] == "done")


def test_the_sweep_leaves_a_recent_job_and_one_the_crawler_holds(path, con):
    lib = add_library(con)
    recent, held, stale = (add_item(con, lib, t) for t in "RHS")
    set_job(path, recent, "running", 60)
    set_job(path, held, "running", worker.STALE_RUNNING_S + 60)
    set_job(path, stale, "running", worker.STALE_RUNNING_S + 60)
    assert Crawler._requeue_stale(con, frozenset({held})) == 1
    assert states(path) == {recent: "running", held: "running", stale: "pending"}


async def test_a_failing_requeue_does_not_replace_the_cancellation(path, con, monkeypatch):
    item = add_item(con, add_library(con), "A", lane="embedded")
    started = asyncio.Event()
    fake = FakeDeps()

    async def extract(*a, **kw):
        started.set()
        await asyncio.sleep(30)

    fake.extract_embedded = extract

    def broken(con, claim):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Crawler, "_requeue", staticmethod(broken))
    crawler = make(path, fake)
    crawler._deps = fake.deps()
    crawler._client = FakeClient()
    c = db.connect(path)
    claim = Claim(item, "embedded", None, int(time.time()))
    c.execute("UPDATE job SET state = 'running', updated_at = ? WHERE item_id = ?", (claim.stamp, item))
    task = asyncio.create_task(crawler._process(c, claim, None, settings.all(c)))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert crawler._errors == 1
    c.close()


async def test_a_failing_failure_write_is_counted_and_the_loop_goes_on(path, con, monkeypatch):
    item = add_item(con, add_library(con), "A")
    fake = FakeDeps(fail=True)

    def broken(con, claim, exc):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Crawler, "_fail", staticmethod(broken))
    crawler = make(path, fake)
    async with running(crawler):
        await until(lambda: crawler._errors >= 1)
        assert states(path)[item] == "running"        # left behind: the sweep returns it once it is old enough
        await asyncio.sleep(0.05)
        assert crawler.status()["state"] != "stopped"
    set_job(path, item, "running", worker.STALE_RUNNING_S + 60)
    monkeypatch.undo()
    async with running(make(path, FakeDeps())):
        await until(lambda: states(path)[item] == "done")


async def test_claim_fail_and_requeue_run_off_the_event_loop(path, con, monkeypatch):
    add_item(con, add_library(con), "A")
    main = threading.get_ident()
    seen: dict[str, int] = {}

    def spy(name):
        original = getattr(Crawler, name)

        def wrapper(*a, **kw):
            seen.setdefault(name, threading.get_ident())
            return original(*a, **kw)
        return wrapper

    monkeypatch.setattr(Crawler, "_claim", spy("_claim"))
    monkeypatch.setattr(Crawler, "_fail", staticmethod(spy("_fail")))
    async with running(make(path, FakeDeps(fail=True))):
        await until(lambda: "_fail" in seen)
    assert seen["_claim"] != main and seen["_fail"] != main

    monkeypatch.setattr(Crawler, "_requeue", staticmethod(spy("_requeue")))
    add_item(con, add_library(con, "Other"), "B", lane="embedded")
    started = asyncio.Event()
    fake = FakeDeps()

    async def extract(*a, **kw):
        started.set()
        await asyncio.sleep(30)

    fake.extract_embedded = extract
    async with running(make(path, fake)):
        await asyncio.wait_for(started.wait(), 3)
    await until(lambda: "_requeue" in seen)
    assert seen["_requeue"] != main


def test_a_long_title_read_at_the_slowest_level_is_not_taken_for_dead(path, con):
    """100 minutes at 2x take 3000 s, longer than the fixed limit: the sweep must leave that job alone."""
    item = add_item(con, add_library(con), "A", lane="embedded")
    con.execute("UPDATE item SET duration_ms = ? WHERE id = ?", (100 * 60_000, item))
    set_job(path, item, "running", 3000)
    assert Crawler._requeue_stale(con, frozenset()) == 0
    assert states(path)[item] == "running"


def test_a_long_title_is_not_reclaimed_before_its_own_limit(path, con):
    """A 6 hour title read at the slowest level may take over 3 hours: 10,000 s in, it is still healthy."""
    item = add_item(con, add_library(con), "A", lane="embedded")
    con.execute("UPDATE item SET duration_ms = ? WHERE id = ?", (6 * 3600 * 1000, item))
    set_job(path, item, "running", 10_000)
    assert Crawler._requeue_stale(con, frozenset()) == 0
    assert states(path)[item] == "running"


def test_a_short_title_is_reclaimed_after_its_own_limit(path, con):
    """A one hour title needs at most about 48 minutes: left 3,000 s ago, it is returned, not kept for 2.7 hours."""
    item = add_item(con, add_library(con), "A", lane="embedded")
    con.execute("UPDATE item SET duration_ms = ? WHERE id = ?", (3600 * 1000, item))
    set_job(path, item, "running", 3_000)
    assert Crawler._requeue_stale(con, frozenset()) == 1
    assert states(path)[item] == "pending"


def test_unknown_length_keeps_the_long_limit(path, con):
    unknown, known = (add_item(con, add_library(con, t), t, lane="embedded") for t in "UK")
    con.execute("UPDATE item SET duration_ms = 0 WHERE id = ?", (unknown,))
    con.execute("UPDATE item SET duration_ms = ? WHERE id = ?", (3600 * 1000, known))
    set_job(path, unknown, "running", worker.STALE_RUNNING_S - 60)
    set_job(path, known, "running", worker.STALE_RUNNING_S - 60)
    assert Crawler._requeue_stale(con, frozenset()) == 1
    assert states(path) == {unknown: "running", known: "pending"}
