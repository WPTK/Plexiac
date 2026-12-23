from __future__ import annotations

import asyncio
import contextlib

import pytest

from plexiac import db, settings
from plexiac.crawler.worker import Crawler
from test_crawler_support import FakeClient, FakeDeps, add_item, add_library


def make(cfg_path, fake: FakeDeps, client: FakeClient | None = None, **kw) -> Crawler:
    client = client or FakeClient()
    return Crawler(None, lambda: db.connect(cfg_path), lambda: client, deps=fake.deps(), tick_s=0.01,
                   backoff=(0.0, 0.0), **kw)


async def until(predicate, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def running(crawler: Crawler):
    task = asyncio.create_task(crawler.run())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def states(path, table="job", col="state"):
    key = "id" if table == "item" else "item_id"
    c = db.connect(path)
    try:
        return {r[0]: r[1] for r in c.execute(f"SELECT {key}, {col} FROM {table}")}
    finally:
        c.close()


@pytest.fixture(autouse=True)
def no_pressure_file(monkeypatch):
    """The machine running the tests is not the one being measured: the pressure file reads as absent unless a test sets it."""
    monkeypatch.setattr("plexiac.crawler.worker.read_pressure", lambda: None)


@pytest.fixture
def path(tmp_path, con):
    return tmp_path / "plexiac.db"


async def test_api_lane_first_then_embedded(path, con):
    lib = add_library(con)
    emb = add_item(con, lib, "Emb", lane="embedded", priority=99)
    api = add_item(con, lib, "Api", lane="api")
    fake, client = FakeDeps(), FakeClient()
    async with running(make(path, fake, client)):
        await until(lambda: len(fake.indexed) == 2)
    assert fake.indexed == [api, emb]
    assert client.fetched == ["/k/1"]
    assert states(path, "item", "sub_state") == {api: "indexed", emb: "indexed"}
    assert states(path, "item", "sub_source") == {api: "sidecar", emb: "embedded"}
    assert set(states(path).values()) == {"done"}


async def test_vocab_refreshed_when_queue_empties_and_status_goes_idle(path, con):
    add_item(con, add_library(con), "A")
    fake = FakeDeps()
    crawler = make(path, fake)
    async with running(crawler):
        await until(lambda: crawler.status()["state"] == "idle")
        st = crawler.status()
    assert fake.vocab_calls == 1
    assert st["lanes"]["api"]["done"] == 1
    assert st["items_per_minute"] > 0
    assert crawler.status()["state"] == "stopped"


async def test_running_jobs_resume_as_pending(path, con):
    lib = add_library(con)
    item = add_item(con, lib, "A", state="pending")
    con.execute("UPDATE job SET state = 'running' WHERE item_id = ?", (item,))
    fake = FakeDeps()
    async with running(make(path, fake)):
        await until(lambda: fake.indexed == [item])


async def test_retries_twice_with_backoff_then_fails_with_reason(path, con):
    item = add_item(con, add_library(con), "A")
    fake = FakeDeps(fail=True)
    async with running(make(path, fake)):
        await until(lambda: states(path)[item] == "failed")
    c = db.connect(path)
    attempts, error = c.execute("SELECT attempts, last_error FROM job").fetchone()
    detail = c.execute("SELECT sub_state, sub_detail FROM item").fetchone()
    c.close()
    assert attempts == 3
    assert "bad file" in error
    assert detail[0] == "failed" and "bad file" in detail[1]


async def test_backoff_delays_the_retry(path, con):
    item = add_item(con, add_library(con), "A")
    fake = FakeDeps(fail=True)
    crawler = Crawler(None, lambda: db.connect(path), lambda: FakeClient(), deps=fake.deps(), tick_s=0.01,
                      backoff=(60.0, 60.0))
    async with running(crawler):
        await until(lambda: states(path, col="attempts")[item] == 1)
        await asyncio.sleep(0.2)
    assert states(path, col="attempts")[item] == 1
    assert states(path)[item] == "pending"


async def test_empty_subtitles_mark_item_none(path, con):
    item = add_item(con, add_library(con), "A")
    fake = FakeDeps(cues=[])
    async with running(make(path, fake)):
        await until(lambda: states(path)[item] == "done")
    assert states(path, "item", "sub_state")[item] == "none"


async def test_manual_pause_and_resume(path, con):
    add_item(con, add_library(con), "A")
    fake = FakeDeps()
    crawler = make(path, fake)
    crawler.pause()
    async with running(crawler):
        await until(lambda: crawler.status()["state"] == "paused")
        await asyncio.sleep(0.1)
        assert fake.indexed == []
        assert "Paused" in crawler.status()["reason"]
        crawler.resume()
        await until(lambda: len(fake.indexed) == 1)


async def test_status_follows_pause_and_resume_at_once(path, con):
    """The status page asks right after Pause or Resume; it must not see the state from before the click."""
    crawler = make(path, FakeDeps())
    assert crawler.status()["state"] == "starting"
    crawler.pause()
    assert crawler.status()["state"] == "paused" and "status page" in crawler.status()["reason"]
    crawler.resume()
    assert crawler.status()["state"] != "paused"


async def test_three_streams_never_stop_reading_but_read_one_file_slowly(path, con):
    lib = add_library(con)
    for t in "AB":
        add_item(con, lib, t, lane="embedded")
    fake = FakeDeps()
    client = FakeClient([{"rating_key": "1", "state": "playing", "transcode": False, "video_decision": "directplay"}] * 3)
    crawler = make(path, fake, client)
    async with running(crawler):
        await until(lambda: len(fake.indexed) == 2)
        assert crawler.status()["state"] in ("slowed", "idle")
    assert {c[2] for c in fake.extract_calls} == {4.0}


async def test_one_stream_slows_embedded_to_one_file_with_the_slowed_readrate(path, con):
    lib = add_library(con)
    for t in "ABC":
        add_item(con, lib, t, lane="embedded")
    fake = FakeDeps()
    client = FakeClient([{"rating_key": "1", "state": "playing", "transcode": False, "video_decision": "directplay"}])
    async with running(make(path, fake, client)):
        await until(lambda: len(fake.extract_calls) == 3)
    assert {c[2] for c in fake.extract_calls} == {16.0}


async def test_idle_runs_embedded_at_full_speed(path, con):
    add_item(con, add_library(con), "A", lane="embedded")
    fake = FakeDeps()
    async with running(make(path, fake)):
        await until(lambda: len(fake.extract_calls) == 1)
    assert fake.extract_calls[0][2] is None


async def test_embedded_runs_idle_workers_at_once(path, con):
    lib = add_library(con)
    for t in "ABC":
        add_item(con, lib, t, lane="embedded")
    fake = FakeDeps()
    seen: list[int] = []
    inflight = 0

    async def slow_extract(p, i, *, readrate, timeout_s):
        nonlocal inflight
        inflight += 1
        seen.append(inflight)
        await asyncio.sleep(0.05)
        inflight -= 1
        return b"x"

    deps = fake.deps()
    deps.extract_embedded = slow_extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: FakeClient(), deps=deps, tick_s=0.01)
    async with running(crawler):
        await until(lambda: len(fake.indexed) == 3)
    assert max(seen) == 2


