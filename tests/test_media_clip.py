"""Clip rendering: pure command builders, shapes and the size ladder, then real encodes on generated sources."""
from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import numpy as np
import psutil
import pytest
from PIL import Image

from plexiac import db, settings
from plexiac.config import Config
from plexiac.media import clip, history, probe
from plexiac.media.cache import DiskCache
from plexiac.media.clip import PRESETS, Preset, Shape
from plexiac.media.context import MediaContext
from plexiac.media.runner import Cancelled, FFmpegError, Runner
from plexiac.models import CaptionBox, MediaFacts

ffmpeg_only = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]


def facts(**changes) -> MediaFacts:
    base = {"path": "/media/a.mkv", "duration_ms": 120_000, "width": 1920, "height": 1080, "fps": 24.0,
            "codec": "h264", "interlaced": False, "sar": 1.0, "hdr": "SDR", "fingerprint": "fp"}
    return MediaFacts(**{**base, **changes})


SHAPE = Shape(480, 270, 15, 256)
COMMON = {"shape": SHAPE, "crop": None, "tonemap": "hable", "threads": 4, "dv5_placebo": False}


def builders(f: MediaFacts, caption_png: str | None):
    kw = {**COMMON, "caption_png": caption_png}
    return {
        "mp4": clip.mp4_cmd(f, 5_000, 4_000, "out.mp4", maxrate_kbps=400, **kw),
        "webp": clip.webp_cmd(f, 5_000, 4_000, "out.webp", **kw),
        "palette": clip.gif_palette_cmd(f, 5_000, 4_000, "palette.png", **kw),
        "gif": clip.gif_render_cmd(f, 5_000, 4_000, "palette.png", "out.gif", **kw),
    }


# --- pure builders ----------------------------------------------------------------------------------------------

def test_mp4_command() -> None:
    cmd = clip.mp4_cmd(facts(), 5_000, 4_000, "out.mp4", maxrate_kbps=400, **COMMON, caption_png="cap.png")
    assert cmd[:8] == ["-ss", "5.000", "-t", "4.500", "-threads", "4", "-i", "/media/a.mkv"]
    assert cmd[cmd.index("-c:v"):cmd.index("-c:v") + 2] == ["-c:v", "libx264"]
    for pair in (["-preset", "medium"], ["-crf", "23"], ["-maxrate", "400k"], ["-bufsize", "800k"],
                 ["-pix_fmt", "yuv420p"], ["-movflags", "+faststart"], ["-map", "[o]"]):
        assert pair[0] in cmd and cmd[cmd.index(pair[0]) + 1] == pair[1], pair
    assert cmd[cmd.index("-frames:v") + 1] == "60"                        # 4 s at 15 fps: the exact length
    assert "-an" in cmd and cmd[-2:] == ["-y", "out.mp4"]
    assert cmd.index("cap.png") > cmd.index("/media/a.mkv")
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "overlay=format=auto" in graph and "[1:v]" in graph and "scale=480:270" in graph


def test_mp4_without_a_budget_has_no_rate_cap() -> None:
    cmd = clip.mp4_cmd(facts(), 0, 4_000, "o.mp4", **COMMON)
    assert "-maxrate" not in cmd and "-bufsize" not in cmd
    assert "overlay" not in cmd[cmd.index("-filter_complex") + 1]


def test_webp_command() -> None:
    cmd = clip.webp_cmd(facts(), 0, 3_000, "o.webp", **COMMON)
    i = cmd.index("-c:v")
    assert cmd[i:i + 8] == ["-c:v", "libwebp_anim", "-lossless", "0", "-quality", "60", "-loop", "0"]


def test_gif_palette_pass_graph() -> None:
    cmd = clip.gif_palette_cmd(facts(), 0, 3_000, "palette.png", **COMMON)
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "fps=15" in graph and "scale=480:270:flags=lanczos" in graph
    assert graph.endswith("palettegen=stats_mode=diff:max_colors=256[p]")
    assert cmd[-2:] == ["-y", "palette.png"] and "-frames:v" in cmd


