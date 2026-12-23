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

from plexiac.media import admission, caption, chains, frames, knobs, probe
from plexiac.media.cache import Pins
from plexiac.media.caption import compose_still
from plexiac.media.context import MediaContext
from plexiac.media.runner import FFmpegError
from plexiac.models import CaptionBox, CaptionStyle, MediaFacts

MAX_ATTEMPTS = 3
MIN_WIDTH = 96
MIN_FPS = 8
MIN_CLIP_MS = 100
HEADROOM = 0.92                        # the rate cap aims a little under the budget
PLACEBO_TIMEOUT_FACTOR = 3
INPUT_MARGIN_MS = 500                  # slack on the input bound; the output side and the palette's trim are exact
GIF_COLORS = (256, 128)                # first attempt, then the last attempt
AUDIO_KBPS = 128                       # one stereo AAC track at 48 kHz
AUDIO_RATE = 48_000
AUDIO_SHARE = 0.35                     # at most this share of a size preset's rate goes to the sound (small clips)
MIN_AUDIO_KBPS = 32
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


def _frames(dur_ms: int, shape: Shape) -> str:
    """The exact length of the output: whole frames at its rate. A time limit (`-t`) is not exact, because the first
    frame of the fps filter lands on a grid point that depends on where the seek ended (FFmpeg 7.1 gives one frame
    less for a start between two frames)."""
    return str(max(1, round(dur_ms * shape.fps / 1000)))


def _graph(f: MediaFacts, shape: Shape, *, crop: str | None, tonemap: str, dv5_placebo: bool,
           caption_input: int | None, no_tonemap: bool = False, start_at: str | None = None) -> str:
    """Filters from input 0 to the label `[o]`: shared chain, frame rate, exact size, then the caption overlay."""
    vf = chains.video_filters(f, height=shape.height, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo,
                             no_tonemap=no_tonemap, start_at=start_at)
    graph = f"[0:v:0]{vf},fps={shape.fps},scale={shape.width}:{shape.height}:flags=lanczos,setsar=1"
    if caption_input is None:
        return graph + "[o]"
    return graph + f"[v];[v][{caption_input}:v]overlay=format=auto[o]"


def _inputs(f: MediaFacts, start_ms: int, dur_ms: int, threads: int, extra: list[str], *,
            hybrid: bool = True, device: list[str] | None = None,
            keyframe_s: float | None = None) -> tuple[list[str], list[str]]:
    """(arguments up to the last input, output-side seek arguments) so a hybrid seek's second `-ss` follows every input.

    The input carries `-t` (the decoder run-in, the clip and `INPUT_MARGIN_MS`), so no pass can read more than half
    a second past the requested range whatever filter follows. It is a safety bound, not the exact one: the margin
    leaves the fps filter the frames its last output frames repeat. The exact length is the output `-frames:v`, and
    for the palette a `trim` in the graph. The run-in is the part the output-side `-ss` discards.

    A transport stream is the exception to the output side: `chains.seek_args` keeps its clock and the graph trims.
    Its run-in is what lies between the seek and the start.
    """
    if chains.indexless(f):
        before, after = chains.seek_args(f, start_ms, keyframe_s=keyframe_s)
        lead = start_ms + round(((f.start_s or 0) - f.origin_s) * 1000) - chains.input_seek_ms(f, keyframe_s)
        run_in_ms = max(0, lead)
    else:
        before, after = chains.seek_args(f, start_ms) if hybrid else (["-ss", _secs(max(0, start_ms))], [])
        run_in_ms = int(float(after[1]) * 1000) if after else 0
    return [*before, "-t", _secs(run_in_ms + dur_ms + INPUT_MARGIN_MS), *chains.input_threads(threads), *(device or []),
            "-i", f.path, *extra], after


def _caption_input(caption_png: str | None) -> list[str]:
    return [*chains.input_threads(1), "-i", caption_png] if caption_png else []   # one picture gains nothing from threads


