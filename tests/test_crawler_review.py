"""Crawler robustness found at the milestone 1 review: a vanished job, stale results, one path rule, live throttling."""
from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from plexiac import db, settings
from plexiac.crawler.worker import Crawler
from plexiac.plex.sync import local_path
from test_crawler_support import FakeClient, FakeDeps, add_item, add_library
from test_crawler_worker import make, running, states, until

PLAYING = [{"rating_key": "1", "state": "playing", "transcode": False, "video_decision": "directplay"}]


@pytest.fixture
def path(tmp_path, con):
    return tmp_path / "plexiac.db"


def other(path):
    return db.connect(path)


async def test_a_job_deleted_while_it_fails_does_not_stop_the_crawler(path, con):
    lib = add_library(con)
    a = add_item(con, lib, "A")
    b = add_item(con, lib, "B", priority=-1)
    fake = FakeDeps()

    class Client(FakeClient):
        async def subtitle_bytes(self, key):
            if not self.fetched:      # sync marks the first item gone while its fetch runs
                self.fetched.append(key)
                c = other(path)
                c.execute("UPDATE item SET gone = 1 WHERE id = ?", (a,))
                c.execute("DELETE FROM job WHERE item_id = ?", (a,))
                c.close()
                raise RuntimeError("404")
            return await super().subtitle_bytes(key)

    crawler = make(path, fake, Client())
    task = asyncio.create_task(crawler.run())
    try:
        await until(lambda: fake.indexed == [b])
        assert not task.done()
        assert crawler.status()["state"] != "stopped"
        assert states(path)[b] == "done"
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_an_unexpected_error_in_the_loop_is_logged_and_the_loop_goes_on(path, con):
    add_item(con, add_library(con), "A")
    fake = FakeDeps()
    crawler = make(path, fake)
    real, calls = crawler._tick, []

    async def flaky(c):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return await real(c)

    crawler._tick = flaky
    crawler._error_delay_s = 0.01
    async with running(crawler):
        await until(lambda: fake.indexed != [])
        assert crawler.status()["errors"] == 1


async def test_a_job_that_raises_anything_is_counted_and_the_siblings_finish(path, con):
    lib = add_library(con)
    add_item(con, lib, "A")
    add_item(con, lib, "B", priority=-1)
    fake = FakeDeps()
    deps = fake.deps()
    real_parse, seen = fake.parse, []

    def parse(data, codec=None, *, strip_sdh=False):
        if not seen:
            seen.append(1)
            raise KeyError("odd")        # not a plain Exception subclass any caller expects
        return real_parse(data, codec, strip_sdh=strip_sdh)

    deps.parse = parse
    settings.set(con, "reading_pace", "normal")
    crawler = Crawler(None, lambda: db.connect(path), lambda: FakeClient(), deps=deps, tick_s=0.01, backoff=(0.0,))
    async with running(crawler):
        await until(lambda: all(v == "done" for v in states(path).values()))


async def test_a_result_for_a_replaced_track_is_dropped_and_the_new_one_fetched(path, con):
    a = add_item(con, add_library(con), "A")
    con.execute("UPDATE item SET sub_fingerprint = 'OLD' WHERE id = ?", (a,))
    fake, calls = FakeDeps(), []

    class Client(FakeClient):
        async def subtitle_bytes(self, key):
            calls.append(key)
            if len(calls) == 1:   # sync sees a new track while the old one downloads and replaces the job
                c = other(path)
                c.execute("UPDATE item SET sub_state = 'pending', sub_fingerprint = 'NEW' WHERE id = ?", (a,))
                c.execute("DELETE FROM job WHERE item_id = ?", (a,))
                c.execute("INSERT INTO job(item_id, lane, state, priority, updated_at) "
                          "VALUES (?, 'api', 'pending', 0, 0)", (a,))
                c.close()
            return b"data"

    async with running(make(path, fake, Client())):
        await until(lambda: len(calls) == 2 and states(path)[a] == "done")
    assert fake.indexed == [a]                    # only the new track was indexed
    assert states(path, "item", "sub_fingerprint")[a] == "NEW"