@pytest.mark.parametrize(("pace", "files"), [("gentle", 1), ("normal", 2), ("fast", 4)])
async def test_files_at_once_come_from_the_pace_table(path, con, pace, files):
    lib = add_library(con)
    for t in "ABCDEF":
        add_item(con, lib, t, lane="embedded")
    settings.set(con, "reading_pace", pace)
    fake = FakeDeps()
    seen: list[int] = []
    inflight = 0

    async def slow_extract(p, i, *, readrate, timeout_s):
        nonlocal inflight
        inflight += 1
        seen.append(inflight)
        await asyncio.sleep(0.05)
        inflight -= 1
        return b"x"

    deps = fake.deps()
    deps.extract_embedded = slow_extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: FakeClient(), deps=deps, tick_s=0.01)
    async with running(crawler):
        await until(lambda: len(fake.indexed) == 6)
    assert max(seen) == files


@pytest.mark.parametrize(("pace", "cpu", "rate", "state"), [("normal", 75, 16.0, "slowed"), ("normal", 90, 4.0, "slowed"),
                                                              ("gentle", 55, 8.0, "slowed"), ("fast", 96, 8.0, "slowed")])
async def test_machine_load_slows_reading_but_never_stops_it(path, con, pace, cpu, rate, state):
    add_item(con, add_library(con), "A", lane="embedded")
    settings.set(con, "reading_pace", pace)
    fake, client = FakeDeps(), FakeClient()
    client.cpu = cpu
    crawler = make(path, fake, client)
    seen: list[dict] = []
    real = fake.extract_embedded

    async def extract(*a, **kw):
        seen.append(crawler.status())            # what the status page shows while the file is being read
        return await real(*a, **kw)

    fake.extract_embedded = extract
    crawler._deps = fake.deps()
    async with running(crawler):
        await until(lambda: seen)
    assert (seen[0]["why"], seen[0]["state"]) == ("machine", state)
    assert seen[0]["state"] != "paused" and all(r["state"] != "paused" for r in seen)
    assert seen[0]["reason"] == "Reading slowly while the machine is busy."
    assert fake.extract_calls[0][2] == rate


