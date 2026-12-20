"""Short clips in MP4, animated WebP or GIF, cut from the original file with size presets and a size loop.

Geometry and colour come from `chains` (the same path as stills); captions are drawn once by Pillow at the output
size and overlaid from a PNG, so user text never enters a filter graph.
"""
from __future__ import annotations

import asyncio
import math
import re
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal

from plexiac import settings
from plexiac.media import caption, chains, frames, probe
from plexiac.media.context import MediaContext
from plexiac.media.runner import FFmpegError
from plexiac.models import CaptionBox, CaptionStyle, MediaFacts

MAX_ATTEMPTS = 3
MIN_WIDTH = 96
MIN_FPS = 8
MIN_CLIP_MS = 100
HEADROOM = 0.92                        # the rate cap aims a little under the budget
PLACEBO_TIMEOUT_FACTOR = 3
GIF_COLORS = (256, 128)                # first attempt, then the last attempt
POSTER_SUFFIX = ".poster.jpg"
Format = Literal["mp4", "webp", "gif"]


@dataclass(frozen=True)
class Preset:
    name: str
    budget_bytes: int | None           # None: no size target
    width: int
    fps: int


PRESETS: dict[str, Preset] = {
    "discord": Preset("discord", 18_000_000, 640, 20),
    "universal": Preset("universal", 8_000_000, 480, 15),
    "small": Preset("small", 2_000_000, 360, 12),
    "full": Preset("full", None, 720, 24),
}


@dataclass(frozen=True)
class Shape:
    """What one attempt produces."""
    width: int
    height: int
    fps: int
    colors: int = 256                  # GIF only


@dataclass(frozen=True)
class ClipResult:
    path: Path
    bytes: int
    width: int
    height: int
    fps: int
    attempts: int
    approximate_colour: bool
    over_budget: bool
    poster: Path | None                # a JPEG frame for the saved-gallery thumbnail (Pillow cannot read an MP4)


# --- pure command builders ------------------------------------------------------------------------------------

def _secs(ms: int) -> str:
    return f"{ms / 1000:.3f}"


def _graph(f: MediaFacts, shape: Shape, *, crop: str | None, tonemap: str, dv5_placebo: bool,
           caption_input: int | None) -> str:
    """Filters from input 0 to the label `[o]`: shared chain, frame rate, exact size, then the caption overlay."""
    vf = chains.video_filters(f, height=shape.height, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo)
    graph = f"[0:v:0]{vf},fps={shape.fps},scale={shape.width}:{shape.height}:flags=lanczos,setsar=1"
    if caption_input is None:
        return graph + "[o]"
    return graph + f"[v];[v][{caption_input}:v]overlay=format=auto[o]"


def _inputs(f: MediaFacts, start_ms: int, threads: int, extra: list[str]) -> tuple[list[str], list[str]]:
    """(arguments up to the last input, output-side seek arguments) so a hybrid seek's second `-ss` follows every input."""
    before, after = chains.seek_args(f, start_ms)
    return [*before, "-threads", str(threads), "-i", f.path, *extra], after


def _caption_input(caption_png: str | None) -> list[str]:
    return ["-i", caption_png] if caption_png else []


def mp4_cmd(f: MediaFacts, start_ms: int, dur_ms: int, out: str, *, shape: Shape, crop: str | None,
            tonemap: str = "hable", threads: int = 4, dv5_placebo: bool = False, caption_png: str | None = None,
            maxrate_kbps: int | None = None) -> list[str]:
    head, after = _inputs(f, start_ms, threads, _caption_input(caption_png))
    graph = _graph(f, shape, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo,
                   caption_input=1 if caption_png else None)
    cmd = [*head, *after, "-filter_complex", graph, "-map", "[o]", "-an", "-sn", "-dn", "-t", _secs(dur_ms),
           "-c:v", "libx264", "-preset", "medium", "-crf", "23"]
    if maxrate_kbps:
        cmd += ["-maxrate", f"{maxrate_kbps}k", "-bufsize", f"{2 * maxrate_kbps}k"]
    return [*cmd, "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-y", out]