def test_gif_render_reads_the_media_and_the_palette_file() -> None:
    cmd = clip.gif_render_cmd(facts(), 0, 3_000, "palette.png", "o.gif", **COMMON, caption_png="cap.png")
    inputs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
    assert inputs == ["/media/a.mkv", "palette.png", "cap.png"]
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "[o][1:v]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle[g]" in graph
    assert "[2:v]overlay" in graph


@pytest.mark.parametrize("changes", [{}, {"interlaced": True, "codec": "mpeg2video"}, {"hdr": "HDR10"}, {"hdr": "DV5"},
                                      {"sar": 32 / 27}])
@pytest.mark.parametrize("caption_png", [None, "cap.png"])
def test_no_built_command_uses_the_split_graph(changes, caption_png) -> None:
    for name, cmd in builders(facts(**changes), caption_png).items():
        assert not any("split" in arg for arg in cmd), name


def test_hybrid_seek_puts_the_second_seek_after_every_input() -> None:
    cmd = clip.gif_render_cmd(facts(interlaced=True), 65_000, 3_000, "palette.png", "o.gif", **COMMON,
                              caption_png="cap.png")
    assert cmd[0:2] == ["-ss", "55.000"]
    second = [i for i, a in enumerate(cmd) if a == "-ss"][1]
    assert cmd[second + 1] == "10.000"
    assert second > max(i for i, a in enumerate(cmd) if a == "-i") + 1       # an output option, not on the palette
    assert "bwdif" in cmd[cmd.index("-filter_complex") + 1]


def test_palette_pass_uses_a_plain_input_seek_even_for_hybrid_sources() -> None:
    cmd = clip.gif_palette_cmd(facts(interlaced=True), 65_000, 3_000, "palette.png", **COMMON)
    assert cmd.count("-ss") == 1 and cmd[:2] == ["-ss", "65.000"]       # an output-side -ss would drop the palette frame


def test_media_path_appears_only_as_an_input() -> None:
    for name, cmd in builders(facts(), "cap.png").items():
        assert [i for i, a in enumerate(cmd) if a == "/media/a.mkv"] == [cmd.index("-i") + 1], name
        assert cmd[-1] != "/media/a.mkv"


def test_hdr_uses_the_shared_tone_map_chain() -> None:
    graph = clip.mp4_cmd(facts(hdr="HDR10"), 0, 3_000, "o.mp4", **COMMON)
    assert "tonemap=tonemap=hable" in graph[graph.index("-filter_complex") + 1]
    placebo = clip.mp4_cmd(facts(hdr="DV5"), 0, 3_000, "o.mp4", **{**COMMON, "dv5_placebo": True})
    assert "libplacebo" in placebo[placebo.index("-filter_complex") + 1]


# --- shapes and the ladder --------------------------------------------------------------------------------------

@pytest.mark.parametrize(("changes", "crop", "preset", "expected"), [
    ({}, None, "universal", Shape(480, 270, 15)),
    ({}, None, "discord", Shape(640, 360, 20)),
    ({}, None, "full", Shape(720, 406, 24)),
    ({"width": 320, "height": 240}, None, "universal", Shape(320, 240, 15)),          # never scaled up
    ({}, "1920:800:0:140", "universal", Shape(480, 200, 15)),                          # black bars removed
    ({"width": 720, "height": 480, "sar": 32 / 27}, None, "universal", Shape(480, 270, 15)),   # anamorphic DVD
    ({"fps": 10.0}, None, "universal", Shape(480, 270, 10)),                           # no frame rate invented
])
def test_shape_for(changes, crop, preset, expected) -> None:
    assert clip.shape_for(facts(**changes), crop, PRESETS[preset]) == expected


