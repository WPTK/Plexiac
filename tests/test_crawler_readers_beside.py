"""A reader job runs beside the plain lanes, never in their place: plain jobs keep finishing while one reader job runs,
at most one reader job runs at a time, and everything that stops the crawler stops it too."""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from plexiac import settings
from plexiac.crawler import readers, worker
from plexiac.models import READER_LANES
from test_crawler_support import FakeDeps, add_item, add_library
from test_crawler_worker import make, running, states, until
from test_readers_plumbing import reader_item


@pytest.fixture(autouse=True)
def no_pressure_file(monkeypatch):
    monkeypatch.setattr("plexiac.crawler.worker.read_pressure", lambda: None)


class Held:
    """A reader that waits until released, and records how many are inside at once and whether it was cancelled."""

    def __init__(self, fail: bool = False):
        self.release, self.started = asyncio.Event(), asyncio.Event()
        self.active = self.peak = self.cancelled = 0
        self.fail = fail

    async def __call__(self, deps, path, track, opts):
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.started.set()
        try:
            if self.fail:
                raise RuntimeError("the reader fell over")
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.active -= 1
        return b"srt"


def switch_on(con, monkeypatch, **held):
    for lane, reader in held.items():
        monkeypatch.setitem(readers.READERS, lane, reader)
        settings.set(con, worker.LANE_SETTING[lane], True)


async def test_plain_jobs_added_meanwhile_finish_while_a_reader_job_is_held_open(con, tmp_path, monkeypatch):
    lib = add_library(con)
    slow = reader_item(con, lib, "Pictures", "ocr")
    held = Held()
    switch_on(con, monkeypatch, ocr=held)
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await asyncio.wait_for(held.started.wait(), 5)
        later = [add_item(con, lib, f"New{n}", lane="api") for n in range(3)]
        await until(lambda: all(states(tmp_path / "plexiac.db")[i] == "done" for i in later))
        assert states(tmp_path / "plexiac.db")[slow] == "running"
        held.release.set()
        await until(lambda: states(tmp_path / "plexiac.db")[slow] == "done")


async def test_only_one_reader_job_runs_at_a_time_across_the_three_lanes(con, tmp_path, monkeypatch):
    lib = add_library(con)
    for lane in READER_LANES:
        reader_item(con, lib, f"R{lane}", lane)
    fakes = {lane: Held() for lane in READER_LANES}
    switch_on(con, monkeypatch, **fakes)
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await until(lambda: sum(h.started.is_set() for h in fakes.values()) == 1)
        await asyncio.sleep(0.15)                       # many ticks: no second reader may start
        assert sum(h.started.is_set() for h in fakes.values()) == 1
        assert sum(h.active for h in fakes.values()) == 1
        for h in fakes.values():
            h.release.set()
        await until(lambda: len(fake.indexed) == 3)
    assert sum(h.peak for h in fakes.values()) == 3 and all(h.peak == 1 for h in fakes.values())


async def test_a_reader_job_does_not_start_while_a_plain_job_can_be_claimed(con, tmp_path, monkeypatch):
    lib = add_library(con)
    reader_item(con, lib, "Pictures", "ocr")
    add_item(con, lib, "Plain", lane="api")
    held = Held()
    switch_on(con, monkeypatch, ocr=held)
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await asyncio.wait_for(held.started.wait(), 5)
        assert len(fake.indexed) == 1                                 # the plain title was read first
        held.release.set()


async def test_a_pause_ends_the_reader_job_and_leaves_it_pending_then_resume_runs_it_again(con, tmp_path, monkeypatch):
    lib = add_library(con)
    item = reader_item(con, lib, "Pictures", "ocr")
    held = Held()
    switch_on(con, monkeypatch, ocr=held)
    crawler = make(tmp_path / "plexiac.db", FakeDeps())
    async with running(crawler):
        await asyncio.wait_for(held.started.wait(), 5)
        crawler.pause()
        await until(lambda: held.cancelled == 1 and states(tmp_path / "plexiac.db")[item] == "pending")
        await asyncio.sleep(0.1)
        assert held.active == 0 and held.cancelled == 1 and states(tmp_path / "plexiac.db")[item] == "pending"
        assert crawler.status()["state"] == "paused" and crawler.status()["errors"] == 0
        assert crawler.status()["current"] is None
        held.started.clear()
        crawler.resume()
        await asyncio.wait_for(held.started.wait(), 5)
        held.release.set()
        await until(lambda: states(tmp_path / "plexiac.db")[item] == "done")
    attempts = states(tmp_path / "plexiac.db", "job", "attempts")
    assert attempts[item] == 0