def webp_cmd(f: MediaFacts, start_ms: int, dur_ms: int, out: str, *, shape: Shape, crop: str | None,
             tonemap: str = "hable", threads: int = 4, dv5_placebo: bool = False,
             caption_png: str | None = None) -> list[str]:
    head, after = _inputs(f, start_ms, threads, _caption_input(caption_png))
    graph = _graph(f, shape, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo,
                   caption_input=1 if caption_png else None)
    return [*head, *after, "-filter_complex", graph, "-map", "[o]", "-an", "-sn", "-dn", "-t", _secs(dur_ms),
            "-c:v", "libwebp_anim", "-lossless", "0", "-quality", "60", "-loop", "0", "-y", out]


def gif_palette_cmd(f: MediaFacts, start_ms: int, dur_ms: int, out_png: str, *, shape: Shape, crop: str | None,
                    tonemap: str = "hable", threads: int = 4, dv5_placebo: bool = False,
                    caption_png: str | None = None) -> list[str]:
    """Pass 1: one palette image, written to disk.

    Plain input seek, never the hybrid run-in: palettegen emits its single frame at the end of the stream with an
    early timestamp, so an output-side `-ss` would discard it and leave no palette. A few imperfect frames at the
    start do not matter for a palette.
    """
    head = ["-ss", _secs(start_ms), "-threads", str(threads), "-i", f.path, *_caption_input(caption_png)]
    graph = _graph(f, shape, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo,
                   caption_input=1 if caption_png else None)
    graph += f";[o]palettegen=stats_mode=diff:max_colors={shape.colors}[p]"
    return [*head, "-filter_complex", graph, "-map", "[p]", "-an", "-sn", "-dn", "-t", _secs(dur_ms),
            "-frames:v", "1", "-update", "1", "-y", out_png]


def gif_render_cmd(f: MediaFacts, start_ms: int, dur_ms: int, palette: str, out: str, *, shape: Shape,
                   crop: str | None, tonemap: str = "hable", threads: int = 4, dv5_placebo: bool = False,
                   caption_png: str | None = None) -> list[str]:
    """Pass 2: the media and the palette file as two inputs (the caption is a third). Never a `split` graph."""
    head, after = _inputs(f, start_ms, threads, ["-i", palette, *_caption_input(caption_png)])
    graph = _graph(f, shape, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo,
                   caption_input=2 if caption_png else None)
    graph += ";[o][1:v]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle[g]"
    return [*head, *after, "-filter_complex", graph, "-map", "[g]", "-an", "-sn", "-dn", "-t", _secs(dur_ms),
            "-loop", "0", "-y", out]


# --- geometry and the size ladder -----------------------------------------------------------------------------

def _even(value: float) -> int:
    return max(2, math.floor(value / 2 + 0.5) * 2)


def display_size(f: MediaFacts, crop: str | None) -> tuple[float, float]:
    """Width and height of the picture as a viewer sees it: after the crop, with square pixels."""
    if crop:
        w, h = (int(x) for x in crop.split(":")[:2])
    else:
        w, h = f.width, f.height
    return w * f.sar, float(h)


def shape_for(f: MediaFacts, crop: str | None, preset: Preset, *, width: int | None = None, fps: int | None = None,
              colors: int = 256) -> Shape:
    """Output size: at most the preset width (never scaled up), both sides even, aspect ratio kept."""
    dw, dh = display_size(f, crop)
    out_w = _even(min(width or preset.width, dw))
    return Shape(out_w, _even(dh * out_w / dw), fps or min(preset.fps, max(1, round(f.fps))), colors)


def next_shape(f: MediaFacts, crop: str | None, preset: Preset, current: Shape, attempt: int, size: int,
               budget: int) -> Shape:
    """The shape for attempt `attempt` (2 or 3): smaller width first, then frame rate and, for GIF, colours."""
    factor = min(0.85, max(0.5, math.sqrt(budget / size) * 0.95))
    width = max(MIN_WIDTH, _even(current.width * factor))
    fps = current.fps
    colors = current.colors
    if attempt >= 3:
        fps = max(MIN_FPS, round(current.fps * 0.8))
        colors = GIF_COLORS[1]
    return shape_for(f, crop, preset, width=width, fps=min(fps, current.fps), colors=colors)


