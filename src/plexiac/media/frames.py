"""Stills and preview strips cut on demand from the original file, cached on disk."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from plexiac.media import admission, chains, knobs, probe
from plexiac.media.cache import Pins
from plexiac.media.context import MediaContext
from plexiac.media.flight import together
from plexiac.media.runner import FFmpegError, _redact
from plexiac.models import MediaFacts

log = logging.getLogger("plexiac.frames")
APPROX_SUFFIX = ".approx.jpg"       # the cached file's name records that the colours are approximate
THUMBNAIL_MAX_HEIGHT = 240          # a still this small or smaller never waits for black-bar detection (search page 180,
                                    # strip builder list 240); it keeps its exact frame
PLACEBO_TIMEOUT_FACTOR = 3          # the software Vulkan path is slow; give it longer before falling back

NO_FRAME = "received no packets"     # FFmpeg 7: the encoder was given no frame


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


def _read_plan(ctx: MediaContext, f: MediaFacts, crop: str | None) -> _Plan:
    con = ctx.connect()
    try:
        return _Plan(f, crop, knobs.get(con, "still_height"), knobs.get(con, "tonemap"),
                     admission.decoder_threads(f, knobs.get(con, "ffmpeg_threads")), knobs.get(con, "still_timeout_s"))
    finally:
        con.close()


async def _plan(ctx: MediaContext, item_id: int, wait_for_crop: bool = True) -> _Plan:
    """Full-size output waits for black-bar detection. A small picture or a preview never does: it uses the stored
    answer, or no crop and starts detection in the background, so a first thumbnail is not held up for seconds
    (detection is eight decodes per item; a page of cold thumbnails would fill the whole queue with them)."""
    f = await probe.facts(ctx, item_id)
    crop = await (probe.crop if wait_for_crop else probe.stored_crop)(ctx, item_id)
    return await asyncio.to_thread(_read_plan, ctx, f, crop)


def _clamp(f: MediaFacts, t_ms: int) -> int:
    """Keep `t_ms` inside the file, two frames short of the end so a frame exists there."""
    return max(0, min(t_ms, f.duration_ms - int(2000 / f.fps) - 1))


def _result(path: Path) -> FrameResult:
    with Image.open(path) as image:
        width, height = image.size
    return FrameResult(path, width, height, path.name.endswith(APPROX_SUFFIX))


async def _produce(ctx: MediaContext, plan: _Plan, key: str, t_ms: int, height: int, accurate: bool,
                   placebo: bool) -> Path:
    """The whole render for one cache key: runs once however many callers wait for it. Returns the cached file."""
    hit = await asyncio.to_thread(ctx.cache.get, key)
    if hit is not None:
        return hit
    f = plan.facts
    with ctx.scratch() as work:
        out = work / "frame.jpg"
        modes = chains.render_modes(f.hdr, placebo)
        # A transport stream is sought by its keyframes. A preview takes the quick seek first and pays for the lookup
        # only when that gave no picture.
        passes = [False, True] if chains.indexless(f) and not accurate else [accurate]
        seek: chains.TsSeek | None = None
        args: list[str] = []
        for i, mode in enumerate(modes):
            out.unlink(missing_ok=True)
            timeout = plan.timeout_s * (PLACEBO_TIMEOUT_FACTOR if mode == "placebo" else 1)
            try:
                tails: list[str] = []
                for exact in passes:
                    if exact and chains.indexless(f) and seek is None:
                        seek = await probe.keyframe_before(ctx.runner, f, t_ms, timeout_s=plan.timeout_s)

                    async def decode(hw: str | None, *, mode: str = mode, exact: bool = exact,
                                     seek: chains.TsSeek | None = seek, limit_s: float = timeout,
                                     tails: list[str] = tails) -> None:
                        nonlocal args
                        out.unlink(missing_ok=True)
                        args = chains.still_cmd(f, t_ms, str(out), height=height, crop=plan.crop, accurate=exact,
                                                tonemap=plan.tonemap, threads=plan.threads,
                                                dv5_placebo=mode == "placebo", no_tonemap=mode == "none", seek=seek,
                                                hw=hw)
                        weight = admission.estimate_mb(f, kind="still", threads=plan.threads,
                                                       placebo=chains.uses_placebo(f, dv5_placebo=mode == "placebo"),
                                                       hw=bool(chains.hw_input_args(f, hw)))
                        await ctx.runner.run(args, weight_mb=weight, timeout_s=limit_s, on_stderr=tails.append)
                        if not out.is_file():       # exit 0 and no picture is a failed decode too: `HwDecode` retries it
                            raise FFmpegError(0, "FFmpeg wrote no picture", _redact(args))

                    try:
                        await ctx.hw.run(f, decode)
                    except FFmpegError as e:
                        # A seek that decodes nothing: newer FFmpeg fails here, older exits 0 with no file (code 0,
                        # raised above; the next pass or the check below handles it).
                        if e.returncode and not (chains.indexless(f) and NO_FRAME in e.stderr_tail):
                            raise
                        if e.returncode:
                            tails.append(e.stderr_tail)
                    if out.is_file():
                        break
                if not out.is_file():
                    log.warning("FFmpeg wrote no picture: %s ... %s",
                                " ".join(_redact(args)), (tails[-1] if tails else "").strip()[-300:])
            except FFmpegError:
                if i < len(modes) - 1:
                    continue            # any failure of a special path: retry with the next, plainer chain
                raise
            break
        if not out.is_file():
            raise FFmpegError(0, "FFmpeg wrote no picture", _redact(args))
        approximate = f.hdr == "DV5" and mode != "placebo"
        return await asyncio.to_thread(ctx.cache.put, key, "still" if accurate else "preview", out,
                                       APPROX_SUFFIX if approximate else ".jpg")


async def _still(ctx: MediaContext, plan: _Plan, t_ms: int, height: int | None, accurate: bool,
                 cancel: asyncio.Event | None, hold: Pins | None = None) -> FrameResult:
    f = plan.facts
    t_ms = _clamp(f, t_ms)
    height = height or plan.still_height
    placebo = f.hdr == "DV5" and ctx.dv5_placebo
    key = ctx.cache.key("frame-v1", f.fingerprint, t_ms, height, plan.crop, accurate, plan.tonemap, placebo,
                        *(["keyframe"] if chains.indexless(f) else []))   # pictures cached from the old seek are not reused
    if hold is not None:
        hold.reserve(key)               # before the lookup and the render: the entry is never unpinned and evictable
    try:
        done = await ctx.flights.run(key, lambda: _produce(ctx, plan, key, t_ms, height, accurate, placebo), cancel)
        if hold is not None and not await hold.confirm(key):
            raise FFmpegError(0, "the cached frame was removed while pinned", [])
        return await asyncio.to_thread(_result, done)
    except BaseException:
        if hold is not None:
            hold.undo(key)
        raise


async def still(ctx: MediaContext, item_id: int, t_ms: int, *, height: int | None = None, accurate: bool = True,
                wait_for_crop: bool | None = None, cancel: asyncio.Event | None = None, hold: Pins | None = None) -> FrameResult:
    """One JPEG at `t_ms` (real file time), `height` high (default `still_height`), never scaled up.

    Exact seeking (`accurate`) and waiting for black-bar detection are separate: an accurate still of
    `THUMBNAIL_MAX_HEIGHT` or less keeps its exact frame but uses the stored crop (or none) and asks for detection in
    the background. The crop is part of the cache key, so once it is known the next request renders and is served
    a new file with a new ETag; a browser keeps the earlier uncropped thumbnail up to the 24 h `max-age`, which is
    acceptable for a list picture. Pass `wait_for_crop` to override (memes and clips never pass a small height).

    With `hold`, the cached file is pinned (kept from eviction) until the caller releases the holder.
    """
    if wait_for_crop is None:
        wait_for_crop = accurate and (height is None or height > THUMBNAIL_MAX_HEIGHT)
    return await _still(ctx, await _plan(ctx, item_id, wait_for_crop), t_ms, height, accurate, cancel, hold)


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
                height: int = 180, cancel: asyncio.Event | None = None,
                hold: Pins | None = None) -> list[FrameResult]:
    """`count` keyframe previews evenly spaced over `span_ms` around a moment, in time order.

    The window slides rather than shrinks when it would pass either end of the file.
    """
    plan = await _plan(ctx, item_id, wait_for_crop=False)
    times = strip_times(plan.facts, center_ms, span_ms, count)
    return await together(_still(ctx, plan, t, height, False, cancel, hold) for t in times)


async def step(ctx: MediaContext, item_id: int, t_ms: int, frames: int) -> int:
    """The timestamp `frames` frames from `t_ms` (negative goes back), landing on a frame boundary.

    The result is rounded down to the millisecond: an accurate seek keeps the first frame at or after the
    requested time, so rounding up could skip the frame that was asked for.
    """
    f = await probe.facts(ctx, item_id)
    index = round(t_ms * f.fps / 1000) + frames
    return _clamp(f, int(index * 1000 / f.fps))