async def test_unreadable_load_leaves_only_streams_counting(path, con):
    add_item(con, add_library(con), "A", lane="embedded")

    class Client(FakeClient):
        async def host_cpu(self):
            raise ConnectionError("down")

    fake = FakeDeps()
    async with running(make(path, fake, Client())):
        await until(lambda: len(fake.extract_calls) == 1)
    assert fake.extract_calls[0][2] is None


async def test_a_busy_machine_still_runs_the_small_downloads(path, con):
    api = add_item(con, add_library(con), "Api", lane="api")
    fake, client = FakeDeps(), FakeClient()
    client.cpu = 100
    async with running(make(path, fake, client)):
        await until(lambda: fake.indexed == [api])


async def test_slow_reading_waits_three_polls_to_speed_up(path, con):
    lib = add_library(con)
    for t in range(40):
        add_item(con, lib, f"T{t}", lane="embedded")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.05"))
    fake = FakeDeps()
    polls_after_clear: list[int] = []

    class Client(FakeClient):
        async def host_cpu(self):
            if self.cpu is None:
                polls_after_clear.append(1)
            return self.cpu

    client = Client()
    client.cpu = 90
    seen_at: list[int] = []
    real = fake.extract_embedded

    async def extract(*a, **kw):
        if kw["readrate"] is None:
            seen_at.append(len(polls_after_clear))
        result = await real(*a, **kw)
        await asyncio.sleep(0.1)    # a read takes time, so the queue outlasts the three polls on a fast machine
        return result

    fake.extract_embedded = extract
    crawler = make(path, fake, client)
    async with running(crawler):
        await until(lambda: len(fake.extract_calls) >= 1)
        client.cpu = None
        await until(lambda: seen_at, timeout=10)
    rates = [c[2] for c in fake.extract_calls]
    assert rates[0] == 4.0 and rates[-1] is None
    assert seen_at[0] >= 3          # three polls in a row that all found the machine free


async def test_busy_pressure_file_slows_reading_when_plex_gives_no_figure(path, con, monkeypatch):
    add_item(con, add_library(con), "A", lane="embedded")
    monkeypatch.setattr("plexiac.crawler.worker.read_pressure", lambda: 90.0)
    fake = FakeDeps()
    async with running(make(path, fake, FakeClient())):      # host_cpu returns None: the pressure file is next
        await until(lambda: len(fake.extract_calls) == 1)
    assert fake.extract_calls[0][2] == 4.0


def streams(n):
    return [{"rating_key": "1", "state": "playing", "transcode": False, "video_decision": "directplay"}] * n


def counting_deps(fake, seen):
    """Deps whose extraction counts the files in flight at once and records each call's read rate."""
    inflight = 0

    async def extract(p, i, *, readrate, timeout_s):
        nonlocal inflight
        inflight += 1
        seen.append((inflight, readrate))
        await asyncio.sleep(0.05)
        inflight -= 1
        return b"x"

    deps = fake.deps()
    deps.extract_embedded = extract
    return deps


@pytest.mark.parametrize(("pace", "n_streams", "files", "rate"),
                         [("normal", 3, 1, 4.0), ("normal", 1, 1, 16.0), ("fast", 3, 2, 32.0), ("fast", 5, 1, 8.0),
                          ("gentle", 2, 1, 2.0)])
async def test_the_worker_reads_the_files_and_rate_of_the_level(path, con, pace, n_streams, files, rate):
    lib = add_library(con)
    for t in "ABCDEF":
        add_item(con, lib, t, lane="embedded")
    settings.set(con, "reading_pace", pace)
    fake, seen = FakeDeps(), []
    crawler = Crawler(None, lambda: db.connect(path), lambda: FakeClient(streams(n_streams)),
                      deps=counting_deps(fake, seen), tick_s=0.01)
    async with running(crawler):
        await until(lambda: len(fake.indexed) == 6)
    assert max(n for n, _ in seen) == files
    assert {r for _, r in seen} == {rate}