def maxrate_kbps(budget: int | None, dur_ms: int) -> int | None:
    if budget is None:
        return None
    return max(50, int(budget * 8 * HEADROOM / (dur_ms / 1000) / 1000))


# --- rendering ------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Plan:
    facts: MediaFacts
    crop: str | None
    tonemap: str
    threads: int
    timeout_s: float
    max_s: float


async def _plan(ctx: MediaContext, item_id: int, fmt: str) -> _Plan:
    f = await probe.facts(ctx, item_id)
    crop = await probe.crop(ctx, item_id)
    con = ctx.connect()
    try:
        return _Plan(f, crop, settings.get(con, "tonemap"), settings.get(con, "ffmpeg_threads"),
                     settings.get(con, "clip_timeout_s"), settings.get(con, "clip_max_s")[fmt])
    finally:
        con.close()


def _suffix(shape: Shape, attempts: int, approximate: bool, over: bool, fmt: str) -> str:
    """The file name records everything a cache hit must report; see `_from_name`."""
    return (f".{shape.width}x{shape.height}.{shape.fps}fps.a{attempts}" + (".approx" if approximate else "")
            + (".over" if over else "") + f".{fmt}")


_NAME = re.compile(r"\.(\d+)x(\d+)\.(\d+)fps\.a(\d+)(\.approx)?(\.over)?\.(?:mp4|webp|gif)$")


def _from_name(path: Path) -> ClipResult:
    m = _NAME.search(path.name)
    if m is None:
        raise ValueError(f"not a cached clip name: {path.name}")
    return ClipResult(path, path.stat().st_size, int(m[1]), int(m[2]), int(m[3]), int(m[4]), bool(m[5]), bool(m[6]),
                      None)


async def _encode(ctx: MediaContext, plan: _Plan, fmt: str, work: Path, start_ms: int, dur_ms: int, shape: Shape,
                  caption_png: Path | None, placebo: bool, preset: Preset, key: str,
                  cancel: asyncio.Event | None) -> Path:
    """One encode of `fmt` at `shape`; returns the file inside `work`."""
    f = plan.facts
    common = dict(shape=shape, crop=plan.crop, tonemap=plan.tonemap, threads=plan.threads, dv5_placebo=placebo,
                  caption_png=str(caption_png) if caption_png else None)
    timeout = plan.timeout_s * (PLACEBO_TIMEOUT_FACTOR if placebo else 1)
    tag = f"{key}:{shape}:{placebo}"
    out = work / f"clip-{shape.width}x{shape.height}-{shape.fps}-{shape.colors}.{fmt}"
    if fmt == "gif":
        palette = work / f"palette-{shape.width}x{shape.height}-{shape.fps}-{shape.colors}.png"
        await ctx.runner.run(gif_palette_cmd(f, start_ms, dur_ms, str(palette), **common),
                             timeout_s=timeout, cancel=cancel, key=f"{tag}:palette")
        await ctx.runner.run(gif_render_cmd(f, start_ms, dur_ms, str(palette), str(out), **common),
                             timeout_s=timeout, cancel=cancel, key=f"{tag}:gif")
    elif fmt == "webp":
        await ctx.runner.run(webp_cmd(f, start_ms, dur_ms, str(out), **common),
                             timeout_s=timeout, cancel=cancel, key=f"{tag}:webp")
    else:
        rate = maxrate_kbps(preset.budget_bytes, dur_ms)
        await ctx.runner.run(mp4_cmd(f, start_ms, dur_ms, str(out), maxrate_kbps=rate, **common),
                             timeout_s=timeout, cancel=cancel, key=f"{tag}:mp4")
    return out


