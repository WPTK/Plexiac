"""Stills and preview strips cut on demand from the original file, cached on disk."""
from __future__ import annotations

import asyncio
import contextlib
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from plexiac import settings
from plexiac.media import chains, probe
from plexiac.media.context import MediaContext
from plexiac.media.runner import Cancelled, FFmpegError
from plexiac.models import MediaFacts

APPROX_SUFFIX = ".approx.jpg"       # the cached file's name records that the colours are approximate
PLACEBO_TIMEOUT_FACTOR = 3          # the software Vulkan path is slow; give it longer before falling back

_workdir_users: dict[Path, int] = {}


@dataclass(frozen=True)
class FrameResult:
    path: Path
    width: int
    height: int
    approximate_colour: bool = False


@dataclass(frozen=True)
class _Plan:
    """Everything one request needs from the database, read once."""
    facts: MediaFacts
    crop: str | None
    still_height: int
    tonemap: str
    threads: int
    timeout_s: float


@contextmanager
def _workdir(base: Path, name: str) -> Iterator[Path]:
    """A scratch directory shared by identical concurrent requests; the last one out removes it."""
    path = base / name
    path.mkdir(parents=True, exist_ok=True)
    _workdir_users[path] = _workdir_users.get(path, 0) + 1
    try:
        yield path
    finally:
        _workdir_users[path] -= 1
        if not _workdir_users[path]:
            del _workdir_users[path]
            shutil.rmtree(path, ignore_errors=True)


async def _plan(ctx: MediaContext, item_id: int) -> _Plan:
    f = await probe.facts(ctx, item_id)
    crop = await probe.crop(ctx, item_id)
    con = ctx.connect()
    try:
        return _Plan(f, crop, settings.get(con, "still_height"), settings.get(con, "tonemap"),
                     settings.get(con, "ffmpeg_threads"), settings.get(con, "still_timeout_s"))
    finally:
        con.close()


def _clamp(f: MediaFacts, t_ms: int) -> int:
    """Keep `t_ms` inside the file, two frames short of the end so a frame exists there."""
    return max(0, min(t_ms, f.duration_ms - int(2000 / f.fps) - 1))


def _result(path: Path) -> FrameResult:
    with Image.open(path) as image:
        width, height = image.size
    return FrameResult(path, width, height, path.name.endswith(APPROX_SUFFIX))


_LOCKS: dict[str, list] = {}      # key -> [lock, users]; an entry exists only while someone holds or awaits it


@contextlib.asynccontextmanager
async def _one_at_a_time(key: str):
    entry = _LOCKS.setdefault(key, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0 and _LOCKS.get(key) is entry:
            del _LOCKS[key]


async def _still(ctx: MediaContext, plan: _Plan, t_ms: int, height: int | None, accurate: bool,
                 cancel: asyncio.Event | None) -> FrameResult:
    f = plan.facts
    t_ms = _clamp(f, t_ms)
    height = height or plan.still_height
    placebo = f.hdr == "DV5" and ctx.dv5_placebo
    key = ctx.cache.key("frame-v1", f.fingerprint, t_ms, height, plan.crop, accurate, plan.tonemap, placebo)
    hit = ctx.cache.get(key)
    if hit is not None:
        return _result(hit)
    async with _one_at_a_time(key):
        # Two requests for the same picture used to share one work folder and one FFmpeg run, and the first to finish
        # removed the folder under the second ("FFmpeg wrote no frame"). Now the second waits and finds the cache hit.
        hit = ctx.cache.get(key)
        if hit is not None:
            return _result(hit)
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled while waiting for the same picture")
        return await _make_still(ctx, plan, f, t_ms, height, accurate, cancel, key, placebo)


async def _make_still(ctx: MediaContext, plan: _Plan, f: MediaFacts, t_ms: int, height: int, accurate: bool,
                      cancel: asyncio.Event | None, key: str, placebo: bool) -> FrameResult:
    with _workdir(ctx.tmp_dir, key[:24]) as work:
        out = work / "frame.jpg"
        approximate = f.hdr == "DV5"
        for use_placebo in ([True, False] if placebo else [False]):
            out.unlink(missing_ok=True)
            args = chains.still_cmd(f, t_ms, str(out), height=height, crop=plan.crop, accurate=accurate,
                                    tonemap=plan.tonemap, threads=plan.threads, dv5_placebo=use_placebo)
            timeout = plan.timeout_s * (PLACEBO_TIMEOUT_FACTOR if use_placebo else 1)
            try:
                await ctx.runner.run(args, timeout_s=timeout, cancel=cancel, key=f"{key}:{use_placebo}")
            except FFmpegError:
                if use_placebo:
                    continue            # any failure of the special path: retry with the plain chain
                raise
            approximate = f.hdr == "DV5" and not use_placebo
            break
        done = ctx.cache.get(key)       # an identical request that shared the run may have stored it already
        if done is None:
            if not out.is_file():
                raise FFmpegError(0, "FFmpeg wrote no frame", [])
            done = ctx.cache.put(key, "still" if accurate else "preview", out, APPROX_SUFFIX if approximate else ".jpg")
    return _result(done)


async def still(ctx: MediaContext, item_id: int, t_ms: int, *, height: int | None = None, accurate: bool = True,
                cancel: asyncio.Event | None = None) -> FrameResult:
    """One JPEG at `t_ms` (real file time), `height` high (default `still_height`), never scaled up."""
    return await _still(ctx, await _plan(ctx, item_id), t_ms, height, accurate, cancel)


def strip_times(f: MediaFacts, center_ms: int, span_ms: int, count: int) -> list[int]:
    """The `count` timestamps of a preview strip, evenly spaced over `span_ms` around `center_ms`, in time order.

    The window slides rather than shrinks when it would pass either end of the file.
    """
    if count < 1:
        raise ValueError("count must be at least 1")
    last = _clamp(f, f.duration_ms)
    if count == 1:
        return [_clamp(f, center_ms)]
    span = min(span_ms, last)
    start = min(max(0, center_ms - span // 2), last - span)
    return [round(start + i * span / (count - 1)) for i in range(count)]


async def strip(ctx: MediaContext, item_id: int, center_ms: int, *, span_ms: int = 20000, count: int = 9,
                height: int = 180, cancel: asyncio.Event | None = None) -> list[FrameResult]:
    """`count` keyframe previews evenly spaced over `span_ms` around a moment, in time order.

    The window slides rather than shrinks when it would pass either end of the file.
    """
    plan = await _plan(ctx, item_id)
    times = strip_times(plan.facts, center_ms, span_ms, count)
    async with asyncio.TaskGroup() as group:       # one failure or cancellation stops the rest
        tasks = [group.create_task(_still(ctx, plan, t, height, False, cancel)) for t in times]
    return [task.result() for task in tasks]


async def step(ctx: MediaContext, item_id: int, t_ms: int, frames: int) -> int:
    """The timestamp `frames` frames from `t_ms` (negative goes back), landing on a frame boundary.

    The result is rounded down to the millisecond: an accurate seek keeps the first frame at or after the
    requested time, so rounding up could skip the frame that was asked for.
    """
    f = await probe.facts(ctx, item_id)
    index = round(t_ms * f.fps / 1000) + frames
    return _clamp(f, int(index * 1000 / f.fps))
