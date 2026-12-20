"""A render is pinned before it is looked up or produced, so no eviction can fall between the store and the pin."""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from plexiac.media import clip, frames
from plexiac.media.cache import DiskCache
from plexiac.media.runner import Runner
from test_media_clip import make_ctx

pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]


@pytest.fixture(scope="module")
def source(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("pinsrc") / "plain.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
                    "-t", "10", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "25",
                    str(path)], check=True)
    return path


def evict_now(ctx) -> None:
    """Let the background pass that `release` starts finish, then run one of our own: nothing is left racing."""
    sweep = ctx.cache._sweep
    if sweep is not None:
        sweep.join()
    ctx.cache.evict()


def sweep_after_every_put(ctx) -> None:
    """The background eviction pass that follows the last unpin, run right after each store: the worst timing."""
    real = ctx.cache.put

    def put(key, kind, data, suffix):
        path = real(key, kind, data, suffix)
        ctx.cache.evict()               # no `keep`: whatever is not pinned goes, with a cap below one entry
        return path
    ctx.cache.put = put


async def test_a_still_and_a_strip_survive_an_eviction_after_the_store(tmp_path, source) -> None:
    ctx, item = make_ctx(tmp_path, source, cap=1)
    sweep_after_every_put(ctx)
    hold = ctx.cache.holder()
    still = await frames.still(ctx, item, 1000, height=100, hold=hold)
    strip = await frames.strip(ctx, item, 5000, count=3, span_ms=2000, hold=hold)
    assert still.path.is_file() and all(r.path.is_file() for r in strip)
    hold.release()
    evict_now(ctx)                                                      # after release they are evictable again
    assert not still.path.is_file() and not any(r.path.is_file() for r in strip)


@pytest.mark.parametrize("fmt", ["webp", "mp4", "gif"])
async def test_a_clip_and_its_poster_survive_an_eviction_after_the_store(tmp_path, source, fmt) -> None:
    ctx, item = make_ctx(tmp_path, source, cap=1)
    sweep_after_every_put(ctx)
    hold = ctx.cache.holder()
    result = await clip.render_clip(ctx, item, 0, 2000, fmt=fmt, preset="small", hold=hold)
    assert result.path.is_file() and result.poster is not None and result.poster.is_file()
    hold.release()
    evict_now(ctx)
    assert not result.path.is_file() and not result.poster.is_file()


async def test_a_clip_without_a_holder_is_not_left_pinned(tmp_path, source) -> None:
    ctx, item = make_ctx(tmp_path, source, cap=1)
    await clip.render_clip(ctx, item, 0, 2000, fmt="webp", preset="small")
    assert ctx.cache._pins == {}


class Stuck(Runner):
    """A runner whose FFmpeg never finishes: the render waits inside the single flight."""

    def __init__(self) -> None:
        super().__init__(workers=2)
        self.inside = asyncio.Event()

    async def run(self, args, **kwargs):
        self.inside.set()
        await asyncio.Event().wait()


async def test_cancelling_a_still_while_it_renders_leaves_no_pin(tmp_path, source) -> None:
    runner = Stuck()
    ctx, item = make_ctx(tmp_path, source, runner=runner)
    hold = ctx.cache.holder()
    task = asyncio.ensure_future(frames.still(ctx, item, 1000, height=100, hold=hold))
    await runner.inside.wait()
    assert ctx.cache._pins != {}                                        # counted before the render started
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ctx.cache._pins == {} and hold._keys == [] and ctx.flights.active() == 0


async def test_cancelling_a_clip_while_it_renders_leaves_no_pin(tmp_path, source) -> None:
    runner = Stuck()
    ctx, item = make_ctx(tmp_path, source, runner=runner)
    hold = ctx.cache.holder()
    task = asyncio.ensure_future(clip.render_clip(ctx, item, 0, 2000, fmt="webp", preset="small", hold=hold))
    await runner.inside.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ctx.cache._pins == {} and hold._keys == []
    runner.inside.clear()
    own = asyncio.ensure_future(clip.render_clip(ctx, item, 0, 2000, fmt="webp", preset="small"))   # no holder at all
    await runner.inside.wait()
    own.cancel()
    with pytest.raises(asyncio.CancelledError):
        await own
    assert ctx.cache._pins == {}


@pytest.mark.parametrize("what", ["still", "clip"])
async def test_cancelling_during_the_final_check_leaves_no_pin(tmp_path, source, monkeypatch, what) -> None:
    ctx, item = make_ctx(tmp_path, source)
    inside, go = threading.Event(), threading.Event()
    real = DiskCache.confirm

    def slow(self, key):
        inside.set()
        go.wait(5)
        return real(self, key)
    monkeypatch.setattr(DiskCache, "confirm", slow)
    hold = ctx.cache.holder()
    work = (frames.still(ctx, item, 1000, height=100, hold=hold) if what == "still"
            else clip.render_clip(ctx, item, 0, 2000, fmt="webp", preset="small", hold=hold))
    task = asyncio.ensure_future(work)
    await asyncio.to_thread(inside.wait, 30)
    task.cancel()
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ctx.cache._pins == {} and hold._keys == []