def _sound_args(dur_ms: int, shape: Shape, audio_kbps: int, sound: bool, run_in: str | None,
                start_at: str | None = None) -> list[str]:
    """`-an`, or the first audio stream as one stereo AAC track (optional map: a silent source gives a silent clip).

    The audio rides the picture's seeks: the input `-ss` and, for the hybrid shape, the output-side `-ss` (FFmpeg
    applies it to every output stream, after the filters, so the filter sees timestamps still offset by `run_in`).
    `atrim` keeps exactly the picture's length (whole frames at the output rate) from there, so the input's
    half-second margin never leaks into the audio. A source whose audio starts late keeps its own offset.
    A transport stream has no output-side `-ss`: `start_at` is where the picture starts on the file's clock."""
    if not sound:
        return ["-an"]
    start = float(run_in) if run_in else 0.0
    length = int(_frames(dur_ms, shape)) / shape.fps
    trim = f"atrim=start={start:.3f}:duration={length:.6f}"
    if start_at is not None:
        trim = f"atrim=start={start_at}:duration={length:.6f},asetpts=PTS-{start_at}/TB"
    return ["-map", "0:a:0?", "-af", f"aresample={AUDIO_RATE},{trim}",
            "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ac", "2", "-ar", str(AUDIO_RATE)]


def mp4_cmd(f: MediaFacts, start_ms: int, dur_ms: int, out: str, *, shape: Shape, crop: str | None,
            tonemap: str = "hable", threads: int = 4, dv5_placebo: bool = False, caption_png: str | None = None,
            maxrate_kbps: int | None = None, no_tonemap: bool = False, sound: bool = False,
            audio_kbps: int = AUDIO_KBPS,
            keyframe_s: float | None = None) -> list[str]:
    head, after = _inputs(f, start_ms, dur_ms, threads, _caption_input(caption_png),
                         device=chains.device_args(f, dv5_placebo=dv5_placebo, no_tonemap=no_tonemap), keyframe_s=keyframe_s)
    graph = _graph(f, shape, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo,
                   caption_input=1 if caption_png else None, no_tonemap=no_tonemap,
                   start_at=chains.picture_time(f, start_ms))
    cmd = [*head, *after, "-filter_complex", graph, "-map", "[o]", *_sound_args(dur_ms, shape, audio_kbps, sound, after[1] if after else None,
                                                        chains.picture_time(f, start_ms)),
           "-sn", "-dn", "-frames:v", _frames(dur_ms, shape),
           "-c:v", "libx264", "-preset", "medium", "-crf", "23"]
    if maxrate_kbps:
        cmd += ["-maxrate", f"{maxrate_kbps}k", "-bufsize", f"{2 * maxrate_kbps}k"]
    return [*cmd, "-pix_fmt", "yuv420p", "-movflags", "+faststart", *chains.output_threads(threads), "-y", out]


def webp_cmd(f: MediaFacts, start_ms: int, dur_ms: int, out: str, *, shape: Shape, crop: str | None,
             tonemap: str = "hable", threads: int = 4, dv5_placebo: bool = False,
             caption_png: str | None = None, no_tonemap: bool = False,
            keyframe_s: float | None = None) -> list[str]:
    head, after = _inputs(f, start_ms, dur_ms, threads, _caption_input(caption_png),
                         device=chains.device_args(f, dv5_placebo=dv5_placebo, no_tonemap=no_tonemap), keyframe_s=keyframe_s)
    graph = _graph(f, shape, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo,
                   caption_input=1 if caption_png else None, no_tonemap=no_tonemap,
                   start_at=chains.picture_time(f, start_ms))
    return [*head, *after, "-filter_complex", graph, "-map", "[o]", "-an", "-sn", "-dn",
           "-frames:v", _frames(dur_ms, shape),
            "-c:v", "libwebp_anim", "-lossless", "0", "-quality", "60", "-loop", "0", *chains.output_threads(threads), "-y", out]