def test_dimensions_are_always_even() -> None:
    for width in (333, 481, 479, 100):
        s = clip.shape_for(facts(width=1000, height=563), None, Preset("p", 1, width, 15))
        assert s.width % 2 == 0 and s.height % 2 == 0


def test_the_ladder_shrinks_width_first_then_frame_rate_and_colours() -> None:
    f, preset = facts(), PRESETS["small"]
    first = clip.shape_for(f, None, preset)
    second = clip.next_shape(f, None, preset, first, 2, 3_000_000, 2_000_000)
    assert second.width < first.width and second.fps == first.fps and second.colors == 256
    third = clip.next_shape(f, None, preset, second, 3, 3_000_000, 2_000_000)
    assert third.width < second.width and third.fps < second.fps and third.colors == 128
    assert third.fps >= clip.MIN_FPS and third.width >= clip.MIN_WIDTH


def test_the_rate_cap_follows_budget_and_duration() -> None:
    assert clip.maxrate_kbps(None, 5_000) is None
    assert clip.maxrate_kbps(8_000_000, 10_000) == int(8_000_000 * 8 * clip.HEADROOM / 10 / 1000)
    assert clip.maxrate_kbps(1, 10_000) == 50


def test_cached_names_round_trip(tmp_path) -> None:
    name = clip._suffix(Shape(480, 270, 15), 2, True, True, "gif")
    path = tmp_path / ("ab12" + name)
    path.write_bytes(b"x")
    r = clip._from_name(path)
    assert (r.width, r.height, r.fps, r.attempts, r.approximate_colour, r.over_budget) == (480, 270, 15, 2, True, True)
    path2 = tmp_path / ("cd34" + clip._suffix(Shape(2, 4, 8), 1, False, False, "mp4"))
    path2.write_bytes(b"x")
    r2 = clip._from_name(path2)
    assert (r2.attempts, r2.approximate_colour, r2.over_budget) == (1, False, False)


# --- real encodes -----------------------------------------------------------------------------------------------

H264 = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
MPEG2_INTERLACED = ["-c:v", "mpeg2video", "-flags", "+ilme+ildct", "-top", "1", "-b:v", "2M"]


def make_source(path: Path, *args: str, size: str = "640x360", seconds: int = 12, rate: int = 25) -> Path:
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}",
           "-t", str(seconds), *args, str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