async def test_a_new_pace_applies_at_once_without_waiting_three_polls(path, con):
    lib = add_library(con)
    for t in range(40):
        add_item(con, lib, f"T{t}", lane="embedded")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.1"))
    settings.set(con, "reading_pace", "gentle")        # one stream slows gentle; fast does not
    fake, polls = FakeDeps(), []

    class Client(FakeClient):
        async def host_cpu(self):
            polls.append(1)
            return None

    seen_at: list[int] = []
    real = fake.extract_embedded

    async def extract(*a, **kw):
        if kw["readrate"] is None:
            seen_at.append(len(polls))
        result = await real(*a, **kw)
        await asyncio.sleep(0.1)    # a read takes time, so the queue outlasts the change of pace on a fast machine
        return result

    fake.extract_embedded = extract
    crawler = make(path, fake, Client(streams(1)))
    async with running(crawler):
        await until(lambda: len(fake.extract_calls) >= 1)
        assert fake.extract_calls[0][2] == 8.0
        settings.set(con, "reading_pace", "fast")
        before = len(polls)
        await until(lambda: seen_at, timeout=10)
    assert seen_at[0] - before <= 2         # not the three polls a step up needs


async def test_status_follows_the_level_while_a_batch_is_running(path, con):
    add_item(con, add_library(con), "A", lane="embedded")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.05"))
    fake, client, release = FakeDeps(), FakeClient(), asyncio.Event()
    client.cpu = 75                                      # normal pace: slowed because the machine is busy
    started = asyncio.Event()

    async def extract(p, i, *, readrate, timeout_s):
        started.set()
        await release.wait()
        return b"x"

    deps = fake.deps()
    deps.extract_embedded = extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: client, deps=deps, tick_s=0.01)
    async with running(crawler):
        await asyncio.wait_for(started.wait(), 3)
        assert crawler.status()["reason"] == "Reading slowly while the machine is busy."
        client.cpu = None
        await until(lambda: crawler.status()["state"] == "running")        # the one long file is still being read
        assert crawler.status()["why"] == ""
        client.sessions_list = streams(3)
        await until(lambda: crawler.status()["reason"] == "Reading slowly while Plex is playing.")
        assert crawler.status()["state"] == "slowed"
        release.set()
        await until(lambda: len(fake.indexed) == 1)


async def test_a_step_from_slowed_to_slowest_restarts_the_reads_in_flight(path, con):
    lib = add_library(con)
    for t in "AB":
        add_item(con, lib, t, lane="embedded")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.05"))
    settings.set(con, "reading_pace", "fast")
    fake, client = FakeDeps(), FakeClient(streams(3))     # fast: slowed at 3 streams, two files at 32x
    rates: list[float | None] = []

    async def extract(p, i, *, readrate, timeout_s):
        rates.append(readrate)
        if readrate == 32.0:
            await asyncio.sleep(60)
        return b"x"

    deps = fake.deps()
    deps.extract_embedded = extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: client, deps=deps, tick_s=0.01)
    async with running(crawler):
        await until(lambda: rates.count(32.0) == 2)
        client.sessions_list = streams(5)                 # slowest: one file at 8x
        await until(lambda: len(fake.indexed) == 2)
    assert rates[2:] == [8.0, 8.0]


async def test_cancellation_leaves_the_job_pending(path, con):
    item = add_item(con, add_library(con), "A", lane="embedded")
    started = asyncio.Event()
    fake = FakeDeps()

    async def hang(p, i, *, readrate, timeout_s):
        started.set()
        await asyncio.sleep(60)

    deps = fake.deps()
    deps.extract_embedded = hang
    crawler = Crawler(None, lambda: db.connect(path), lambda: FakeClient(), deps=deps, tick_s=0.01)
    task = asyncio.create_task(crawler.run())
    await asyncio.wait_for(started.wait(), 3)
    assert crawler.status()["current"]["title"] == "A"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert states(path)[item] == "pending"
    assert fake.indexed == []


