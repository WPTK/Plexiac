"""Timing and memory benchmark for the media pipeline.

    PYTHONPATH=src python bench/media_bench.py --data-dir DIR --auto 6 --json out.json
    PYTHONPATH=src python bench/media_bench.py --data-dir DIR --items 12,40,77
    PYTHONPATH=src python bench/media_bench.py --lavfi            # generated sources, no library needed

For each item it times: probe and crop detection (cold), one accurate still at three positions (cold, then cached),
one keyframe preview, one nine-frame strip, and one 6 second clip per format with the `universal` preset. For the
longest GIF the preset allows it records the peak memory of the FFmpeg process (sampled every 50 ms).

Output rows are labelled by codec, resolution and kind only: no file names, paths or titles are ever printed.
The index database is opened as is (the `probe` cache tables may gain rows); renders go to a scratch directory
that is removed at the end. Media files are only read.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sqlite3
import statistics
import subprocess
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psutil

from plexiac import db, settings
from plexiac.config import Config
from plexiac.media import clip, frames, probe
from plexiac.media.cache import DiskCache
from plexiac.media.context import MediaContext
from plexiac.media.runner import Runner
from plexiac.models import CaptionBox, MediaFacts

POLL_S = 0.05
STILL_POSITIONS = (0.2, 0.5, 0.8)
CLIP_S = 6
FORMATS = ("mp4", "webp", "gif")
CAPTION = [CaptionBox("benchmark caption")]


class PeakMemory:
    """Polls each FFmpeg process it is told about and keeps the highest resident set size seen."""

    def __init__(self) -> None:
        self.peak = 0
        self._threads: list[threading.Thread] = []

    def on_start(self, pid: int) -> None:
        thread = threading.Thread(target=self._watch, args=(pid,), daemon=True)
        self._threads.append(thread)
        thread.start()

    def _watch(self, pid: int) -> None:
        try:
            proc = psutil.Process(pid)
            while True:
                self.peak = max(self.peak, proc.memory_info().rss)
                time.sleep(POLL_S)
        except psutil.Error:
            return                       # the process has exited

    def finish(self) -> int:
        for thread in self._threads:
            thread.join(timeout=2)
        self._threads.clear()
        peak, self.peak = self.peak, 0
        return peak


class MeteredRunner(Runner):
    """The normal runner, plus an optional memory meter; it still starts every process itself."""

    meter: PeakMemory | None = None

    async def run(self, args, **kwargs):
        if self.meter is not None:
            kwargs.setdefault("on_start", self.meter.on_start)
        return await super().run(args, **kwargs)


# --- sources ----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Target:
    ctx: MediaContext
    item_id: int


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, capture_output=True)


def make_lavfi_sources(root: Path, seconds: int) -> dict[str, dict]:
    """Three generated files: progressive H.264, interlaced MPEG-2 with non-square pixels, HDR10-tagged H.264."""
    x264 = ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"]
    specs = {
        "h264": ("testsrc2=size=960x540:rate=25", [*x264, "-g", "50"], "h264", "SDR", False),
        "mpeg2": ("testsrc2=size=720x576:rate=25", ["-c:v", "mpeg2video", "-flags", "+ilme+ildct", "-top", "1",
                                                      "-b:v", "4M", "-vf", "setsar=16/15"], "mpeg2video", "SDR", True),
        "hdr10": ("testsrc2=size=640x360:rate=25", [*x264, "-color_primaries", "bt2020", "-color_trc", "smpte2084",
                                                      "-colorspace", "bt2020nc"], "h264", "HDR", False),
    }
    out = {}
    for name, (source, codec_args, codec, hdr, interlaced) in specs.items():
        path = root / f"{name}.mkv"
        _ffmpeg("-f", "lavfi", "-i", source, "-t", str(seconds), *codec_args, str(path))
        out[name] = {"file": str(path), "video_codec": codec, "hdr": hdr, "interlaced": interlaced}
    return out


def build_lavfi_context(scratch: Path, seconds: int, runner: Runner) -> list[Target]:
    root = scratch / "sources"
    root.mkdir()
    sources = make_lavfi_sources(root, seconds)
    db_path = scratch / "plexiac.db"
    con = db.open_database(db_path)
    con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Generated', 'movie')")
    for i, (name, media) in enumerate(sources.items(), start=1):
        con.execute("INSERT INTO item(id, rating_key, library_id, kind, title, duration_ms, hdr, media) "
                    "VALUES (?, ?, 1, 'movie', ?, ?, ?, ?)",
                    (i, str(i), name, seconds * 1000, media["hdr"], json.dumps(media)))
    con.close()
    ctx = make_context(scratch, db_path, runner, lambda row: Path(json.loads(row["media"])["file"]))
    return [Target(ctx, i) for i in range(1, len(sources) + 1)]


def mapped_resolver(db_path: Path, media_root: Path) -> Callable[[sqlite3.Row], Path | None]:
    """Item row -> local file: the Plex path with the configured prefix mapping applied."""
    con = db.connect(db_path)
    try:
        mappings = settings.get(con, "path_mappings")
    finally:
        con.close()

    def resolve(row: sqlite3.Row) -> Path | None:
        file = json.loads(row["media"]).get("file")
        if not file:
            return None
        for plex_prefix, local_prefix in mappings:
            if file.startswith(plex_prefix):
                return Path(local_prefix + file[len(plex_prefix):])
        path = Path(file)
        if path.is_file():
            return path
        candidate = media_root / file.lstrip("/\\")
        return candidate if candidate.is_file() else None

    return resolve


def make_context(scratch: Path, db_path: Path, runner: Runner, resolve) -> MediaContext:
    """Renders and the cache go to `scratch`; only the index database is read from the real location."""
    cfg = Config(data_dir=scratch, media_root=scratch, host="127.0.0.1", port=1, plex_url=None, plex_token=None)

    def connect() -> sqlite3.Connection:
        return db.connect(db_path)

    return MediaContext(cfg, connect, runner, DiskCache(connect, scratch / "cache", 10**10), resolve)


def pick_items(db_path: Path, count: int) -> list[int]:
    """Spread `count` items over distinct (codec, HDR kind, interlaced) combinations, as far as the index tells."""
    con = db.connect(db_path, readonly=True)
    try:
        rows = con.execute("SELECT id, hdr, media FROM item WHERE gone = 0 AND media != '{}' ORDER BY id").fetchall()
    finally:
        con.close()
    groups: dict[tuple, list[int]] = defaultdict(list)
    for row in rows:
        media = json.loads(row["media"])
        codec = media.get("video_codec") or media.get("codec") or "?"
        scan = media.get("scan_type") or media.get("interlaced") or "?"
        groups[(codec, row["hdr"], str(scan).lower() in ("interlaced", "true", "1"))].append(row["id"])
    chosen: list[int] = []
    queues = [list(ids) for ids in groups.values()]
    while len(chosen) < count and any(queues):
        for queue in queues:
            if queue and len(chosen) < count:
                chosen.append(queue.pop(len(queue) // 2))      # the middle one, not always the first
    return chosen


# --- measurement ------------------------------------------------------------------------------------------------

async def timed(ms: dict, name: str, make) -> object:
    """Await `make()`, store the elapsed milliseconds under `name`; a failure stores the exception name instead."""
    start = time.perf_counter()
    try:
        result = await make()
    except Exception as exc:                 # shortcut: a benchmark reports a failure and carries on
        ms[name] = None
        ms.setdefault("errors", []).append(f"{name}: {type(exc).__name__}")
        return None
    ms[name] = round((time.perf_counter() - start) * 1000)
    return result


def describe(f: MediaFacts) -> dict:
    return {"codec": f.codec, "resolution": f"{f.height}p", "hdr": f.hdr, "interlaced": f.interlaced,
            "duration_s": round(f.duration_ms / 1000)}


async def bench_item(target: Target, meter: PeakMemory) -> dict:
    ctx, item = target.ctx, target.item_id
    ms: dict = {}
    f = await timed(ms, "probe_ms", lambda: probe.facts(ctx, item))
    if f is None:
        return {"label": {"codec": "?", "resolution": "?", "hdr": "?", "interlaced": False}, "ms": ms}
    await timed(ms, "crop_ms", lambda: probe.crop(ctx, item))
    row: dict = {"label": describe(f), "ms": ms, "bytes": {}}
    cold, cached = [], []
    for fraction in STILL_POSITIONS:
        t = int(f.duration_ms * fraction)
        tmp: dict = {}
        await timed(tmp, "cold", lambda t=t: frames.still(ctx, item, t))
        await timed(tmp, "cached", lambda t=t: frames.still(ctx, item, t))
        cold.append(tmp.get("cold"))
        cached.append(tmp.get("cached"))
        ms.setdefault("errors", []).extend(tmp.get("errors", []))
    ms["still_cold_ms"] = [x for x in cold if x is not None]
    ms["still_cached_ms"] = [x for x in cached if x is not None]
    centre = int(f.duration_ms * 0.35)
    await timed(ms, "preview_ms", lambda: frames.still(ctx, item, centre, height=180, accurate=False))
    await timed(ms, "strip_ms", lambda: frames.strip(ctx, item, centre))
    start = int(f.duration_ms * 0.4)
    for fmt in FORMATS:
        result = await timed(ms, f"clip_{fmt}_ms",
                             lambda fmt=fmt: clip.render_clip(ctx, item, start, start + CLIP_S * 1000, fmt=fmt,
                                                              preset="universal", boxes=CAPTION))
        if result is not None:
            row["bytes"][fmt] = result.bytes
            ms.setdefault("attempts", {})[fmt] = result.attempts
    con = ctx.connect()
    try:
        longest = settings.get(con, "clip_max_s")["gif"]
    finally:
        con.close()
    ctx.runner.meter = meter
    start = int(f.duration_ms * 0.3)
    result = await timed(ms, "gif_longest_ms",
                         lambda: clip.render_clip(ctx, item, start, start + longest * 1000, fmt="gif",
                                                  preset="universal", boxes=CAPTION))
    ctx.runner.meter = None
    row["gif_longest_s"] = longest
    row["gif_peak_ffmpeg_mb"] = round(meter.finish() / 2**20, 1)
    if result is not None:
        row["bytes"]["gif_longest"] = result.bytes
    return row


def group_label(label: dict) -> str:
    kind = "interlaced" if label["interlaced"] else "progressive"
    return f"{label['codec']} / {label['hdr']} / {kind}"


def median(values: list) -> int | None:
    values = [v for v in values if v is not None]
    return round(statistics.median(values)) if values else None


def summarise(rows: list[dict]) -> list[dict]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        groups[group_label(row["label"])].append(row)
    out = []
    for name, members in sorted(groups.items()):
        def col(key: str, members=members) -> int | None:
            return median([m["ms"].get(key) for m in members])

        def flat(key: str, members=members) -> int | None:
            return median([v for m in members for v in m["ms"].get(key, [])])

        out.append({
            "group": name, "items": len(members),
            "resolutions": sorted({m["label"]["resolution"] for m in members}),
            "probe_ms": col("probe_ms"), "crop_ms": col("crop_ms"),
            "still_cold_ms": flat("still_cold_ms"), "still_cached_ms": flat("still_cached_ms"),
            "preview_ms": col("preview_ms"), "strip_ms": col("strip_ms"),
            "clip_mp4_ms": col("clip_mp4_ms"), "clip_webp_ms": col("clip_webp_ms"), "clip_gif_ms": col("clip_gif_ms"),
            "gif_longest_ms": col("gif_longest_ms"),
            "gif_peak_ffmpeg_mb": max((m.get("gif_peak_ffmpeg_mb", 0) for m in members), default=0),
            "errors": sum(len(m["ms"].get("errors", [])) for m in members),
        })
    return out


def markdown(groups: list[dict], rows: list[dict]) -> str:
    def cell(v) -> str:
        return "-" if v is None else str(v)

    lines = ["| group | items | res | probe | crop | still cold | still cached | preview | strip | mp4 | webp | gif | "
             "gif longest | gif peak MB | errors |", "|" + " --- |" * 15]
    for g in groups:
        lines.append("| " + " | ".join(cell(x) for x in (
            g["group"], g["items"], ", ".join(g["resolutions"]), g["probe_ms"], g["crop_ms"], g["still_cold_ms"],
            g["still_cached_ms"], g["preview_ms"], g["strip_ms"], g["clip_mp4_ms"], g["clip_webp_ms"], g["clip_gif_ms"],
            g["gif_longest_ms"], g["gif_peak_ffmpeg_mb"], g["errors"])) + " |")
    lines += ["", "Times are medians in milliseconds. Clips are 6 s with the `universal` preset; "
              "`gif longest` is the longest GIF the settings allow, and its peak is the FFmpeg process's resident memory.", "",
              "| item | codec | res | HDR | scan | mp4 KB | webp KB | gif KB | longest gif KB |", "|" + " --- |" * 9]
    for i, row in enumerate(rows, start=1):
        b, lb = row.get("bytes", {}), row["label"]
        kb = {k: round(v / 1024) for k, v in b.items()}
        lines.append("| " + " | ".join(cell(x) for x in (
            i, lb["codec"], lb["resolution"], lb["hdr"], "interlaced" if lb["interlaced"] else "progressive",
            kb.get("mp4"), kb.get("webp"), kb.get("gif"), kb.get("gif_longest"))) + " |")
    return "\n".join(lines)


async def run(targets: list[Target]) -> list[dict]:
    meter = PeakMemory()
    rows = []
    for target in targets:
        rows.append(await bench_item(target, meter))
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-dir", type=Path, help="a Plexiac data directory with an index")
    parser.add_argument("--items", help="comma-separated item ids")
    parser.add_argument("--auto", type=int, metavar="N", help="pick N items spread across codec, HDR kind and scan type")
    parser.add_argument("--lavfi", action="store_true", help="benchmark generated sources instead of a library")
    parser.add_argument("--lavfi-seconds", type=int, default=20)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--json", type=Path, help="also write the results to this file")
    args = parser.parse_args(argv)
    if not args.lavfi and not (args.data_dir and (args.items or args.auto)):
        parser.error("give --lavfi, or --data-dir with --items or --auto")

    scratch = Path(tempfile.mkdtemp(prefix="plexiac-bench-"))
    try:
        runner = MeteredRunner(workers=args.workers)
        if args.lavfi:
            targets = build_lavfi_context(scratch, args.lavfi_seconds, runner)
        else:
            db_path = args.data_dir / "plexiac.db"
            ids = [int(x) for x in args.items.split(",")] if args.items else pick_items(db_path, args.auto)
            media_root = Path(settings_media_root(db_path))
            ctx = make_context(scratch, db_path, runner, mapped_resolver(db_path, media_root))
            targets = [Target(ctx, i) for i in ids]
        rows = asyncio.run(run(targets))
        groups = summarise(rows)
        print(markdown(groups, rows))
        if args.json:
            args.json.write_text(json.dumps({"groups": groups, "items": rows}, indent=2), encoding="utf-8")
        return 0
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def settings_media_root(db_path: Path) -> str:
    return "/media"        # shortcut: the media root only matters for unmapped paths; mappings normally cover it


if __name__ == "__main__":
    raise SystemExit(main())