async def test_closing_the_crawler_cancels_the_reader_job_and_puts_it_back_without_an_error(con, tmp_path, monkeypatch):
    lib = add_library(con)
    item = reader_item(con, lib, "Spoken", "speech")
    held = Held()
    switch_on(con, monkeypatch, speech=held)
    crawler = make(tmp_path / "plexiac.db", FakeDeps())
    task = asyncio.create_task(crawler.run())
    await asyncio.wait_for(held.started.wait(), 5)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert held.cancelled == 1 and held.active == 0
    assert states(tmp_path / "plexiac.db")[item] == "pending"
    assert states(tmp_path / "plexiac.db", "job", "attempts")[item] == 0


async def test_turning_the_crawler_or_the_reader_switch_off_ends_the_reader_job(con, tmp_path, monkeypatch):
    lib = add_library(con)
    item = reader_item(con, lib, "Pictures", "ocr")
    held = Held()
    switch_on(con, monkeypatch, ocr=held)
    async with running(make(tmp_path / "plexiac.db", FakeDeps())):
        await asyncio.wait_for(held.started.wait(), 5)
        settings.set(con, "read_pictures", False)
        await until(lambda: held.cancelled == 1 and states(tmp_path / "plexiac.db")[item] == "pending")


async def test_a_crashed_reader_is_that_jobs_error_and_the_plain_lanes_go_on(con, tmp_path, monkeypatch):
    lib = add_library(con)
    bad = reader_item(con, lib, "Pictures", "ocr")
    crashed = Held(fail=True)
    switch_on(con, monkeypatch, ocr=crashed)
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await asyncio.wait_for(crashed.started.wait(), 5)
        await until(lambda: states(tmp_path / "plexiac.db", "job", "attempts")[bad] >= 1)
        later = add_item(con, lib, "Plain", lane="api")
        await until(lambda: states(tmp_path / "plexiac.db")[later] == "done")
    assert "fell over" in states(tmp_path / "plexiac.db", "job", "last_error")[bad]


async def test_the_stale_sweep_leaves_the_running_reader_job_alone_however_old_its_stamp(con, tmp_path, monkeypatch):
    lib = add_library(con)
    item = reader_item(con, lib, "Spoken", "speech")
    held = Held()
    switch_on(con, monkeypatch, speech=held)
    crawler = make(tmp_path / "plexiac.db", FakeDeps())
    async with running(crawler):
        await asyncio.wait_for(held.started.wait(), 5)
        con.execute("UPDATE job SET updated_at = 1 WHERE item_id = ?", (item,))
        await crawler._sweep_stale()
        assert states(tmp_path / "plexiac.db")[item] == "running"
        held.release.set()


async def test_status_names_both_the_plain_job_and_the_reader_job_running_together(con, tmp_path, monkeypatch):
    lib = add_library(con)
    reader_item(con, lib, "Slow Picture Film", "ocr")
    held = Held()
    switch_on(con, monkeypatch, ocr=held)
    fake = FakeDeps()
    plain_gate = asyncio.Event()
    original = fake.extract_embedded

    async def gated(path, index, **kw):
        await plain_gate.wait()
        return await original(path, index, **kw)

    fake.extract_embedded = gated
    crawler = make(tmp_path / "plexiac.db", fake)
    async with running(crawler):
        await asyncio.wait_for(held.started.wait(), 5)
        status = crawler.status()
        assert status["current"]["title"] == "Slow Picture Film" and status["also_reading"] is None
        assert status["state"] in ("running", "slowed") and status["lanes"]["ocr"]["running"] == 1
        add_item(con, lib, "Plain Embedded Film", lane="embedded", track={"index": 1, "codec": "subrip"})
        await until(lambda: crawler.status()["also_reading"] == "Slow Picture Film")
        status = crawler.status()
        assert status["current"]["title"] == "Plain Embedded Film"            # the plain job leads
        assert status["also_reading"] == "Slow Picture Film"
        assert status["lanes"]["embedded"]["running"] == 1 and status["lanes"]["ocr"]["running"] == 1
        plain_gate.set()
        held.release.set()