@pytest.fixture(scope="module")
def sources(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("clipsources")
    return {
        "h264": make_source(root / "plain.mp4", *H264, "-g", "50"),
        "mpeg2": make_source(root / "old.mpg", *MPEG2_INTERLACED, size="320x240", seconds=14),
        "hdr": make_source(root / "tagged.mp4", *H264, "-vf", "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc", seconds=6),
        "big": make_source(root / "big.mp4", *H264, size="1920x1080", seconds=20),
    }


class FailingPlaceboRunner(Runner):
    async def run(self, args, **kwargs):
        if any("libplacebo" in a for a in args):
            raise FFmpegError(1, "no Vulkan device", [])
        return await super().run(args, **kwargs)


def make_ctx(tmp_path: Path, source: Path, *, runner: Runner | None = None, dv5_placebo: bool = False,
             cap: int = 10**9) -> tuple[MediaContext, int]:
    db_path = tmp_path / "plexiac.db"
    con = db.open_database(db_path)
    con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Films', 'movie')")
    con.execute("INSERT INTO item(id, rating_key, library_id, kind, title, media) VALUES (1, '1', 1, 'movie', 't', ?)",
                (json.dumps({"file": str(source)}),))
    settings.set(con, "auto_crop", False)
    con.close()
    cfg = Config(data_dir=tmp_path, media_root=source.parent, host="127.0.0.1", port=1)

    def connect() -> sqlite3.Connection:
        return db.connect(db_path)

    ctx = MediaContext(cfg, connect, runner or Runner(workers=3), DiskCache(connect, tmp_path / "cache", cap),
                       lambda row: Path(json.loads(row["media"])["file"]), dv5_placebo=dv5_placebo)
    return ctx, 1


def set_setting(ctx: MediaContext, name: str, value) -> None:
    con = ctx.connect()
    # written as stored, so a test can use a value below what the settings page allows (a very short timeout)
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:" + name, json.dumps(value)))
    con.close()


def tmp_files(ctx: MediaContext) -> list[Path]:
    return [p for p in ctx.tmp_dir.rglob("*") if p.is_file()] if ctx.tmp_dir.exists() else []


def ffmpeg_children() -> list[psutil.Process]:
    return [p for p in psutil.Process().children(recursive=True) if "ffmpeg" in p.name().lower()]


async def streams(ctx: MediaContext, path: Path) -> dict:
    """Facts about an output file. Outputs are never inputs of the app, so the app's own ffprobe (which only reads
    the containers of a media library) is not used for them."""
    out = await asyncio.to_thread(subprocess.run, ["ffprobe", "-v", "error", "-of", "json", "-show_streams",
                                                   "-show_format", str(path)], capture_output=True, check=True)
    return json.loads(out.stdout)


def webp_durations(path: Path) -> list[int]:
    """Frame durations in ms, read from the ANMF chunks of an animated WebP."""
    data = path.read_bytes()
    out, pos = [], 12
    while pos + 8 <= len(data):
        tag, size = data[pos:pos + 4], int.from_bytes(data[pos + 4:pos + 8], "little")
        if tag == b"ANMF":
            out.append(int.from_bytes(data[pos + 8 + 12:pos + 8 + 15], "little"))
        pos += 8 + size + (size & 1)
    return out


def image_frames(path: Path) -> int:
    with Image.open(path) as image:
        return image.n_frames


def gif_frame(path: Path, index: int = 0) -> np.ndarray:
    with Image.open(path) as image:
        image.seek(index)
        return np.asarray(image.convert("RGB"), dtype=np.int16)


class TestRender:
    pytestmark = ffmpeg_only

    async def test_mp4_is_playable_with_the_right_size_and_duration(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        result = await clip.render_clip(ctx, item, 2_000, 5_000, fmt="mp4")
        doc = await streams(ctx, result.path)
        video = doc["streams"][0]
        assert (video["codec_name"], video["pix_fmt"]) == ("h264", "yuv420p")
        assert (video["width"], video["height"]) == (480, 270) == (result.width, result.height)
        assert float(doc["format"]["duration"]) == pytest.approx(3.0, abs=0.2)
        assert result.bytes == result.path.stat().st_size and result.bytes < PRESETS["universal"].budget_bytes
        assert result.attempts == 1 and not result.over_budget and not result.approximate_colour
        assert result.path.suffix == ".mp4"
        faststart = result.path.read_bytes()[:4096]
        assert faststart.index(b"moov") < len(faststart)       # +faststart puts the index first

    async def test_webp_is_animated_with_the_right_duration(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        result = await clip.render_clip(ctx, item, 2_000, 5_000, fmt="webp")
        with Image.open(result.path) as image:
            assert image.format == "WEBP" and image.n_frames > 20 and image.size == (480, 270)
        durations = webp_durations(result.path)
        assert len(durations) == image_frames(result.path)
        assert sum(durations) == pytest.approx(3000, abs=250)

    async def test_gif_is_playable_with_the_right_duration(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        result = await clip.render_clip(ctx, item, 2_000, 5_000, fmt="gif")
        doc = await streams(ctx, result.path)
        assert doc["streams"][0]["codec_name"] == "gif"
        assert float(doc["format"]["duration"]) == pytest.approx(3.0, abs=0.3)
        with Image.open(result.path) as image:
            assert image.format == "GIF" and image.size == (480, 270) and image.n_frames >= 30

    @pytest.mark.parametrize("fmt", ["gif", "webp"])
    async def test_captions_change_the_pixels(self, tmp_path, sources, fmt) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        plain = await clip.render_clip(ctx, item, 1_000, 3_000, fmt=fmt)
        words = await clip.render_clip(ctx, item, 1_000, 3_000, fmt=fmt, boxes=[CaptionBox("hello there")])
        assert plain.path != words.path
        before, after = gif_frame(plain.path), gif_frame(words.path)
        diff = np.abs(before - after).sum(axis=2)
        assert (diff > 150).mean() > 0.01                                    # real text, not noise
        assert (diff[: diff.shape[0] // 2] > 150).mean() < (diff[diff.shape[0] // 2:] > 150).mean()   # bottom caption

    async def test_mp4_captions_change_the_pixels(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        plain = await clip.render_clip(ctx, item, 1_000, 3_000, fmt="mp4")
        words = await clip.render_clip(ctx, item, 1_000, 3_000, fmt="mp4", boxes=[CaptionBox("hello there")])
        frames = []
        for name, r in (("a", plain), ("b", words)):
            png = tmp_path / f"{name}.png"
            await ctx.runner.run(["-i", str(r.path), "-frames:v", "1", "-y", str(png)], weight_mb=10, timeout_s=20)
            with Image.open(png) as image:
                frames.append(np.asarray(image.convert("RGB"), dtype=np.int16))
        assert (np.abs(frames[0] - frames[1]).sum(axis=2) > 150).mean() > 0.01

    @pytest.mark.parametrize("fmt", ["mp4", "gif", "webp"])
    async def test_interlaced_mpeg2_source(self, tmp_path, sources, fmt) -> None:
        ctx, item = make_ctx(tmp_path, sources["mpeg2"])
        result = await clip.render_clip(ctx, item, 11_000, 13_000, fmt=fmt)       # needs the hybrid seek
        if fmt == "webp":
            assert sum(webp_durations(result.path)) == pytest.approx(2000, abs=250)
        else:
            doc = await streams(ctx, result.path)
            assert float(doc["format"]["duration"]) == pytest.approx(2.0, abs=0.3)
        assert (result.width, result.height) == (320, 240)                        # never scaled up

    async def test_hdr10_source_is_tone_mapped(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["hdr"])
        await probe.facts(ctx, item)
        con = ctx.connect()
        row = con.execute("SELECT facts FROM probe WHERE item_id = 1").fetchone()
        con.execute("UPDATE probe SET facts = ?", (json.dumps({**json.loads(row[0]), "hdr": "HDR10"}),))
        con.close()
        result = await clip.render_clip(ctx, item, 0, 2_000, fmt="mp4")
        assert result.approximate_colour is False
        assert float((await streams(ctx, result.path))["format"]["duration"]) == pytest.approx(2.0, abs=0.2)

    async def test_dv5_falls_back_to_the_plain_chain_and_says_so(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["hdr"], runner=FailingPlaceboRunner(workers=2), dv5_placebo=True)
        await probe.facts(ctx, item)
        con = ctx.connect()
        row = con.execute("SELECT facts FROM probe WHERE item_id = 1").fetchone()
        con.execute("UPDATE probe SET facts = ?", (json.dumps({**json.loads(row[0]), "hdr": "DV5"}),))
        con.close()
        result = await clip.render_clip(ctx, item, 0, 2_000, fmt="gif")
        assert result.approximate_colour is True
        again = await clip.render_clip(ctx, item, 0, 2_000, fmt="gif")           # the flag survives the cache
        assert again.approximate_colour is True and again.path == result.path

    async def test_duration_is_capped_per_format_and_clamped_to_the_file(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        long = await clip.render_clip(ctx, item, 0, 11_000, fmt="gif")           # gif limit is 8 s
        assert float((await streams(ctx, long.path))["format"]["duration"]) == pytest.approx(8.0, abs=0.4)
        tail = await clip.render_clip(ctx, item, 10_000, 99_000, fmt="mp4")       # file is 12 s
        assert float((await streams(ctx, tail.path))["format"]["duration"]) == pytest.approx(2.0, abs=0.3)
        with pytest.raises(ValueError):
            await clip.render_clip(ctx, item, 50_000, 60_000, fmt="mp4")

    async def test_bad_arguments(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        with pytest.raises(ValueError):
            await clip.render_clip(ctx, item, 0, 1_000, fmt="avi")
        with pytest.raises(ValueError):
            await clip.render_clip(ctx, item, 0, 1_000, fmt="gif", preset="huge")
        assert ctx.runner.stats()["completed"] <= 1 and tmp_files(ctx) == []   # at most the probe ran

    async def test_result_is_cached_and_reports_the_same_facts(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        boxes = [CaptionBox("again")]
        first = await clip.render_clip(ctx, item, 1_000, 3_000, fmt="gif", boxes=boxes)
        done = ctx.runner.stats()["completed"]
        second = await clip.render_clip(ctx, item, 1_000, 3_000, fmt="gif", boxes=boxes)
        assert ctx.runner.stats()["completed"] == done
        assert replace(second, poster=None) == replace(first, poster=None) and second.poster == first.poster
        other = await clip.render_clip(ctx, item, 1_000, 3_000, fmt="gif", boxes=[CaptionBox("other")])
        assert other.path != first.path
        assert tmp_files(ctx) == []

    async def test_poster_frame_feeds_the_saved_gallery(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        result = await clip.render_clip(ctx, item, 1_000, 3_000, fmt="mp4", boxes=[CaptionBox("poster")])
        assert result.poster is not None
        with Image.open(result.poster) as image:
            assert image.format == "JPEG" and image.height == result.height
        con = ctx.connect()
        sid = history.save(con, ctx.cfg, kind="clip", title="clip", item_id=item, params={}, data=result.path,
                           mime="video/mp4", thumb=result.poster)
        entry, _ = history.get(con, ctx.cfg, sid)
        con.close()
        assert entry["thumb_path"] is not None

    async def test_identical_concurrent_requests_share_the_runs(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        a, b = await asyncio.gather(clip.render_clip(ctx, item, 1_000, 4_000, fmt="gif"),
                                    clip.render_clip(ctx, item, 1_000, 4_000, fmt="gif"))
        assert a.path == b.path and a.bytes == b.bytes
        # palette, render and poster still run once each; the two callers may both ffprobe (that call has no key)
        assert ctx.runner.stats()["completed"] <= 5
        assert tmp_files(ctx) == []

    async def test_size_loop_shrinks_and_reports_attempts(self, tmp_path, sources, monkeypatch) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        monkeypatch.setitem(PRESETS, "probe", Preset("probe", 10**9, 480, 15))
        reference = await clip.render_clip(ctx, item, 0, 4_000, fmt="gif", preset="probe")
        assert reference.attempts == 1
        monkeypatch.setitem(PRESETS, "tight", Preset("tight", int(reference.bytes * 0.8), 480, 15))
        result = await clip.render_clip(ctx, item, 0, 4_000, fmt="gif", preset="tight")
        assert result.attempts >= 2 and result.width < reference.width
        assert result.over_budget == (result.bytes > int(reference.bytes * 0.8))

    @pytest.mark.parametrize("fmt", ["gif", "webp", "mp4"])
    async def test_a_hopeless_budget_gives_up_after_three_attempts(self, tmp_path, sources, monkeypatch, fmt) -> None:
        ctx, item = make_ctx(tmp_path, sources["h264"])
        monkeypatch.setitem(PRESETS, "tiny", Preset("tiny", 500, 480, 15))
        result = await clip.render_clip(ctx, item, 0, 3_000, fmt=fmt, preset="tiny")
        assert result.attempts == 3 and result.over_budget is True
        assert result.width < 480 and result.fps < 15
        assert result.path.is_file()
        assert tmp_files(ctx) == []

    async def test_cancelling_mid_encode_leaves_nothing_behind(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["big"])
        await probe.facts(ctx, item)
        cancel = asyncio.Event()
        task = asyncio.ensure_future(clip.render_clip(ctx, item, 0, 15_000, fmt="mp4", preset="full", cancel=cancel))
        for _ in range(100):
            await asyncio.sleep(0.05)
            if ffmpeg_children():
                break
        assert ffmpeg_children(), "the encode should be running"
        cancel.set()
        with pytest.raises(Cancelled):
            await task
        assert ffmpeg_children() == []
        assert ctx.runner.stats()["running"] == 0
        assert tmp_files(ctx) == []
        assert not list(ctx.cache.directory.rglob("*.mp4"))

    async def test_cancelling_the_task_leaves_nothing_behind(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["big"])
        await probe.facts(ctx, item)
        task = asyncio.ensure_future(clip.render_clip(ctx, item, 0, 15_000, fmt="gif", preset="full"))
        for _ in range(100):
            await asyncio.sleep(0.05)
            if ffmpeg_children():
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        deadline = time.monotonic() + 5
        while ffmpeg_children() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert ffmpeg_children() == []
        assert tmp_files(ctx) == []

    async def test_timeout_cleans_up(self, tmp_path, sources, monkeypatch) -> None:
        monkeypatch.setitem(settings.BOUNDS, "clip_timeout_s", (0.1, 600))      # the real floor is 10 s
        ctx, item = make_ctx(tmp_path, sources["big"])
        await probe.facts(ctx, item)
        set_setting(ctx, "clip_timeout_s", 0.3)
        with pytest.raises(FFmpegError) as raised:
            await clip.render_clip(ctx, item, 0, 15_000, fmt="mp4", preset="full")
        assert raised.value.returncode == -1
        assert ffmpeg_children() == []
        assert tmp_files(ctx) == []

    async def test_an_encoder_error_cleans_up(self, tmp_path, sources) -> None:
        ctx, item = make_ctx(tmp_path, sources["hdr"])
        await probe.facts(ctx, item)
        con = ctx.connect()
        row = con.execute("SELECT facts FROM probe WHERE item_id = 1").fetchone()
        con.execute("UPDATE probe SET facts = ?", (json.dumps({**json.loads(row[0]), "hdr": "DV5"}),))
        con.close()
        runner = ctx.runner

        async def broken(args, **kwargs):
            raise FFmpegError(1, "boom", [])

        runner.run = broken                      # type: ignore[method-assign]
        with pytest.raises(FFmpegError):
            await clip.render_clip(ctx, item, 0, 2_000, fmt="gif")
        assert tmp_files(ctx) == []


@pytest.mark.parametrize("build", [clip.mp4_cmd, clip.webp_cmd, clip.gif_palette_cmd])
def test_a_placebo_clip_makes_its_own_vulkan_device_before_the_input(build) -> None:
    dev = ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"]
    out = "o.png" if build is clip.gif_palette_cmd else "o.mp4"
    on = build(facts(hdr="DV5"), 0, 3_000, out, **{**COMMON, "dv5_placebo": True})
    assert any(on[i:i + 4] == dev for i in range(len(on))) and on.index("vulkan=vk") < on.index("-i")
    off = build(facts(hdr="DV5"), 0, 3_000, out, **COMMON)
    assert "vulkan=vk" not in off


def test_the_second_gif_pass_makes_the_device_too() -> None:
    cmd = clip.gif_render_cmd(facts(hdr="DV5"), 0, 3_000, "p.png", "o.gif", **{**COMMON, "dv5_placebo": True})
    assert "vulkan=vk" in cmd and cmd.index("vulkan=vk") < cmd.index("-i")