def gif_palette_cmd(f: MediaFacts, start_ms: int, dur_ms: int, out_png: str, *, shape: Shape, crop: str | None,
                    tonemap: str = "hable", threads: int = 4, dv5_placebo: bool = False,
                    caption_png: str | None = None, no_tonemap: bool = False,
            keyframe_s: float | None = None) -> list[str]:
    """Pass 1: one palette image, written to disk.

    Plain input seek, never the hybrid run-in: palettegen emits its single frame at the end of the stream with an
    early timestamp, so an output-side `-ss` would discard it and leave no palette. A few imperfect frames at the
    start do not matter for a palette. A filter that emits only at end of stream never sees an output-side limit, so
    the clip's exact length is a `trim` in the graph, before `palettegen`; the input bound only has its margin.
    """
    head, _ = _inputs(f, start_ms, dur_ms, threads, _caption_input(caption_png), hybrid=False,
                    device=chains.device_args(f, dv5_placebo=dv5_placebo, no_tonemap=no_tonemap), keyframe_s=keyframe_s)
    graph = _graph(f, shape, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo,
                   caption_input=1 if caption_png else None, no_tonemap=no_tonemap,
                   start_at=chains.picture_time(f, start_ms))
    graph += f";[o]trim=duration={_secs(dur_ms)},palettegen=stats_mode=diff:max_colors={shape.colors}[p]"
    return [*head, "-filter_complex", graph, "-map", "[p]", "-an", "-sn", "-dn", "-t", _secs(dur_ms),
            "-frames:v", "1", "-update", "1", *chains.output_threads(threads), "-y", out_png]


def gif_render_cmd(f: MediaFacts, start_ms: int, dur_ms: int, palette: str, out: str, *, shape: Shape,
                   crop: str | None, tonemap: str = "hable", threads: int = 4, dv5_placebo: bool = False,
                   caption_png: str | None = None, no_tonemap: bool = False,
            keyframe_s: float | None = None) -> list[str]:
    """Pass 2: the media and the palette file as two inputs (the caption is a third). Never a `split` graph."""
    head, after = _inputs(f, start_ms, dur_ms, threads, [*chains.input_threads(1), "-i", palette, *_caption_input(caption_png)],
                         device=chains.device_args(f, dv5_placebo=dv5_placebo, no_tonemap=no_tonemap), keyframe_s=keyframe_s)
    graph = _graph(f, shape, crop=crop, tonemap=tonemap, dv5_placebo=dv5_placebo,
                   caption_input=2 if caption_png else None, no_tonemap=no_tonemap,
                   start_at=chains.picture_time(f, start_ms))
    graph += ";[o][1:v]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle[g]"
    return [*head, *after, "-filter_complex", graph, "-map", "[g]", "-an", "-sn", "-dn",
           "-frames:v", _frames(dur_ms, shape),
            "-loop", "0", *chains.output_threads(threads), "-y", out]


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


def _total_kbps(budget: int, dur_ms: int) -> int:
    return int(budget * 8 * HEADROOM / (dur_ms / 1000) / 1000)


def audio_kbps(budget: int | None, dur_ms: int) -> int:
    """The sound's rate: 128k, less on a size preset where it would take over a third of the whole rate."""
    if budget is None:
        return AUDIO_KBPS
    return max(MIN_AUDIO_KBPS, min(AUDIO_KBPS, int(_total_kbps(budget, dur_ms) * AUDIO_SHARE)))


def maxrate_kbps(budget: int | None, dur_ms: int, audio: int = 0) -> int | None:
    """The video's rate cap: the preset's whole rate less the sound's share (`audio` kbit/s, 0 for a silent clip)."""
    if budget is None:
        return None
    return max(50, _total_kbps(budget, dur_ms) - audio)


# --- rendering ------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Plan:
    facts: MediaFacts
    crop: str | None
    tonemap: str
    threads: int
    timeout_s: float
    max_s: float


def _read_plan(ctx: MediaContext, f: MediaFacts, crop: str | None, fmt: str) -> _Plan:
    con = ctx.connect()
    try:
        return _Plan(f, crop, knobs.get(con, "tonemap"), admission.decoder_threads(f, knobs.get(con, "ffmpeg_threads")),
                     knobs.get(con, "clip_timeout_s"), knobs.get(con, "clip_max_s")[fmt])
    finally:
        con.close()


async def _plan(ctx: MediaContext, item_id: int, fmt: str) -> _Plan:
    f = await probe.facts(ctx, item_id)
    crop = await probe.crop(ctx, item_id)
    return await asyncio.to_thread(_read_plan, ctx, f, crop, fmt)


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


