"""A subtitle file that hangs the parser fails its job and never freezes the server."""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import time

import psutil
import pytest

from plexiac import db
from plexiac.crawler.worker import Crawler
from plexiac.subtitles.isolated import ParseWorker
from test_crawler_support import FakeClient, FakeDeps, add_item, add_library


@pytest.fixture(autouse=True)
def no_pressure_file(monkeypatch):
    monkeypatch.setattr("plexiac.crawler.worker.read_pressure", lambda: None)


class LongLineClient(FakeClient):
    """Hands the crawler a corrupt ASS file: one long line that opens a bracket and never closes it."""

    def __init__(self, n: int = 100_000):
        super().__init__()
        self.body = b"[00:01.01" + b"x" * n

    async def subtitle_bytes(self, stream_key: str) -> bytes:
        self.fetched.append(stream_key)
        return self.body


async def run_until_one_attempt(path, deps, client, *, limit_s: float = 30.0):
    """Run the crawler until the job has been tried once; returns the longest gap of a heartbeat on the same event loop."""
    crawler = Crawler(None, lambda: db.connect(path), lambda: client, deps=deps, tick_s=0.01, backoff=(60.0, 60.0))
    gaps: list[float] = []

    async def heartbeat():
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.05)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    task = asyncio.create_task(crawler.run())
    try:
        async with asyncio.timeout(limit_s):
            while True:
                c = db.connect(path)
                try:
                    row = c.execute("SELECT attempts, last_error, state FROM job").fetchone()
                finally:
                    c.close()
                if row and (row[0] >= 1 or row[2] == "done"):
                    return max(gaps, default=0.0), row
                await asyncio.sleep(0.05)
    finally:
        for t in (task, beat):
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t


async def test_the_real_reader_answers_a_crafted_ass_line_while_the_server_keeps_answering(tmp_path, con):
    """Through the default dependencies, as the server builds them. Before the change this froze the loop for the whole parse."""
    add_item(con, add_library(con), "A", track={"key": "/k/1", "index": 2, "codec": "ass", "external": True})
    path = tmp_path / "plexiac.db"
    from plexiac.crawler.worker import Deps
    deps = dataclasses.replace(Deps.default(), extract_embedded=FakeDeps().extract_embedded,
                               index_item=FakeDeps().index_item, refresh_vocab=FakeDeps().refresh_vocab,
                               engine_factory=lambda c: object())
    gap, _ = await run_until_one_attempt(path, deps, LongLineClient(), limit_s=60.0)
    assert gap < 1.0, f"the event loop stood still for {gap:.1f} s"


async def test_a_reader_that_never_returns_fails_the_job_with_a_plain_reason_and_the_loop_keeps_answering(tmp_path, con):
    item = add_item(con, add_library(con), "A")
    path = tmp_path / "plexiac.db"
    worker = ParseWorker("hang_readers:spin", limit_s=1.5)
    try:
        deps = dataclasses.replace(FakeDeps().deps(), parse=worker.parse)
        t0 = time.monotonic()
        gap, row = await run_until_one_attempt(path, deps, FakeClient(), limit_s=15.0)
        took = time.monotonic() - t0
        pid = worker.last_pid
    finally:
        worker.close()
    attempts, reason, state = row
    assert reason == "Could not read the subtitles: the file took too long to read."
    assert state == "pending" and attempts == 1       # the first of the tries the job is allowed
    assert took < 8.0
    assert gap < 0.5, f"the event loop stood still for {gap:.2f} s"
    assert pid is not None and (not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE)
    assert item


async def test_a_file_over_the_size_limit_fails_the_job_with_a_plain_reason(tmp_path, con):
    from plexiac.subtitles import isolated
    add_item(con, add_library(con), "A")
    path = tmp_path / "plexiac.db"
    worker = ParseWorker("hang_readers:echo")
    try:
        client = LongLineClient(isolated.MAX_INPUT_BYTES + 1)
        deps = dataclasses.replace(FakeDeps().deps(), parse=worker.parse)
        _, row = await run_until_one_attempt(path, deps, client, limit_s=15.0)
    finally:
        worker.close()
    assert row[1] == "Could not read the subtitles: the file is too large to read."
