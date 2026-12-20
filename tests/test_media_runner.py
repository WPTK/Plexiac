from __future__ import annotations

import asyncio
import shutil
import time

import pytest

from plexiac.media.runner import Busy, Cancelled, FFmpegError, Runner

pytestmark = [pytest.mark.ffmpeg,
              pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]


def paced(seconds: float) -> list[str]:
    """A source that runs in real time, so the job lasts `seconds` whatever the machine."""
    return ["-re", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=25", "-t", str(seconds), "-f", "null", "-"]


async def until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(0.02)


async def test_never_more_than_n_processes_at_once() -> None:
    runner = Runner(workers=2)
    peak = 0

    async def watch() -> None:
        nonlocal peak
        while True:
            peak = max(peak, runner.stats()["running"])
            await asyncio.sleep(0.01)

    watcher = asyncio.create_task(watch())
    await asyncio.gather(*(runner.run(paced(0.8), weight_mb=10, timeout_s=20) for _ in range(5)))
    watcher.cancel()
    assert peak == 2
    assert runner.stats() == {"running": 0, "waiting": 0, "memory_mb": 0, "completed": 5, "failed": 0, "cancelled": 0}


async def test_busy_when_the_queue_is_full() -> None:
    runner = Runner(workers=1, queue_limit=1)
    first = asyncio.create_task(runner.run(paced(1), weight_mb=10, timeout_s=20))
    second = asyncio.create_task(runner.run(paced(1), weight_mb=10, timeout_s=20))
    await asyncio.sleep(0.05)
    with pytest.raises(Busy):
        await runner.run(paced(1), weight_mb=10, timeout_s=20)
    await asyncio.gather(first, second)


async def test_single_flight_shares_one_process() -> None:
    runner = Runner(workers=3)
    a, b = await asyncio.gather(
        runner.run(paced(0.5), weight_mb=10, timeout_s=20, key="same", capture_stdout=True),
        runner.run(paced(0.5), weight_mb=10, timeout_s=20, key="same", capture_stdout=True))
    assert a == b
    assert runner.stats()["completed"] == 1


async def test_cancel_event_kills_the_process() -> None:
    runner = Runner(workers=1)
    cancel = asyncio.Event()
    job = asyncio.create_task(runner.run(paced(600), weight_mb=10, timeout_s=900, cancel=cancel))
    await until(lambda: runner.stats()["running"] == 1)
    started = time.monotonic()
    cancel.set()
    with pytest.raises(Cancelled):
        await job
    assert time.monotonic() - started < 3.5
    assert runner.stats()["running"] == 0                  # the process is gone by the time Cancelled arrives
    assert runner.stats()["cancelled"] == 1


async def test_cancelling_the_task_kills_the_process() -> None:
    runner = Runner(workers=1)
    job = asyncio.create_task(runner.run(paced(600), weight_mb=10, timeout_s=900))
    await until(lambda: runner.stats()["running"] == 1)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert runner.stats()["running"] == 0
    assert runner.stats()["cancelled"] == 1


async def test_shared_run_stops_only_when_every_waiter_has_gone() -> None:
    runner = Runner(workers=1)
    cancel = asyncio.Event()
    leaver = asyncio.create_task(runner.run(paced(1), weight_mb=10, timeout_s=20, key="k", cancel=cancel))
    stayer = asyncio.create_task(runner.run(paced(1), weight_mb=10, timeout_s=20, key="k"))
    await until(lambda: runner.stats()["running"] == 1)
    cancel.set()
    with pytest.raises(Cancelled):
        await leaver
    assert await stayer == b""
    assert runner.stats()["completed"] == 1


async def test_cancel_while_waiting_for_a_worker() -> None:
    runner = Runner(workers=1)
    blocker = asyncio.create_task(runner.run(paced(1), weight_mb=10, timeout_s=20))
    await until(lambda: runner.stats()["running"] == 1)
    cancel = asyncio.Event()
    waiting = asyncio.create_task(runner.run(paced(1), weight_mb=10, timeout_s=20, cancel=cancel))
    await until(lambda: runner.stats()["waiting"] == 1)
    cancel.set()
    with pytest.raises(Cancelled):
        await waiting
    await blocker
    assert runner.stats()["waiting"] == 0
    assert runner.stats()["running"] == 0


async def test_timeout_kills_the_process() -> None:
    runner = Runner(workers=1)
    started = time.monotonic()
    with pytest.raises(FFmpegError) as caught:
        await runner.run(paced(600), weight_mb=10, timeout_s=0.5)
    assert time.monotonic() - started < 4
    assert "timed out" in caught.value.stderr_tail
    await until(lambda: runner.stats()["running"] == 0)
    assert runner.stats()["failed"] == 1


async def test_error_carries_the_stderr_tail_but_not_the_media_path() -> None:
    runner = Runner(workers=1)
    secret = "/no_such_library_dir/Private Name.mkv"
    with pytest.raises(FFmpegError) as caught:
        await runner.run(["-i", secret, "-f", "null", "-"], weight_mb=10, timeout_s=20)
    err = caught.value
    assert err.returncode != 0
    assert err.stderr_tail.strip()
    assert len(err.stderr_tail) <= 2048
    for text in (str(err), err.stderr_tail, " ".join(err.cmd)):
        assert "no_such_library_dir" not in text
        assert "Private Name" not in text
    assert "<input>" in err.cmd


async def test_probe_json_returns_parsed_output() -> None:
    runner = Runner(workers=1)
    data = await runner.probe_json(["-show_streams", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=5:duration=1"])
    assert data["streams"][0]["width"] == 64


async def test_missing_binary_is_reported_as_an_error() -> None:
    runner = Runner(workers=1, ffmpeg="ffmpeg-that-does-not-exist")
    with pytest.raises(FileNotFoundError):
        await runner.run(["-version"], weight_mb=10, timeout_s=5)
    assert runner.stats()["failed"] == 1