async def test_crawler_disabled_in_settings(path, con):
    add_item(con, add_library(con), "A")
    settings.set(con, "crawler_enabled", False)
    fake = FakeDeps()
    crawler = make(path, fake)
    async with running(crawler):
        await until(lambda: crawler.status()["state"] == "paused")
        await asyncio.sleep(0.05)
    assert fake.indexed == []


async def test_missing_plex_setup_is_reported(path, con):
    add_item(con, add_library(con), "A")

    def no_client():
        raise RuntimeError("Plex is not set up yet.")

    crawler = Crawler(None, lambda: db.connect(path), no_client, deps=FakeDeps().deps(), tick_s=0.01)
    async with running(crawler):
        await until(lambda: crawler.status()["reason"] == "Plex is not set up yet.")


async def test_a_library_switched_off_is_never_read_even_with_jobs_waiting(path, con):
    """The first sync queues every library; the person then switches one off. Nothing of it may be fetched or read."""
    on, off = add_library(con), add_library(con, "Home Videos")
    wanted = add_item(con, on, "Wanted")
    unwanted_api = add_item(con, off, "Private one")
    unwanted_file = add_item(con, off, "Private two", lane="embedded")
    con.execute("UPDATE library SET enabled = 0 WHERE id = ?", (off,))
    fake = FakeDeps()
    crawler = make(path, fake)
    async with running(crawler):
        await until(lambda: crawler.status()["state"] == "idle")       # idle although two jobs are still pending
        st = crawler.status()
    assert fake.indexed == [wanted]
    assert states(path) == {wanted: "done", unwanted_api: "pending", unwanted_file: "pending"}
    assert st["lanes"]["api"]["pending"] == 0 and st["lanes"]["embedded"]["pending"] == 0
    con.execute("UPDATE library SET enabled = 1 WHERE id = ?", (off,))  # switched on again: its jobs are still there
    async with running(crawler):
        await until(lambda: len(fake.indexed) == 3)


async def test_a_stricter_pace_set_mid_batch_restarts_the_reads_in_flight(path, con):
    lib = add_library(con)
    for t in "AB":
        add_item(con, lib, t, lane="embedded")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.05"))
    settings.set(con, "reading_pace", "fast")
    fake, client = FakeDeps(), FakeClient(streams(3))     # fast: slowed at 3 streams, two files at 32x
    rates: list[float | None] = []

    async def extract(p, i, *, readrate, timeout_s):
        rates.append(readrate)
        if readrate == 32.0:
            await asyncio.sleep(60)
        return b"x"

    deps = fake.deps()
    deps.extract_embedded = extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: client, deps=deps, tick_s=0.01)
    async with running(crawler):
        await until(lambda: rates.count(32.0) == 2)
        settings.set(con, "reading_pace", "gentle")       # the setting changes while the batch runs
        await until(lambda: len(fake.indexed) == 2)
    assert rates[2:] == [2.0] * (len(rates) - 2) and 2.0 in rates


class RaisingStats(FakeClient):
    def __init__(self, *a):
        super().__init__(*a)
        self.fail = True
        self.calls = 0

    async def host_cpu(self):
        self.calls += 1
        if self.fail:
            raise RuntimeError("statistics unavailable")
        return self.cpu


async def test_a_raising_statistics_call_falls_back_to_the_pressure_file(path, con, monkeypatch):
    add_item(con, add_library(con), "A", lane="embedded")
    monkeypatch.setattr("plexiac.crawler.worker.read_pressure", lambda: 90.0)
    fake = FakeDeps()
    async with running(make(path, fake, RaisingStats())):
        await until(lambda: len(fake.extract_calls) == 1)
    assert fake.extract_calls[0][2] == 4.0          # normal pace at 90 percent load reads slowly


async def test_a_failing_statistics_call_is_logged_once_per_failure_run(path, con, caplog):
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.01"))
    client = RaisingStats()
    crawler = make(path, FakeDeps(), client)
    caplog.set_level("WARNING", logger="plexiac.crawler.worker")

    def warnings():
        return [r for r in caplog.records if "resource statistics" in r.getMessage()]

    async with running(crawler):
        await until(lambda: client.calls >= 4)
        assert len(warnings()) == 1
        client.fail = False
        mark = client.calls
        await until(lambda: client.calls >= mark + 3)
        assert len(warnings()) == 1
        client.fail = True
        mark = client.calls
        await until(lambda: client.calls >= mark + 4)
    assert len(warnings()) == 2