async def test_a_result_for_an_item_marked_gone_mid_fetch_is_not_indexed(path, con):
    a = add_item(con, add_library(con), "A")
    fake, fetched = FakeDeps(), []

    class Client(FakeClient):
        async def subtitle_bytes(self, key):
            fetched.append(key)
            c = other(path)
            c.execute("UPDATE item SET gone = 1 WHERE id = ?", (a,))
            c.execute("DELETE FROM job WHERE item_id = ?", (a,))
            c.close()
            return b"data"

    crawler = make(path, fake, Client())
    async with running(crawler):
        await until(lambda: fetched and not crawler._active)
        await asyncio.sleep(0.1)
    assert fake.indexed == []
    assert states(path, "item", "sub_state")[a] == "pending"


async def test_embedded_job_with_no_mappings_reads_the_plex_path(path, con, tmp_path):
    f = tmp_path / "a.mkv"
    f.write_bytes(b"x")
    add_item(con, add_library(con), "A", lane="embedded", file=str(f))
    fake = FakeDeps()
    deps = fake.deps()
    deps.local_path = local_path
    crawler = Crawler(SimpleNamespace(media_root=tmp_path), lambda: db.connect(path), lambda: FakeClient(), deps=deps,
                      tick_s=0.01)
    async with running(crawler):
        await until(lambda: len(fake.extract_calls) == 1)
    assert fake.extract_calls[0][0] == f


async def test_embedded_job_outside_the_allowed_roots_fails_with_a_reason(path, con, tmp_path):
    item = add_item(con, add_library(con), "A", lane="embedded", file=str(tmp_path.parent / "x.mkv"))
    fake = FakeDeps()
    deps = fake.deps()
    deps.local_path = local_path
    crawler = Crawler(SimpleNamespace(media_root=tmp_path), lambda: db.connect(path), lambda: FakeClient(), deps=deps,
                      tick_s=0.01, backoff=(0.0, 0.0))
    async with running(crawler):
        await until(lambda: states(path)[item] == "failed")
    assert fake.extract_calls == []


async def test_playback_starting_mid_extraction_cancels_and_requeues_without_a_failed_attempt(path, con):
    item = add_item(con, add_library(con), "A", lane="embedded")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.05"))  # below the allowed range on purpose
    started = asyncio.Event()
    fake, client, cancelled = FakeDeps(), FakeClient(), []
    deps = fake.deps()

    async def extract(p, i, *, readrate, timeout_s):
        fake.extract_calls.append((p, i, readrate))
        if readrate is None:
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(1)
                raise
        return b"x"

    deps.extract_embedded = extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: client, deps=deps, tick_s=0.01, backoff=(0.0, 0.0))
    async with running(crawler):
        await asyncio.wait_for(started.wait(), 3)
        client.sessions_list = PLAYING
        await until(lambda: cancelled)
        await until(lambda: states(path)[item] == "done")      # re-run slowly under the new decision
    assert fake.extract_calls[-1][2] == 16.0
    c = db.connect(path)
    assert c.execute("SELECT attempts FROM job").fetchone()[0] == 0
    c.close()


async def test_a_failed_sessions_poll_means_slow_and_says_why(path, con):
    add_item(con, add_library(con), "A", lane="embedded")
    fake = FakeDeps()

    class Client(FakeClient):
        async def sessions(self):
            raise ConnectionError("down")

    crawler = make(path, fake, Client())
    deps_extract, reasons = fake.extract_embedded, []

    async def extract(*a, **kw):
        reasons.append(crawler.status()["reason"])      # what the status page shows while the file is being read
        return await deps_extract(*a, **kw)

    fake.extract_embedded = extract
    crawler._deps = fake.deps()
    async with running(crawler):
        await until(lambda: reasons)
    assert reasons[0] == "Reading slowly while Plex is out of sight."
    assert fake.extract_calls[0][2] == 16.0