async def render_clip(ctx: MediaContext, item_id: int, start_ms: int, end_ms: int, *, fmt: Format,
                      preset: str = "universal", boxes: list[CaptionBox] | tuple = (),
                      style: CaptionStyle | None = None, cancel: asyncio.Event | None = None) -> ClipResult:
    """Cut [start_ms, end_ms] (real file time) into a clip, captioned, within the preset's size budget."""
    if fmt not in ("mp4", "webp", "gif"):
        raise ValueError(f"unsupported clip format: {fmt}")
    if preset not in PRESETS:
        raise ValueError(f"unknown preset: {preset}")
    boxes = list(boxes)
    style = style or CaptionStyle()
    chosen = PRESETS[preset]
    plan = await _plan(ctx, item_id, fmt)
    f = plan.facts
    start = max(0, min(start_ms, f.duration_ms))
    end = min(max(end_ms, start), f.duration_ms, start + int(plan.max_s * 1000))
    dur_ms = end - start
    if dur_ms < MIN_CLIP_MS:
        raise ValueError("the clip is empty after clamping to the file")
    placebo = f.hdr == "DV5" and ctx.dv5_placebo
    first = shape_for(f, plan.crop, chosen)
    key = ctx.cache.key("clip-v1", f.fingerprint, start, end, fmt, asdict(chosen), plan.crop, plan.tonemap, placebo,
                        [asdict(b) for b in boxes], asdict(style))

    hit = ctx.cache.get(key)
    if hit is None:
        hit = await _render(ctx, plan, key, fmt, chosen, start, dur_ms, first, boxes, style, placebo, cancel)
    result = _from_name(hit)
    poster = await _poster_for(ctx, item_id, key, start, dur_ms, result.height, boxes, style, cancel)
    return replace(result, poster=poster)


async def _poster_for(ctx: MediaContext, item_id: int, key: str, start: int, dur_ms: int, height: int,
                      boxes: list[CaptionBox], style: CaptionStyle, cancel: asyncio.Event | None) -> Path | None:
    """A captioned JPEG from the middle of the clip, cached beside it. None when the frame cannot be cut."""
    pkey = ctx.cache.key("clip-poster-v1", key)
    hit = ctx.cache.get(pkey)
    if hit is not None:
        return hit
    try:
        frame = await frames.still(ctx, item_id, start + dur_ms // 2, height=height, cancel=cancel)
    except FFmpegError:
        return None
    data = caption.compose_still(frame.path, boxes, style) if boxes else frame.path.read_bytes()
    return ctx.cache.put(pkey, "poster", data, POSTER_SUFFIX)


async def _render(ctx: MediaContext, plan: _Plan, key: str, fmt: str, preset: Preset, start: int, dur_ms: int,
                  first: Shape, boxes: list[CaptionBox], style: CaptionStyle, placebo: bool,
                  cancel: asyncio.Event | None) -> Path:
    f = plan.facts
    with frames._workdir(ctx.tmp_dir, "clip-" + key[:24]) as work:
        shape = first
        use_placebo = placebo
        attempt = 0
        while True:
            attempt += 1
            png = None
            if boxes:
                png = work / f"caption-{shape.width}x{shape.height}.png"
                caption.caption_layer((shape.width, shape.height), boxes, style).save(png, "PNG")
            while True:
                try:
                    out = await _encode(ctx, plan, fmt, work, start, dur_ms, shape, png, use_placebo, preset, key,
                                        cancel)
                    break
                except FFmpegError:
                    if not use_placebo:
                        raise
                    use_placebo = False     # any failure of the special path: redo this attempt with the plain chain
            done = ctx.cache.get(key)       # an identical request that shared the runs may have stored it already
            if done is not None:
                return done
            size = out.stat().st_size
            over = preset.budget_bytes is not None and size > preset.budget_bytes
            if over and attempt < MAX_ATTEMPTS:
                nxt = next_shape(f, plan.crop, preset, shape, attempt + 1, size, preset.budget_bytes)
                if nxt != shape:
                    shape = nxt
                    out.unlink(missing_ok=True)
                    continue
            approximate = f.hdr == "DV5" and not use_placebo
            return ctx.cache.put(key, "clip", out, _suffix(shape, attempt, approximate, over, fmt))

