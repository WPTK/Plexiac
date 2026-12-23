"""Clip renders after the release-gate review: whole-render single flight, cancellation, pins, Dolby Vision last resort."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from plexiac.media import clip, probe
from plexiac.media.runner import Cancelled, FFmpegError, Runner
from test_media_clip import ffmpeg_children, make_ctx, tmp_files

pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]


def _make(path: Path, vf: str, seconds: int = 6, *extra: str) -> Path:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", vf, "-t", str(seconds),
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", *extra, str(path)], check=True)
    return path


@pytest.fixture(scope="module")
def noisy(tmp_path_factory) -> Path:
    """Noise does not compress, so a small-preset GIF is over budget and takes several attempts."""
    return _make(tmp_path_factory.mktemp("noisy") / "noise.mp4", "testsrc2=size=960x540:rate=25,noise=alls=60:allf=t")


@pytest.fixture(scope="module")
def plain(tmp_path_factory) -> Path:
    return _make(tmp_path_factory.mktemp("plain") / "plain.mp4", "testsrc2=size=320x180:rate=25", 10, "-g", "25")


async def test_identical_concurrent_over_budget_gifs_both_succeed_with_one_file(tmp_path, noisy) -> None:
    ctx, item = make_ctx(tmp_path, noisy)
    results = await asyncio.gather(*(clip.render_clip(ctx, item, 0, 5000, fmt="gif", preset="small")
                                     for _ in range(2)), return_exceptions=True)
    assert not [r for r in results if isinstance(r, BaseException)], results
    assert results[0].path == results[1].path and results[0].path.is_file()
    assert results[0].attempts >= 2
    assert tmp_files(ctx) == []


async def test_cancelling_one_of_two_waiters_keeps_the_render_for_the_other(tmp_path, noisy) -> None:
    ctx, item = make_ctx(tmp_path, noisy)
    first, second = asyncio.Event(), asyncio.Event()
    a = asyncio.ensure_future(clip.render_clip(ctx, item, 0, 5000, fmt="gif", preset="small", cancel=first))
    b = asyncio.ensure_future(clip.render_clip(ctx, item, 0, 5000, fmt="gif", preset="small", cancel=second))
    await asyncio.sleep(0.4)
    first.set()
    with pytest.raises(Cancelled):
        await a
    result = await b
    assert result.path.is_file() and result.bytes > 0
    assert tmp_files(ctx) == [] and ctx.flights.active() == 0


async def test_cancelling_every_waiter_stops_the_work_and_cleans_up(tmp_path, noisy) -> None:
    ctx, item = make_ctx(tmp_path, noisy)
    first, second = asyncio.Event(), asyncio.Event()
    a = asyncio.ensure_future(clip.render_clip(ctx, item, 0, 5000, fmt="gif", preset="small", cancel=first))
    b = asyncio.ensure_future(clip.render_clip(ctx, item, 0, 5000, fmt="gif", preset="small", cancel=second))
    await asyncio.sleep(0.4)
    first.set()
    second.set()
    results = await asyncio.gather(a, b, return_exceptions=True)
    assert all(isinstance(r, Cancelled) for r in results), results
    assert ctx.flights.active() == 0 and tmp_files(ctx) == [] and ffmpeg_children() == []
    assert ctx.cache.usage()["entries"] == 0


class FailingToneMapRunner(Runner):
    async def run(self, args, **kwargs):
        if any("zscale" in a for a in args):
            raise FFmpegError(1, "no path between colorspaces", [])
        return await super().run(args, **kwargs)


async def test_clip_of_a_dv5_file_without_a_signalled_transfer_falls_back_to_no_tone_mapping(tmp_path, plain) -> None:
    ctx, item = make_ctx(tmp_path, plain, runner=FailingToneMapRunner(workers=2))
    await probe.facts(ctx, item)
    con = ctx.connect()
    row = con.execute("SELECT facts FROM probe WHERE item_id = ?", (item,)).fetchone()
    con.execute("UPDATE probe SET facts = ? WHERE item_id = ?", (json.dumps({**json.loads(row[0]), "hdr": "DV5"}), item))
    con.close()
    result = await clip.render_clip(ctx, item, 0, 2000, fmt="webp", preset="small")
    assert result.approximate_colour is True and result.path.is_file()


async def test_pinned_clip_and_poster_survive_eviction(tmp_path, plain) -> None:
    ctx, item = make_ctx(tmp_path, plain, cap=1)
    hold = ctx.cache.holder()
    result = await clip.render_clip(ctx, item, 0, 2000, fmt="webp", preset="small", hold=hold)
    other = await clip.render_clip(ctx, item, 3000, 5000, fmt="webp", preset="small")
    assert result.path.is_file() and result.poster is not None and result.poster.is_file()
    assert other.path.is_file()
    hold.release()
    await clip.render_clip(ctx, item, 6000, 8000, fmt="webp", preset="small")
    assert not result.path.is_file()


async def test_clips_cached_before_the_caption_change_are_not_reused(tmp_path, plain, monkeypatch) -> None:
    """Captions draw with new fallback faces and right-to-left order, so clips cached by the first key are stale."""
    ctx, item = make_ctx(tmp_path, plain)
    made: list[tuple] = []
    real = ctx.cache.key
    monkeypatch.setattr(ctx.cache, "key", lambda *parts: (made.append(parts), real(*parts))[1])
    await clip.render_clip(ctx, item, 0, 1000, fmt="gif", preset="small")
    assert [p[0] for p in made if str(p[0]).startswith("clip-v")] == ["clip-v2"]