def set_duration(con, item_id: int, minutes: int) -> None:
    con.execute("UPDATE item SET duration_ms = ? WHERE id = ?", (minutes * 60_000, item_id))


async def test_a_long_title_at_the_slowest_gentle_level_is_given_time_to_finish(path, con):
    """Gentle at its slowest reads at 2x, so 100 minutes take 3000 s: the limit handed to the read must exceed that."""
    item = add_item(con, add_library(con), "A", lane="embedded")
    set_duration(con, item, 100)
    settings.set(con, "reading_pace", "gentle")
    seen: list[tuple[float | None, float]] = []

    async def extract(p, i, *, readrate, timeout_s):
        seen.append((readrate, timeout_s))
        return b"x"

    fake = FakeDeps()
    deps = fake.deps()
    deps.extract_embedded = extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: FakeClient(streams(2)), deps=deps, tick_s=0.01)
    async with running(crawler):
        await until(lambda: len(fake.indexed) == 1)
    (rate, limit), = seen
    assert rate == 2.0
    assert limit > 100 * 60 / rate
    assert limit == pytest.approx(100 * 60 / rate * 1.25 + 60)


def test_the_read_limit_follows_the_rate_and_the_length():
    from plexiac.crawler.worker import EXTRACT_TIMEOUT_S, extract_limit_s
    assert extract_limit_s(None, 100 * 60_000) == EXTRACT_TIMEOUT_S              # as fast as the disk allows: unchanged
    assert extract_limit_s(None, 0) == EXTRACT_TIMEOUT_S
    assert extract_limit_s(16.0, 100 * 60_000) == EXTRACT_TIMEOUT_S              # a quick read keeps the fixed limit
    assert extract_limit_s(2.0, 100 * 60_000) == pytest.approx(6000 / 2 * 1.25 + 60)
    assert extract_limit_s(2.0, 0) >= 4 * 3600 / 2                               # unknown length: covers four hours
    assert extract_limit_s(4.0, 0) >= 4 * 3600 / 4


async def test_a_read_restarted_at_a_slower_level_gets_the_limit_of_its_new_rate(path, con):
    item = add_item(con, add_library(con), "A", lane="embedded")
    set_duration(con, item, 100)
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.05"))
    settings.set(con, "reading_pace", "gentle")
    fake, client = FakeDeps(), FakeClient(streams(1))    # gentle: slowed at 1 stream, 8x
    seen: list[tuple[float | None, float]] = []
    first = asyncio.Event()

    async def extract(p, i, *, readrate, timeout_s):
        seen.append((readrate, timeout_s))
        if readrate == 8.0:
            first.set()
            await asyncio.Event().wait()
        return b"x"

    deps = fake.deps()
    deps.extract_embedded = extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: client, deps=deps, tick_s=0.01)
    async with running(crawler):
        await asyncio.wait_for(first.wait(), 3)
        client.sessions_list = streams(2)                # slowest: 2x
        await until(lambda: len(fake.indexed) == 1)
    assert [r for r, _ in seen] == [8.0, 2.0]
    assert seen[1][1] > 100 * 60 / 2


async def test_pause_cancels_the_read_in_flight_and_the_job_goes_back_to_pending(path, con):
    item = add_item(con, add_library(con), "A", lane="embedded")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "30"))
    started, cancelled = asyncio.Event(), asyncio.Event()
    reads: list[int] = []

    async def extract(p, i, *, readrate, timeout_s):
        reads.append(i)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    fake = FakeDeps()
    deps = fake.deps()
    deps.extract_embedded = extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: FakeClient(), deps=deps, tick_s=0.01)
    async with running(crawler):
        await asyncio.wait_for(started.wait(), 3)
        crawler.pause()
        await asyncio.wait_for(cancelled.wait(), 3)
        await until(lambda: states(path)[item] == "pending" and crawler.status()["current"] is None)
        await asyncio.sleep(0.1)
        assert states(path)[item] == "pending" and len(reads) == 1      # not read again while paused
        assert states(path, "job", "attempts")[item] == 0
        assert crawler.status()["state"] == "paused" and "Paused" in crawler.status()["reason"]