async def _encode_pictures(ctx: MediaContext, args: list[str], *, weight_mb: int, timeout_s: float) -> None:
    """Run an encode and refuse one that wrote no picture: FFmpeg exits 0 and leaves a small, valid-looking file, which
    must never reach the cache."""
    out = await ctx.runner.run(["-progress", "pipe:1", "-nostats", *args], weight_mb=weight_mb, timeout_s=timeout_s,
                               capture_stdout=True)
    counts = re.findall(rb"^frame=\s*(\d+)", out or b"", re.MULTILINE)
    if counts and int(counts[-1]) == 0:
        raise FFmpegError(0, "FFmpeg wrote no picture", [])


async def _encode(ctx: MediaContext, plan: _Plan, fmt: str, work: Path, start_ms: int, dur_ms: int, shape: Shape,
                  caption_png: Path | None, mode: str, preset: Preset, sound: bool = False,
                  keyframe_s: float | None = None) -> Path:
    """One encode of `fmt` at `shape`; returns the file inside `work`."""
    f = plan.facts
    common = dict(shape=shape, crop=plan.crop, tonemap=plan.tonemap, threads=plan.threads,
                  dv5_placebo=mode == "placebo", no_tonemap=mode == "none",
                  caption_png=str(caption_png) if caption_png else None, keyframe_s=keyframe_s)
    timeout = plan.timeout_s * (PLACEBO_TIMEOUT_FACTOR if mode == "placebo" else 1)
    out = work / f"clip-{shape.width}x{shape.height}-{shape.fps}-{shape.colors}.{fmt}"
    weight = admission.estimate_mb(f, kind="clip", threads=plan.threads,
                                  placebo=chains.uses_placebo(f, dv5_placebo=mode == "placebo"))
    if fmt == "gif":
        palette = work / f"palette-{shape.width}x{shape.height}-{shape.fps}-{shape.colors}.png"
        await ctx.runner.run(gif_palette_cmd(f, start_ms, dur_ms, str(palette), **common),
                             weight_mb=weight, timeout_s=timeout)
        await _encode_pictures(ctx, gif_render_cmd(f, start_ms, dur_ms, str(palette), str(out), **common),
                               weight_mb=weight, timeout_s=timeout)
    elif fmt == "webp":
        await _encode_pictures(ctx, webp_cmd(f, start_ms, dur_ms, str(out), **common),
                               weight_mb=weight, timeout_s=timeout)
    else:
        audio = audio_kbps(preset.budget_bytes, dur_ms)
        rate = maxrate_kbps(preset.budget_bytes, dur_ms, audio if sound else 0)
        await _encode_pictures(ctx, mp4_cmd(f, start_ms, dur_ms, str(out), maxrate_kbps=rate, sound=sound,
                                            audio_kbps=audio, **common),
                               weight_mb=weight, timeout_s=timeout)
    return out


async def render_clip(ctx: MediaContext, item_id: int, start_ms: int, end_ms: int, *, fmt: Format,
                      preset: str = "universal", boxes: list[CaptionBox] | tuple = (),
                      style: CaptionStyle | None = None, cancel: asyncio.Event | None = None,
                      hold: Pins | None = None, sound: bool = False) -> ClipResult:
    """Cut [start_ms, end_ms] (real file time) into a clip, captioned, within the preset's size budget.

    The whole render (attempts, size loop, cache put, poster) runs once per cache key however many callers ask at
    once. With `hold`, the clip and its poster are pinned (kept from eviction) until the caller releases the holder.
    The probe happens before the key exists (the key includes the file's fingerprint); `probe` shares its own runs.
    """
    if fmt not in ("mp4", "webp", "gif"):
        raise ValueError(f"unsupported clip format: {fmt}")
    if preset not in PRESETS:
        raise ValueError(f"unknown preset: {preset}")
    if sound and fmt != "mp4":
        raise ValueError("sound is only available for mp4 clips")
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
                        [asdict(b) for b in boxes], asdict(style),
                    *(["sound"] if sound else []),      # a silent clip keeps its old key
                    *(["keyframe"] if chains.indexless(f) else []))   # clips cached from the old seek are not reused
    pkey = ctx.cache.key("clip-poster-v1", key)

    async def produce() -> ClipResult:
        hit = await asyncio.to_thread(ctx.cache.get, key)
        if hit is None:
            hit = await _render(ctx, plan, key, fmt, chosen, start, dur_ms, first, boxes, style, placebo, sound)
        result = await asyncio.to_thread(_from_name, hit)
        poster = await _poster_for(ctx, item_id, key, start, dur_ms, result.height, boxes, style)
        return replace(result, poster=poster)

    pins = hold if hold is not None else ctx.cache.holder()   # a clip is always pinned while it renders: the poster's writes must not evict it
    taken = [key, pkey]
    for k in taken:
        pins.reserve(k)                 # every pin is counted before the lookup and the render, never after
    try:
        result = await ctx.flights.run(key, produce, cancel)
        if not await pins.confirm(key):
            raise FFmpegError(0, "the cached clip was removed while pinned", [])
        if result.poster is None:
            pins.undo(pkey)
            taken.remove(pkey)
        elif not await pins.confirm(pkey):
            raise FFmpegError(0, "the cached poster was removed while pinned", [])
        return result
    except BaseException:
        for k in taken:
            pins.undo(k)
        raise
    finally:
        if hold is None:
            pins.release()


