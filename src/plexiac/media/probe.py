"""Facts about a media file (ffprobe) and black-bar detection, both cached in the `probe` table."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from plexiac.media import knobs
from plexiac.media.context import MediaContext
from plexiac.media.runner import FFmpegError, Runner
from plexiac.models import MediaFacts

INTERLACED_ORDERS = frozenset({"tt", "bb", "tb", "bt"})
DV_BY_COMPATIBILITY = {1: "DV-HDR10", 4: "DV-HLG", 6: "DV-HDR10", 2: "DV-SDR"}   # bl_signal_compatibility_id

CROP_FRACTIONS = (0.2, 0.4, 0.6, 0.8)
CROP_SAMPLE_S = 2
CROP_MIN_AGREE = 3
CROP_MIN_REMOVED = 0.04          # of the height
CROP_FILTER = "cropdetect=limit=24:round=2:reset=0,metadata=mode=print:file=-"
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
        return DV_BY_COMPATIBILITY.get(dv.get("dv_bl_signal_compatibility_id"), "DV-SDR")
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


def facts_from_ffprobe(data: dict, *, path: str, fingerprint: str, fallback_duration_ms: int = 0) -> MediaFacts:
    """Turn ffprobe's JSON (`-show_streams -show_format`) into MediaFacts."""
    video = next((s for s in data.get("streams", [])
                  if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise ValueError("the file has no video stream")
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
        hdr=classify_hdr(video.get("color_transfer"), dv),
        fingerprint=fingerprint,
    )


def _fingerprint(path: Path) -> str:
    st = os.stat(path)
    return hashlib.sha1(f"{path}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:16]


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
        cached = MediaFacts(**json.loads(row["facts"])) if row is not None and row["fingerprint"] == fingerprint else None
        return cached, path, fingerprint, item["duration_ms"]
    finally:
        con.close()


def _store(ctx: MediaContext, item_id: int, fingerprint: str, found: MediaFacts) -> None:
    con = ctx.connect()
    try:
        con.execute("INSERT INTO probe(item_id, fingerprint, facts, crop, probed_at) VALUES (?, ?, ?, NULL, ?) "
                    "ON CONFLICT(item_id) DO UPDATE SET fingerprint = excluded.fingerprint, facts = excluded.facts, "
                    "crop = NULL, probed_at = excluded.probed_at",
                    (item_id, fingerprint, json.dumps(asdict(found)), int(time.time())))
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


async def _sample(runner: Runner, f: MediaFacts, index: int, fraction: float) -> str | None:
    start = f.duration_ms * fraction / 1000
    args = ["-ss", f"{start:.3f}", "-t", str(CROP_SAMPLE_S), "-i", f.path, "-an", "-sn", "-vf", CROP_FILTER,
            "-f", "null", "-"]
    try:
        out = await runner.run(args, timeout_s=30, key=f"crop:{f.fingerprint}:{index}", capture_stdout=True)
    except FFmpegError:
        return None     # a bad sample only counts as a vote for "no crop"
    return _last_crop(out.decode("utf-8", "replace"))


async def detect_crop(runner: Runner, f: MediaFacts) -> str | None:
    """Four samples; the crop wins when three agree and it removes at least 4 percent of the height."""
    found = await asyncio.gather(*(_sample(runner, f, i, x) for i, x in enumerate(CROP_FRACTIONS)))
    votes = Counter(c for c in found if c)
    if not votes:
        return None
    best, count = votes.most_common(1)[0]
    if count < CROP_MIN_AGREE:
        return None
    return best if (f.height - int(best.split(":")[1])) / f.height >= CROP_MIN_REMOVED else None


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
                          (item_id, fingerprint)).fetchone()
        return row["crop"] if row is not None else None
    finally:
        con.close()


def _save_crop(ctx: MediaContext, item_id: int, fingerprint: str, found: str | None) -> None:
    con = ctx.connect()
    try:
        con.execute("UPDATE probe SET crop = ? WHERE item_id = ? AND fingerprint = ?",
                    (found or NO_CROP, item_id, fingerprint))
    finally:
        con.close()


async def crop(ctx: MediaContext, item_id: int) -> str | None:
    """"w:h:x:y" when black bars were found, else None. Honours `auto_crop`; the answer is kept per file version."""
    if not await asyncio.to_thread(_auto_crop_on, ctx):
        return None
    f = await facts(ctx, item_id)
    stored = await asyncio.to_thread(_stored_crop, ctx, item_id, f.fingerprint)
    if stored is not None:
        return stored or None
    found = await detect_crop(ctx.runner, f)       # no connection is held while FFmpeg runs
    await asyncio.to_thread(_save_crop, ctx, item_id, f.fingerprint, found)
    return found
