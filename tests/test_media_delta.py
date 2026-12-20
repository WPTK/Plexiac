"""Follow-up review fixes for the media pipeline: pins, locks, ticks, eviction races."""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest

from plexiac import db
from plexiac.media.cache import DiskCache


@pytest.fixture
def make_cache(tmp_path: Path):
    db_path = tmp_path / "plexiac.db"
    db.open_database(db_path).close()

    def make(cap: int) -> DiskCache:
        return DiskCache(lambda: db.connect(db_path), tmp_path / "cache", cap)
    return make


def _key(n: int) -> str:
    return f"{n:02x}" + "0" * 62


async def test_cancelling_a_pin_mid_flight_leaves_nothing_pinned(make_cache, monkeypatch) -> None:
    cache = make_cache(10_000)
    cache.put(_key(1), "still", b"x", ".jpg")
    real = Path.is_file

    def slow(self: Path) -> bool:
        time.sleep(0.3)
        return real(self)
    monkeypatch.setattr(Path, "is_file", slow)
    hold = cache.holder()
    task = asyncio.create_task(hold.add(_key(1)))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.4)                    # the worker thread has finished by now
    hold.release()
    assert cache._pins == {}


async def test_a_failing_task_group_of_pins_leaves_nothing_pinned(make_cache) -> None:
    cache = make_cache(10_000)
    for n in (1, 2, 3):
        cache.put(_key(n), "still", b"x", ".jpg")
    hold = cache.holder()

    async def one(n: int) -> None:
        if n == 3:
            await asyncio.sleep(0.01)
            raise RuntimeError("render failed")
        await hold.add(_key(n))
        await asyncio.sleep(1)
    with pytest.raises(ExceptionGroup):
        async with asyncio.TaskGroup() as group:
            for n in (1, 2, 3):
                group.create_task(one(n))
    hold.release()
    await asyncio.sleep(0.2)
    assert cache._pins == {}


def test_release_does_not_wait_for_a_slow_eviction(make_cache, monkeypatch) -> None:
    cache = make_cache(100)
    for n in (1, 2, 3):
        cache.put(_key(n), "still", b"xxxx", ".jpg")
        time.sleep(0.002)
    cache.cap_bytes = 5
    assert cache.pin(_key(3))
    inside, go = threading.Event(), threading.Event()
    real = cache._remove

    def slow(rel: str) -> bool:
        inside.set()
        go.wait(5)
        return real(rel)
    monkeypatch.setattr(cache, "_remove", slow)
    worker = threading.Thread(target=cache.evict)
    worker.start()
    try:
        assert inside.wait(5)
        start = time.monotonic()
        cache.unpin(_key(3))
        assert time.monotonic() - start < 0.2
    finally:
        go.set()
        worker.join(5)


def test_a_pin_of_a_key_being_deleted_fails_cleanly(make_cache, monkeypatch) -> None:
    cache = make_cache(100)
    cache.put(_key(1), "still", b"xxxx", ".jpg")
    time.sleep(0.002)
    cache.put(_key(2), "still", b"xxxx", ".jpg")
    cache.cap_bytes = 5
    inside, go = threading.Event(), threading.Event()
    real = cache._remove

    def slow(rel: str) -> bool:
        inside.set()
        go.wait(5)
        return real(rel)
    monkeypatch.setattr(cache, "_remove", slow)
    worker = threading.Thread(target=cache.evict)
    worker.start()
    try:
        assert inside.wait(5)
        assert cache.pin(_key(1)) is False
        assert cache._pins == {}
    finally:
        go.set()
        worker.join(5)


def test_ticks_are_strictly_increasing_across_threads(make_cache) -> None:
    cache = make_cache(10)
    seen: list[int] = []

    def run() -> None:
        seen.extend(cache._tick() for _ in range(2000))
    threads = [threading.Thread(target=run) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(seen)) == len(seen) == 12_000


def test_evict_leaves_an_entry_that_was_replaced_after_it_was_chosen(make_cache, monkeypatch) -> None:
    cache = make_cache(100)
    for n in (1, 2, 3):
        cache.put(_key(n), "still", b"xxxx", ".jpg")
        time.sleep(0.002)
    cache.cap_bytes = 5
    real = cache._remove
    state = {"done": False}

    def racing(rel: str) -> bool:
        ok = real(rel)
        if not state["done"]:
            state["done"] = True
            cache.put(_key(2), "still", b"new-bytes", ".jpg")      # a put replaces key 2 mid-eviction
        return ok
    monkeypatch.setattr(cache, "_remove", racing)
    cache.evict(keep=_key(3))
    path = cache.get(_key(2))
    assert path is not None and path.read_bytes() == b"new-bytes"


def test_the_last_unpin_runs_one_eviction_when_over_the_cap(make_cache) -> None:
    cache = make_cache(5)
    cache.put(_key(1), "still", b"xxxx", ".jpg")
    assert cache.pin(_key(1))
    time.sleep(0.002)
    cache.put(_key(2), "still", b"xxxx", ".jpg")        # key 1 is pinned, so the cache stays over its cap
    assert cache.usage()["bytes"] > 5
    cache.unpin(_key(1))
    assert cache._sweep is not None
    cache._sweep.join(5)
    assert cache.usage()["bytes"] <= 5