async def _poster_for(ctx: MediaContext, item_id: int, key: str, start: int, dur_ms: int, height: int,
                      boxes: list[CaptionBox], style: CaptionStyle) -> Path | None:
    """A captioned JPEG from the middle of the clip, cached beside it. None when the frame cannot be cut."""
    pkey = ctx.cache.key("clip-poster-v1", key)
    hit = await asyncio.to_thread(ctx.cache.get, pkey)
    if hit is not None:
        return hit
    hold = ctx.cache.holder()
    try:
        try:
            frame = await frames.still(ctx, item_id, start + dur_ms // 2, height=height, wait_for_crop=True, hold=hold)
        except FFmpegError:
            return None

        def make() -> Path:
            data = compose_still(frame.path, boxes, style) if boxes else frame.path.read_bytes()
            return ctx.cache.put(pkey, "poster", data, POSTER_SUFFIX)
        return await asyncio.to_thread(make)
    finally:
        hold.release()


def _write_caption(path: Path, size: tuple[int, int], boxes: list[CaptionBox], style: CaptionStyle) -> None:
    caption.caption_layer(size, boxes, style).save(path, "PNG")


async def _render(ctx: MediaContext, plan: _Plan, key: str, fmt: str, preset: Preset, start: int, dur_ms: int,
                  first: Shape, boxes: list[CaptionBox], style: CaptionStyle, placebo: bool, sound: bool = False) -> Path:
    f = plan.facts
    with ctx.scratch() as work:
        shape = first
        modes = chains.render_modes(f.hdr, placebo)
        step = 0
        attempt = 0
        keyframe_s = (await probe.keyframe_before(ctx.runner, f, start, timeout_s=plan.timeout_s)
                      if chains.indexless(f) else None)
        while True:
            attempt += 1
            png = None
            if boxes:
                png = work / f"caption-{shape.width}x{shape.height}.png"
                await asyncio.to_thread(_write_caption, png, (shape.width, shape.height), boxes, style)
            while True:
                try:
                    out = await _encode(ctx, plan, fmt, work, start, dur_ms, shape, png, modes[step], preset, sound,
                                        keyframe_s)
                    break
                except FFmpegError:
                    if step == len(modes) - 1:
                        raise
                    step += 1       # any failure of a special path: redo this attempt with the next, plainer chain
            size = out.stat().st_size
            over = preset.budget_bytes is not None and size > preset.budget_bytes
            if over and attempt < MAX_ATTEMPTS:
                nxt = next_shape(f, plan.crop, preset, shape, attempt + 1, size, preset.budget_bytes)
                if nxt != shape:
                    shape = nxt
                    out.unlink(missing_ok=True)
                    continue
            approximate = f.hdr == "DV5" and modes[step] != "placebo"
            return await asyncio.to_thread(ctx.cache.put, key, "clip", out,
                                           _suffix(shape, attempt, approximate, over, fmt))