async def test_a_pause_and_resume_between_two_polls_does_not_make_the_batch_poll_without_waiting(path, con):
    add_item(con, add_library(con), "A", lane="embedded")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.05"))
    started, inside, gate = asyncio.Event(), asyncio.Event(), asyncio.Event()
    polls: list[int] = []
    hold = {"next": False}

    class Client(FakeClient):
        async def host_cpu(self):
            polls.append(1)
            if hold["next"]:
                hold["next"] = False
                inside.set()
                await gate.wait()
            return None

    async def extract(p, i, *, readrate, timeout_s):
        started.set()
        await asyncio.Event().wait()

    deps = FakeDeps().deps()
    deps.extract_embedded = extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: Client(), deps=deps, tick_s=0.01)
    async with running(crawler):
        await asyncio.wait_for(started.wait(), 3)
        hold["next"] = True
        await asyncio.wait_for(inside.wait(), 3)         # the batch loop is inside a poll and cannot look at the pause
        crawler.pause()
        crawler.resume()
        gate.set()
        await asyncio.sleep(0.05)
        before = len(polls)
        await asyncio.sleep(0.5)
        assert len(polls) - before <= 25                 # about one poll per 0.05 s, not one per pass of a loop that never waits


async def test_a_level_change_while_paused_does_not_replace_the_paused_status(path, con):
    add_item(con, add_library(con), "A", lane="embedded")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.05"))
    started = asyncio.Event()
    client = FakeClient(streams(1))                      # slowed because of one stream

    async def extract(p, i, *, readrate, timeout_s):
        started.set()
        await asyncio.Event().wait()

    fake = FakeDeps()
    deps = fake.deps()
    deps.extract_embedded = extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: client, deps=deps, tick_s=0.01)
    async with running(crawler):
        await asyncio.wait_for(started.wait(), 3)
        crawler.pause()
        client.sessions_list = []                        # the level goes back to full meanwhile (after three polls)
        for _ in range(60):                              # 0.6 s, well past the three polls of 0.05 s
            st = crawler.status()
            assert st["state"] == "paused" and "Paused" in st["reason"]
            await asyncio.sleep(0.01)


async def test_resume_reads_the_same_title_again_and_finishes_it(path, con):
    item = add_item(con, add_library(con), "A", lane="embedded")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "30"))
    started, cancelled = asyncio.Event(), asyncio.Event()
    calls: list[int] = []

    async def extract(p, i, *, readrate, timeout_s):
        calls.append(i)
        if len(calls) == 1:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return b"x"

    fake = FakeDeps()
    deps = fake.deps()
    deps.extract_embedded = extract
    crawler = Crawler(None, lambda: db.connect(path), lambda: FakeClient(), deps=deps, tick_s=0.01)
    async with running(crawler):
        await asyncio.wait_for(started.wait(), 3)
        crawler.pause()
        await asyncio.wait_for(cancelled.wait(), 3)
        await until(lambda: states(path)[item] == "pending")
        crawler.resume()
        await until(lambda: len(fake.indexed) == 1)
    assert calls == [2, 2] and states(path)[item] == "done"
    assert states(path, "job", "attempts")[item] == 0


async def test_a_pause_during_a_tick_is_not_overwritten_by_the_announcement(path, con):
    """pause() lands while the tick waits on Plex; the tick then claims a job and announces. Without the guard in
    _announce the status flips from paused to running."""
    add_item(con, add_library(con), "A")
    inside, release = asyncio.Event(), asyncio.Event()

    class SlowSessions(FakeClient):
        async def sessions(self):
            inside.set()
            await release.wait()
            return []

    crawler = make(path, FakeDeps(), SlowSessions())
    async with running(crawler):
        await asyncio.wait_for(inside.wait(), 3)
        crawler.pause()
        # every change is recorded: the wrong one lasts only until the claimed job is cancelled, too short to sample
        seen, set_state = [], crawler._set
        crawler._set = lambda state, reason: (seen.append(state), set_state(state, reason))
        release.set()
        await until(lambda: "paused" in seen)       # the next tick: the one that was under way has ended
        assert set(seen) == {"paused"}, seen
        assert "Paused" in crawler.status()["reason"]


async def test_pause_reason_survives_a_tick_and_resume_clears_it(path, con):
    crawler = make(path, FakeDeps())
    crawler.pause("Waiting for a thing.")
    async with running(crawler):
        await asyncio.sleep(0.1)
        assert crawler.status()["state"] == "paused" and crawler.status()["reason"] == "Waiting for a thing."
        crawler.resume()
        assert crawler.status()["state"] != "paused"
