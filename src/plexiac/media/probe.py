"""Facts about a media file (ffprobe) and black-bar detection, both cached in the `probe` table."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import asdict
from pathlib import Path

from plexiac.media import admission, chains, knobs
from plexiac.media.context import MediaContext
from plexiac.media.flight import together
from plexiac.media.runner import FFmpegError, Runner
from plexiac.models import MediaFacts

INTERLACED_ORDERS = frozenset({"tt", "bb", "tb", "bt"})
DV_BY_COMPATIBILITY = {1: "DV-HDR10", 4: "DV-HLG", 6: "DV-HDR10", 2: "DV-SDR"}   # bl_signal_compatibility_id

CROP_SAMPLES = 8                 # single keyframes, spread through the file
CROP_PARALLEL = 3                # samples of one detection in the FFmpeg line together (the default worker count)
CROP_THREADS = 2                 # decoder threads for one keyframe: more only multiplies frame buffers
CROP_BOUND_S = 12                # input bound of one sample: about one keyframe interval, never the rest of the file
CROP_MIN_AGREE = 3               # distinct frames whose rectangle matches the answer
CROP_SAME_FRAME_S = 0.02         # samples whose frames are this close in file time decoded one and the same frame
CROP_TOLERANCE = 4               # pixels an edge may differ from the answer and still count as agreeing
CROP_MIN_REMOVED = 0.04          # of the height or of the width
CROP_MIN_SIDE = 0.25             # a rectangle thinner than this fraction of the frame is a dark frame, not a picture
CROP_BLACK = f"{24 / 255:.7f}"   # black threshold as a fraction of full range, so it is the same 24/255 at 8, 10 and 12 bits
KEYFRAME_WINDOWS_S = (4, 20, 80)   # how far back a transport stream is searched for a keyframe
CLOCK_BACK_S, CLOCK_LEAP_S = 1, 10  # decode timestamps further out of step than this are another clock (FFmpeg: 10)
log = logging.getLogger("plexiac.probe")
CROP_FILTER = f"cropdetect=limit={CROP_BLACK}:round=2:skip=0:reset=0,metadata=mode=print:file=-"
NO_CROP = ""                     # stored in probe.crop once detection ran and found nothing; NULL means not run yet


def classify_hdr(transfer: str | None, dv: dict | None) -> str:
    """HDR kind from the signalled transfer and the Dolby Vision record, never from the file name."""
    if dv:
        if dv.get("dv_profile") == 5:
            return "DV5"
        if transfer == "smpte2084":
            return "DV-HDR10"
        if transfer == "arib-std-b67":
            return "DV-HLG"
        return DV_BY_COMPATIBILITY.get(dv.get("dv_bl_signal_compatibility_id"), "DV-SDR")  # pyright: ignore[reportCallIssue, reportArgumentType] - a missing id takes the default
    if transfer == "smpte2084":
        return "HDR10"
    if transfer == "arib-std-b67":
        return "HLG"
    return "SDR"


def _ratio(text: str | None, default: float) -> float:
    """Parse "n/d" or "n:d"; ffprobe says "N/A" or "0:1" when it does not know."""
    try:
        num, den = (float(x) for x in re.split(r"[/:]", text or ""))
    except ValueError:
        return default
    return num / den if num > 0 and den > 0 else default


class NoVideo(ValueError):
    """The file has no video stream (audio only, or a cover picture alone)."""


def facts_from_ffprobe(data: dict, *, path: str, fingerprint: str, fallback_duration_ms: int = 0) -> MediaFacts:
    """Turn ffprobe's JSON (`-show_streams -show_format`) into MediaFacts."""
    video = next((s for s in data.get("streams", [])
                  if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise NoVideo("the file has no video stream")
    dv = next((d for d in video.get("side_data_list", []) if "dv_profile" in d), None)
    seconds = data.get("format", {}).get("duration") or video.get("duration")
    fps = _ratio(video.get("avg_frame_rate"), 0.0) or _ratio(video.get("r_frame_rate"), 0.0)
    return MediaFacts(
        path=path,
        duration_ms=round(float(seconds) * 1000) if seconds else fallback_duration_ms,
        width=int(video["width"]),
        height=int(video["height"]),
        fps=fps or 25.0,        # shortcut: a stream with no rate at all is rare; 25 keeps step() usable
        codec=video.get("codec_name", ""),
        interlaced=video.get("field_order") in INTERLACED_ORDERS,
        sar=_ratio(video.get("sample_aspect_ratio"), 1.0),
        hdr=classify_hdr(video.get("color_transfer"), dv),  # pyright: ignore[reportArgumentType] - classify_hdr returns only these words
        fingerprint=fingerprint,
        container=data.get("format", {}).get("format_name", ""),
        origin_s=_seconds(data.get("format", {}).get("start_time")) or 0.0,
        video_start_s=_seconds(video.get("start_time")),
    )


def _seconds(value: object) -> float | None:
    """A timestamp from ffprobe, None when it has none ("N/A" or absent)."""
    try:
        return float(value)         # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


async def keyframe_before(runner: Runner, f: MediaFacts, t_ms: int, *, timeout_s: float) -> chains.TsSeek:
    """Where an exact render of a transport stream, which has no index to ask, may start decoding for the moment
    `t_ms`. Only packet headers are read, at most a counted number of them, in a window before the moment that widens
    until it holds the keyframes needed (`chains.keyframes_back`); none even in the widest means reading from the start
    of the file. The answer says `jumps` when the packets do not lead up to the moment on one clock (a reset, a leap,
    two recordings joined): a time cannot be addressed on that clock."""
    at = f.origin_s + max(0, t_ms) / 1000
    back = chains.keyframes_back(f)
    for window in KEYFRAME_WINDOWS_S:
        low = at - window
        # a window that reaches the start is read from the start: a seek to the first timestamp can land just after it
        from_start = low <= f.origin_s
        span = (at - f.origin_s if from_start else window) + 1.5
        count = int(span * min(f.fps, 120)) + 8             # one packet a picture: what the window needs
        for limit in (count, 2 * count, 4 * count):
            interval = f"{'' if from_start else format(low, '.6f')}%+#{limit}"
            data = await runner.probe_json(["-select_streams", "v:0", "-read_intervals", interval, "-show_entries",
                                            "packet=pts_time,dts_time,flags", "-i", f.path], timeout_s=timeout_s)
            packets = data.get("packets", [])
            keys, state = _walk(packets, at, None if from_start else f.video_start_s, from_start)
            # read further only when the count ran out on a sound clock: field pictures are two packets each
            if state != "short" or len(packets) < limit:
                break
        if state == "before":           # the moment comes before the picture starts
            return chains.TsSeek()
        if state != "clear":
            log.warning("the timestamps do not run on up to %d ms: seeking without them", t_ms)
            return chains.TsSeek(jumps=True)
        if len(keys) >= back:
            return chains.TsSeek(keyframe_s=keys[-back])
        if from_start:
            return chains.TsSeek()
    log.warning("no keyframe found in the %d s before %d ms: reading from the start of the file", window, t_ms)
    return chains.TsSeek()


def _walk(packets: list[dict], at: float, video_start: float | None, from_start: bool) -> tuple[list[float], str]:
    """(keyframe times at or before `at`, what the packets say), in reading order: "clear" (they run on one clock up to
    `at`), "short" (on one clock, but they end before it), "before" (the first one is the picture's own first, after
    `at`), else "jumps"."""
    keys: list[float] = []
    first = latest = previous = None
    for packet in packets:
        pts = _seconds(packet.get("pts_time"))
        dts = _seconds(packet.get("dts_time"))
        pts, dts = (dts if pts is None else pts), (pts if dts is None else dts)
        if pts is None or dts is None:
            continue
        if previous is not None and not previous - CLOCK_BACK_S <= dts <= previous + CLOCK_LEAP_S:
            return keys, "jumps"
        previous = dts
        first = pts if first is None else first
        latest = pts if latest is None else max(latest, pts)
        if "K" in packet.get("flags", "") and pts <= at:
            keys.append(pts)
        if dts > at + 0.5:
            break
    if latest is None:
        return keys, "jumps"
    if not from_start and first > at:  # pyright: ignore[reportOptionalOperand] - set together with `latest`
        return keys, "before" if video_start is not None and first <= video_start + 0.5 else "jumps"  # pyright: ignore[reportOptionalOperand] - set together with `latest`
    return keys, "short" if latest < at - 1 else "clear"


def _fingerprint(path: Path) -> str:
    st = os.stat(path)
    return hashlib.sha1(f"{path}|{st.st_size}|{st.st_mtime_ns}".encode(), usedforsecurity=False).hexdigest()[:16]


def _row_key(fingerprint: str) -> str:
    """What the `probe.fingerprint` column holds: the file's fingerprint and the layout of `facts`. Raise the number when
    `MediaFacts` changes. A row of another layout is probed again, by this version and by an older one after a roll back
    (which cannot read a field it does not know)."""
    return f"{fingerprint}/5"


def _lookup(ctx: MediaContext, item_id: int) -> tuple[MediaFacts | None, Path, str, int]:
    """(cached facts when still valid, the file, its fingerprint, the item's duration). Blocking: run in a thread."""
    con = ctx.connect()
    try:
        item = con.execute("SELECT * FROM item WHERE id = ?", (item_id,)).fetchone()
        if item is None:
            raise KeyError(item_id)
        path = ctx.resolve_path(item)
        if path is None:
            raise FileNotFoundError(f"item {item_id} has no readable media file")
        fingerprint = _fingerprint(path)
        row = con.execute("SELECT fingerprint, facts FROM probe WHERE item_id = ?", (item_id,)).fetchone()
        cached = MediaFacts(**json.loads(row["facts"])) if row is not None and row["fingerprint"] == _row_key(fingerprint) else None
        return cached, path, fingerprint, item["duration_ms"]
    finally:
        con.close()


def _store(ctx: MediaContext, item_id: int, fingerprint: str, found: MediaFacts) -> None:
    con = ctx.connect()
    try:
        con.execute("INSERT INTO probe(item_id, fingerprint, facts, crop, probed_at) VALUES (?, ?, ?, NULL, ?) "
                    "ON CONFLICT(item_id) DO UPDATE SET fingerprint = excluded.fingerprint, facts = excluded.facts, "
                    # the same file probed again for a new layout keeps the crop already detected for it
                    "crop = CASE WHEN probe.fingerprint IN (excluded.fingerprint, ?) THEN probe.crop END, "
                    "probed_at = excluded.probed_at",
                    (item_id, _row_key(fingerprint), json.dumps(asdict(found)), int(time.time()), fingerprint))
    finally:
        con.close()


async def facts(ctx: MediaContext, item_id: int) -> MediaFacts:
    """MediaFacts for an item, from the `probe` table while the file is unchanged, else from one ffprobe call.

    Single flight per item: callers asking at the same time share one lookup and one ffprobe run."""
    return await ctx.flights.run(f"probe:{item_id}", lambda: _facts(ctx, item_id))


async def _facts(ctx: MediaContext, item_id: int) -> MediaFacts:
    cached, path, fingerprint, duration_ms = await asyncio.to_thread(_lookup, ctx, item_id)
    if cached is not None:
        return cached
    data = await ctx.runner.probe_json(["-show_streams", "-show_format", "-i", str(path)])
    found = facts_from_ffprobe(data, path=str(path), fingerprint=fingerprint, fallback_duration_ms=duration_ms)
    await asyncio.to_thread(_store, ctx, item_id, fingerprint, found)
    return found


def _last_crop(text: str) -> str | None:
    """The final crop rectangle printed by the metadata filter; with reset=0 it covers the whole sample."""
    values: dict[str, str] = {}
    for name, number in re.findall(r"lavfi\.cropdetect\.([whxy])=(\d+)", text):
        values[name] = number
    return ":".join(values[k] for k in "whxy") if len(values) == 4 else None


def _frame_time(text: str, start: float) -> float | None:
    """File time of the decoded frame. The filter reports it relative to the input seek, so the seek is added back."""
    found = re.search(r"pts_time:(-?[0-9.]+(?:e[-+]?\d+)?)", text)
    return float(found.group(1)) + start if found else None


async def _sample(runner: Runner, f: MediaFacts, index: int) -> tuple[float, tuple[int, int, int, int]] | None:
    """(file time of the frame, its picture rectangle (x, y, w, h)) for the keyframe at or before one position
    (`-noaccurate_seek`: a long keyframe interval cannot leave a position without one), or None when the frame has no
    usable rectangle or time. A failed run raises: a sample that did not run is not a vote for "no bars"."""
    start = f.duration_ms * (index + 1) / (CROP_SAMPLES + 1) / 1000
    args = ["-noaccurate_seek", "-skip_frame", "nokey", "-ss", f"{start:.3f}", "-t", str(CROP_BOUND_S), *chains.input_threads(CROP_THREADS), "-i", f.path, "-an", "-sn", "-dn",
            "-frames:v", "1", "-vf", CROP_FILTER, *chains.output_threads(CROP_THREADS), "-f", "null", "-"]
    out = await runner.run(args, weight_mb=admission.estimate_mb(f, kind="crop", threads=CROP_THREADS), timeout_s=20,
                           key=f"crop:{f.fingerprint}:{index}", capture_stdout=True)
    text = out.decode("utf-8", "replace")
    found, at = _last_crop(text), _frame_time(text, start)
    if found is None or at is None:
        return None
    w, h, x, y = (int(v) for v in found.split(":"))
    return at, (x, y, w, h)


async def detect_crop(runner: Runner, f: MediaFacts) -> str | None:
    """"w:h:x:y" when black bars were found, None when detection ran and there are none. Raises `FFmpegError` when a
    sample could not run (nothing may be concluded then).

    Eight single keyframes are decoded (never a stream of frames). A frame much thinner than the picture is a dark
    scene and is ignored. The answer is the bounding box of the rest, because bright content can never lie outside the
    true picture and a dark scene only shows a part of it; it counts when at least three frames show exactly that box
    (within a few pixels), so a dark source whose frames each show a different part gives no crop, and so does one odd
    frame with content in the bars. It must remove at least 4 percent of the height or the width.
    """
    turn = asyncio.Semaphore(CROP_PARALLEL)    # one detection must not put eight jobs in the wait queue at once

    async def one(index: int):
        async with turn:
            return await _sample(runner, f, index)
    samples = await together(one(i) for i in range(CROP_SAMPLES))
    frames: list[tuple[float, tuple[int, int, int, int]]] = []       # samples that decoded one keyframe vote once
    for sample in sorted((s for s in samples if s), key=lambda s: s[0]):
        if not frames or sample[0] - frames[-1][0] > CROP_SAME_FRAME_S:
            frames.append(sample)
    seen = [b for _, b in frames if b[2] >= CROP_MIN_SIDE * f.width and b[3] >= CROP_MIN_SIDE * f.height]
    if not seen:
        return None
    left = min(b[0] for b in seen)
    top = min(b[1] for b in seen)
    right = max(b[0] + b[2] for b in seen)
    bottom = max(b[1] + b[3] for b in seen)
    agree = sum(1 for b in seen if max(abs(b[0] - left), abs(b[1] - top), abs(b[0] + b[2] - right),
                                      abs(b[1] + b[3] - bottom)) <= CROP_TOLERANCE)
    width, height = right - left, bottom - top
    if agree < CROP_MIN_AGREE or max(1 - height / f.height, 1 - width / f.width) < CROP_MIN_REMOVED:
        return None
    return f"{width}:{height}:{left}:{top}"


def _auto_crop_on(ctx: MediaContext) -> bool:
    con = ctx.connect()
    try:
        return knobs.get(con, "auto_crop")
    finally:
        con.close()


def _stored_crop(ctx: MediaContext, item_id: int, fingerprint: str) -> str | None:
    """The stored answer, or None when detection has not run. Blocking: run in a thread."""
    con = ctx.connect()
    try:
        row = con.execute("SELECT crop FROM probe WHERE item_id = ? AND fingerprint = ?",
                          (item_id, _row_key(fingerprint))).fetchone()
        return row["crop"] if row is not None else None
    finally:
        con.close()


def _save_crop(ctx: MediaContext, item_id: int, fingerprint: str, found: str | None) -> None:
    """A detection fills an empty answer only; one the person set while it ran stands."""
    con = ctx.connect()
    try:
        con.execute("UPDATE probe SET crop = ? WHERE item_id = ? AND fingerprint = ? AND crop IS NULL",
                    (found or NO_CROP, item_id, _row_key(fingerprint)))
    finally:
        con.close()


async def _known(ctx: MediaContext, item_id: int) -> tuple[MediaFacts, str | None] | None:
    """(facts, stored answer or None for "not detected yet"); None when `auto_crop` is off."""
    if not await asyncio.to_thread(_auto_crop_on, ctx):
        return None
    f = await facts(ctx, item_id)
    return f, await asyncio.to_thread(_stored_crop, ctx, item_id, f.fingerprint)


async def crop(ctx: MediaContext, item_id: int) -> str | None:
    """"w:h:x:y" when black bars were found, else None. Honours `auto_crop`; the answer is kept per file version.

    A detection that could not run (an FFmpeg error or a timeout in any sample) returns None and stores nothing, so
    the next request tries again; only a detection that ran and found no bars stores `NO_CROP`."""
    known = await _known(ctx, item_id)
    if known is None:
        return None
    f, stored = known
    if stored is not None:
        return stored or None
    try:                                               # one detection per file version, whoever asks (a preview's background run too)
        return await ctx.flights.run(f"crop-detect:{item_id}:{f.fingerprint}", lambda: _detect_and_save(ctx, item_id, f))
    except FFmpegError:
        return None


async def _detect_and_save(ctx: MediaContext, item_id: int, f: MediaFacts) -> str | None:
    found = await detect_crop(ctx.runner, f)           # no connection is held while FFmpeg runs
    await asyncio.to_thread(_save_crop, ctx, item_id, f.fingerprint, found)
    kept = await asyncio.to_thread(_stored_crop, ctx, item_id, f.fingerprint)
    return found if kept is None else kept or None      # the answer that stands, which may be one set while this ran


async def stored_crop(ctx: MediaContext, item_id: int) -> str | None:
    """For previews: the stored answer, or None at once. When there is none, detection is queued in the background."""
    known = await _known(ctx, item_id)
    if known is None:
        return None
    if known[1] is None:
        ctx.crops.request(ctx, item_id, crop)
    return known[1] or None


async def crop_state(ctx: MediaContext, item_id: int) -> dict:
    """What the editor shows: "cropped" (with the rectangle's size), "uncropped", "unknown" (not detected yet) or "off"
    (the `auto_crop` setting is off, so a stored answer is ignored). Starts no detection."""
    known = await _known(ctx, item_id)
    if known is None:
        return {"state": "off", "width": None, "height": None}
    stored = known[1]
    if stored is None:
        return {"state": "unknown", "width": None, "height": None}
    if stored == NO_CROP:
        return {"state": "uncropped", "width": None, "height": None}
    width, height = stored.split(":")[:2]
    return {"state": "cropped", "width": int(width), "height": int(height)}


def _replace_crop(ctx: MediaContext, item_id: int, fingerprint: str, value: str | None) -> None:
    con = ctx.connect()
    try:
        con.execute("UPDATE probe SET crop = ? WHERE item_id = ? AND fingerprint = ?", (value, item_id, _row_key(fingerprint)))
    finally:
        con.close()


async def set_crop(ctx: MediaContext, item_id: int, mode: str) -> dict:
    """The person's answer for one file version. "never" stores `NO_CROP`; "detect" clears the answer and detects again.

    A detection that is already running for this file joins this one (one flight), so "detect" may return that run's
    answer rather than a fresh decode: same file, same result."""
    f = await facts(ctx, item_id)
    await asyncio.to_thread(_replace_crop, ctx, item_id, f.fingerprint, NO_CROP if mode == "never" else None)
    if mode == "detect":
        await crop(ctx, item_id)
    return await crop_state(ctx, item_id)
