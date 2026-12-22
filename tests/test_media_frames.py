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
import pytest
from PIL import Image

from plexiac import db, settings
from plexiac.config import Config
from plexiac.media import admission, chains, frames, probe
from plexiac.media.cache import DiskCache
from plexiac.media.context import MediaContext
from plexiac.media.runner import Cancelled, FFmpegError, Runner
from plexiac.models import MediaFacts

pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]

H264 = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
MPEG2_INTERLACED = ["-c:v", "mpeg2video", "-flags", "+ilme+ildct", "-top", "1", "-b:v", "2M"]


def make_source(path: Path, *args: str, size: str = "640x360", seconds: int = 12, rate: int = 25) -> Path:
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}",
           "-t", str(seconds), *args, str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


@pytest.fixture(scope="module")
def sources(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("sources")
    return {
        "h264": make_source(root / "plain.mp4", *H264, "-g", "50"),
        "mpeg2": make_source(root / "old.mpg", *MPEG2_INTERLACED, size="320x240", seconds=14),
        "anamorphic": make_source(root / "wide.mp4", "-vf", "setsar=32/27", *H264, seconds=3),
        "letterbox": make_source(root / "bars.mp4", "-vf", "scale=320:160,setsar=1,pad=320:240:0:40:black", *H264,
                                 "-g", "25", size="320x240", seconds=10),   # several keyframes: a one-keyframe file has no crop
        "longgop": make_source(root / "long.mp4", *H264, "-g", "1500", size="960x540", seconds=60),
        "hdr_tagged": make_source(root / "tagged.mp4", *H264, "-vf", "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc", seconds=3),
    }


class FailingPlaceboRunner(Runner):
    """A runner on a machine where the software Vulkan path does not work."""

    async def run(self, args, **kwargs):
        if any("libplacebo" in a for a in args):
            raise FFmpegError(1, "no Vulkan device", [])
        return await super().run(args, **kwargs)


def make_ctx(tmp_path: Path, source: Path, *, auto_crop: bool = False, runner: Runner | None = None,
             dv5_placebo: bool = False, cap: int = 10**9) -> tuple[MediaContext, int]:
    db_path = tmp_path / "plexiac.db"
    con = db.open_database(db_path)
    con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Films', 'movie')")
    con.execute("INSERT INTO item(id, rating_key, library_id, kind, title, media) VALUES (1, '1', 1, 'movie', 't', ?)",
                (json.dumps({"file": str(source)}),))
    settings.set(con, "auto_crop", auto_crop)
    con.close()
    cfg = Config(data_dir=tmp_path, media_root=source.parent, host="127.0.0.1", port=1)

    def connect() -> sqlite3.Connection:
        return db.connect(db_path)

    ctx = MediaContext(cfg, connect, runner or Runner(workers=3), DiskCache(connect, tmp_path / "cache", cap),
                       lambda row: Path(json.loads(row["media"])["file"]), dv5_placebo=dv5_placebo)
    return ctx, 1


async def facts_of(ctx: MediaContext, item: int):
    return await probe.facts(ctx, item)


def leftovers(ctx: MediaContext) -> list[Path]:
    files = [p for p in ctx.tmp_dir.rglob("*") if p.is_file()] if ctx.tmp_dir.exists() else []
    return files + [p for p in ctx.cache.directory.rglob("*") if p.is_file()]


def pixels(path: Path) -> np.ndarray:
    with Image.open(path) as image:
        return np.asarray(image.convert("RGB"), dtype=np.int16)


def mean_difference(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.abs(a - b).mean())


def reference_frames(source: Path, vf: str, indices: list[int], out_dir: Path) -> dict[int, np.ndarray]:
    """Decode the whole file with the same filters and keep only the frames at `indices` (by frame number)."""
    out_dir.mkdir()
    select = "+".join(f"eq(n,{i})" for i in indices)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-vf", f"{vf},select='{select}'",
                    "-fps_mode", "passthrough", str(out_dir / "%d.png")], check=True, capture_output=True)
    return {index: pixels(out_dir / f"{n}.png") for n, index in enumerate(sorted(indices), start=1)}


# --- stills -----------------------------------------------------------------------------------------------------

async def test_still_has_the_requested_height_and_an_even_width(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["anamorphic"])
    result = await frames.still(ctx, item, 1000, height=151)
    assert result.height == 151
    assert result.width % 2 == 0
    assert result.width == pytest.approx(151 * 640 / 360 * 32 / 27, abs=3)      # square pixels restored
    assert result.path.suffix == ".jpg"
    assert result.approximate_colour is False
    with Image.open(result.path) as image:
        assert image.format == "JPEG"
        assert image.size == (result.width, result.height)


async def test_default_height_comes_from_the_setting_and_never_scales_up(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"])
    assert (await frames.still(ctx, item, 1000)).height == 360          # still_height 720 > the 360 high source
    con = ctx.connect()
    settings.set(con, "still_height", 200)
    con.close()
    assert (await frames.still(ctx, item, 1000)).height == 200


async def test_same_request_twice_runs_ffmpeg_once(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"])
    first = await frames.still(ctx, item, 3000, height=180)
    runs = ctx.runner.stats()["completed"]
    second = await frames.still(ctx, item, 3000, height=180)
    assert second == first
    assert ctx.runner.stats()["completed"] == runs
    await frames.still(ctx, item, 3000, height=181)                          # another height is another render
    assert ctx.runner.stats()["completed"] == runs + 1


async def test_identical_concurrent_requests_share_one_run(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"])
    await facts_of(ctx, item)
    probed = ctx.runner.stats()["completed"]
    a, b = await asyncio.gather(frames.still(ctx, item, 4000, height=180), frames.still(ctx, item, 4000, height=180))
    assert a == b
    assert ctx.runner.stats()["completed"] == probed + 1
    assert [p for p in ctx.tmp_dir.rglob("*") if p.is_file()] == []


async def test_a_replaced_file_never_serves_stale_frames(tmp_path, sources) -> None:
    media = make_source(tmp_path / "m.mp4", *H264, seconds=3, size="320x240")
    ctx, item = make_ctx(tmp_path, media)
    before = await frames.still(ctx, item, 1000)
    make_source(media, *H264, seconds=3, size="320x180")
    after = await frames.still(ctx, item, 1000)
    assert (before.height, after.height) == (240, 180)
    assert before.path != after.path


async def test_black_bars_are_cropped_when_detected(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["letterbox"], auto_crop=True)
    result = await frames.still(ctx, item, 4000)
    assert (result.width, result.height) == (320, 160)


@pytest.mark.parametrize(("name", "t_ms", "tolerance"), [("h264", 5040, 4.0), ("mpeg2", 12_000, 6.0)])
async def test_the_still_is_the_exact_frame(tmp_path, sources, name, t_ms, tolerance) -> None:
    """testsrc2 animates every frame, so the neighbours differ from the right frame by more than the JPEG noise."""
    ctx, item = make_ctx(tmp_path, sources[name])
    f = await facts_of(ctx, item)
    assert f.interlaced is (name == "mpeg2")
    index = round(t_ms * f.fps / 1000)
    still = pixels((await frames.still(ctx, item, t_ms, height=2000)).path)
    refs = reference_frames(sources[name], chains.video_filters(f, height=None, crop=None), [index - 1, index, index + 1],
                            tmp_path / "ref")
    exact = mean_difference(still, refs[index])
    assert exact < tolerance
    assert exact < mean_difference(still, refs[index - 1])
    assert exact < mean_difference(still, refs[index + 1])


async def test_a_time_past_the_end_is_clamped(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"])
    late = await frames.still(ctx, item, 10**9, height=180)
    assert late.path.is_file()
    assert (await frames.still(ctx, item, 10**9 + 5, height=180)).path == late.path        # same clamped moment
    assert (await frames.still(ctx, item, -500, height=180)).path == (await frames.still(ctx, item, 0, height=180)).path


async def test_preview_is_faster_than_accurate_on_a_long_gop_file(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["longgop"])
    await facts_of(ctx, item)
    started = time.monotonic()
    preview = await frames.still(ctx, item, 55_000, height=180, accurate=False)
    preview_s = time.monotonic() - started
    started = time.monotonic()
    accurate = await frames.still(ctx, item, 55_000, height=180)
    accurate_s = time.monotonic() - started
    assert preview.path != accurate.path
    assert preview_s < accurate_s


async def test_cancelled_still_leaves_no_temp_files(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["longgop"])
    await facts_of(ctx, item)
    cancel = asyncio.Event()
    job = asyncio.create_task(frames.still(ctx, item, 59_000, height=180, cancel=cancel))
    deadline = time.monotonic() + 5
    while ctx.runner.stats()["running"] == 0:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.005)
    cancel.set()
    with pytest.raises(Cancelled):
        await job
    assert leftovers(ctx) == []
    assert ctx.cache.usage()["entries"] == 0


async def test_failed_render_leaves_no_temp_files(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"])
    con = ctx.connect()
    settings.set(con, "tonemap", "mobius")
    con.close()
    f = await facts_of(ctx, item)
    con = ctx.connect()
    con.execute("UPDATE probe SET facts = ?", (json.dumps({**f.__dict__, "hdr": "HDR10"}),))   # no colour tags: zscale fails
    con.close()
    with pytest.raises(FFmpegError):
        await frames.still(ctx, item, 1000, height=180)
    assert leftovers(ctx) == []


# --- Dolby Vision profile 5 -------------------------------------------------------------------------------------

def mark_as(ctx: MediaContext, item: int, hdr: str) -> None:
    con = ctx.connect()
    row = con.execute("SELECT facts FROM probe WHERE item_id = ?", (item,)).fetchone()
    con.execute("UPDATE probe SET facts = ? WHERE item_id = ?", (json.dumps({**json.loads(row[0]), "hdr": hdr}), item))
    con.close()


async def test_dv5_falls_back_to_the_plain_chain_and_says_so(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["hdr_tagged"], runner=FailingPlaceboRunner(workers=2), dv5_placebo=True)
    await facts_of(ctx, item)
    mark_as(ctx, item, "DV5")
    result = await frames.still(ctx, item, 1000, height=100)
    assert result.approximate_colour is True
    again = await frames.still(ctx, item, 1000, height=100)                 # the flag survives the cache
    assert again.approximate_colour is True
    assert again.path == result.path


async def test_dv5_without_the_placebo_path_is_marked_approximate(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["hdr_tagged"])
    await facts_of(ctx, item)
    mark_as(ctx, item, "DV5")
    assert (await frames.still(ctx, item, 1000, height=100)).approximate_colour is True


async def test_hdr10_is_tone_mapped_and_not_marked_approximate(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["hdr_tagged"])
    await facts_of(ctx, item)
    mark_as(ctx, item, "HDR10")
    result = await frames.still(ctx, item, 1000, height=100)
    assert result.approximate_colour is False
    assert result.height == 100


# --- strip and step ---------------------------------------------------------------------------------------------

async def test_strip_returns_the_requested_count_of_previews(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"])
    result = await frames.strip(ctx, item, 6000)
    assert len(result) == 9
    assert {r.height for r in result} == {180}
    assert all(r.path.is_file() for r in result)
    assert ctx.cache.usage()["entries"] <= 9


@pytest.fixture
def recorded_times(monkeypatch):
    times: list[int] = []

    async def fake(ctx, plan, t_ms, height, accurate, cancel, hold=None):
        times.append(t_ms)
        assert accurate is False and height == 180
        return frames.FrameResult(Path("x.jpg"), 1, 1)

    monkeypatch.setattr(frames, "_still", fake)
    return times


@pytest.mark.parametrize(("center", "span", "count", "expected"), [
    (6000, 4000, 9, [4000, 4500, 5000, 5500, 6000, 6500, 7000, 7500, 8000]),
    (6000, 4000, 5, [4000, 5000, 6000, 7000, 8000]),
    (500, 4000, 5, [0, 1000, 2000, 3000, 4000]),                          # slides right, spacing kept
    (11_900, 4000, 3, None),                                              # slides left, ends at the last frame
    (6000, 4000, 1, [6000]),
    (6000, 100_000, 3, None),                                             # span larger than the file shrinks to it
])
async def test_strip_times(tmp_path, sources, recorded_times, center, span, count, expected) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"])
    await frames.strip(ctx, item, center, span_ms=span, count=count)
    last = frames._clamp(await facts_of(ctx, item), 10**9)
    assert recorded_times == sorted(recorded_times)
    assert len(recorded_times) == count
    if expected is not None:
        assert recorded_times == expected
    else:
        assert recorded_times[-1] == last
        assert min(recorded_times) >= 0


async def test_strip_needs_a_positive_count(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"])
    with pytest.raises(ValueError):
        await frames.strip(ctx, item, 1000, count=0)


async def test_step_moves_by_whole_frames_and_stays_in_the_file(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"])           # 25 fps: 40 ms a frame
    assert await frames.step(ctx, item, 1000, 1) == 1040
    assert await frames.step(ctx, item, 1000, -2) == 920
    assert await frames.step(ctx, item, 1000, 25) == 2000
    assert await frames.step(ctx, item, 0, -5) == 0
    assert await frames.step(ctx, item, 11_990, 100) == frames._clamp(await facts_of(ctx, item), 10**9)


async def test_stepping_one_frame_at_a_time_never_skips_a_frame(tmp_path, sources) -> None:
    """At 23.976 fps a frame is not a whole number of milliseconds; rounding up would skip frames."""
    ctx, item = make_ctx(tmp_path, sources["h264"])
    f = replace(await facts_of(ctx, item), fps=24000 / 1001)
    con = ctx.connect()
    con.execute("UPDATE probe SET facts = ?", (json.dumps(f.__dict__),))
    con.close()
    t = 0
    for expected in range(1, 30):
        t = await frames.step(ctx, item, t, 1)
        first_frame_at_or_after = -(-t * 24 // 1001)                              # ceil(t * fps / 1000)
        assert first_frame_at_or_after == expected


# --- review fixes: dolby vision last resort, single flight, pins ------------------------------------------------

class FailingToneMapRunner(Runner):
    """A source whose transfer is not signalled: the plain tone-map chain (zscale) cannot work."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.attempts: list[str] = []

    async def run(self, args, **kwargs):
        if any("libplacebo" in a for a in args):
            self.attempts.append("placebo")
            raise FFmpegError(1, "no Vulkan device", [])
        if any("zscale" in a for a in args):
            self.attempts.append("plain")
            raise FFmpegError(1, "no path between colorspaces", [])
        self.attempts.append("none")
        return await super().run(args, **kwargs)


def test_dv5_attempt_ladder() -> None:
    assert chains.render_modes("DV5", True) == ["placebo", "none"]
    assert chains.render_modes("DV5", False) == ["none"]
    assert chains.render_modes("HDR10", True) == ["plain"]
    assert chains.render_modes("SDR", False) == ["plain"]


def test_no_tonemap_leaves_the_tone_map_out_of_the_command() -> None:
    f = MediaFacts(path="/m/a.mkv", duration_ms=60000, width=1920, height=1080, fps=24.0, codec="hevc",
                   interlaced=False, sar=1.0, hdr="DV5", fingerprint="fp")
    plain = chains.still_cmd(f, 1000, "o.jpg", height=360, crop=None)
    bare = chains.still_cmd(f, 1000, "o.jpg", height=360, crop=None, no_tonemap=True)
    assert "zscale=t=linear" in plain[plain.index("-vf") + 1]
    assert "zscale=t=linear" not in bare[bare.index("-vf") + 1] and "tonemap" not in bare[bare.index("-vf") + 1]


async def test_dv5_with_an_unsignalled_transfer_ends_with_no_tone_mapping_and_says_so(tmp_path, sources) -> None:
    runner = FailingToneMapRunner(workers=2)
    ctx, item = make_ctx(tmp_path, sources["h264"], runner=runner, dv5_placebo=True)
    await facts_of(ctx, item)
    mark_as(ctx, item, "DV5")
    result = await frames.still(ctx, item, 1000, height=100)
    assert result.approximate_colour is True and result.path.is_file()
    assert runner.attempts == ["placebo", "none"]


async def test_concurrent_identical_stills_each_get_the_same_file(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"])
    results = await asyncio.gather(*(frames.still(ctx, item, 2000, height=100) for _ in range(4)))
    assert len({r.path for r in results}) == 1 and results[0].path.is_file()
    assert [p for p in ctx.tmp_dir.rglob("*") if p.is_file()] == []


async def test_a_pinned_still_survives_a_tight_cap_until_released(tmp_path, sources) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"], cap=1)           # every put wants to evict everything else
    hold = ctx.cache.holder()
    first = await frames.still(ctx, item, 1000, height=100, hold=hold)
    await frames.still(ctx, item, 3000, height=100)                  # a second render evicts what it may
    assert first.path.is_file()                                      # but not the pinned one
    hold.release()
    await frames.still(ctx, item, 5000, height=100)
    assert not first.path.is_file()


class CountingRunner(Runner):
    """Records every FFmpeg start of a render with the real FFmpeg behind it."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started: list[list[str]] = []

    async def run(self, args, **kwargs):
        self.started.append(args)
        return await super().run(args, **kwargs)


async def test_dv5_without_a_signalled_transfer_is_rendered_by_one_job_not_two(tmp_path, sources) -> None:
    """Profile 5 never signals a usable transfer, so the zscale chain fails after a full decode on every still
    (measured on real files: "no path between colorspaces"); the doomed first attempt doubled the time and the
    queue load of every Dolby Vision still and could by itself exhaust the timeout."""
    runner = CountingRunner(workers=2)
    ctx, item = make_ctx(tmp_path, sources["h264"], runner=runner)
    await facts_of(ctx, item)
    mark_as(ctx, item, "DV5")
    runner.started.clear()
    result = await frames.still(ctx, item, 1000, height=100)
    assert result.approximate_colour is True and result.path.is_file()
    assert len([a for a in runner.started if "-frames:v" in a]) == 1
    assert not any("zscale" in " ".join(a) for a in runner.started)


async def test_a_failed_selftest_leaves_every_request_on_the_plain_path_with_one_start_each(tmp_path, sources) -> None:
    """The start-up self-test fails (no Vulkan device): the context keeps dv5_placebo False, and every Dolby Vision
    still after it is one FFmpeg start with no device options, no libplacebo and no second self-test."""
    import types

    from plexiac.web import media_wiring
    class WritesFrame(CountingRunner):
        async def probe_json(self, args, **kwargs):
            return {"streams": [{"codec_type": "video", "codec_name": "hevc", "width": 640, "height": 360,
                                 "avg_frame_rate": "25/1", "color_transfer": "smpte2084",
                                 "side_data_list": [{"dv_profile": 5}]}], "format": {"duration": "12"}}

        async def run(self, args, **kwargs):               # no FFmpeg: the command is what is under test
            if "-frames:v" in args:
                self.started.append(args)
                Image.new("RGB", (178, 100)).save(args[-1], "JPEG")
                return b""
            return await super().run(args, **kwargs)

    runner = WritesFrame(workers=2)
    ctx, item = make_ctx(tmp_path, sources["h264"], runner=runner)
    app = types.SimpleNamespace(state=types.SimpleNamespace(media=ctx))
    await media_wiring._probe_vulkan(app, FailingPlaceboRunner(workers=1))
    assert app.state.media.dv5_placebo is False and app.state.media is ctx
    assert (await facts_of(ctx, item)).hdr == "DV5"
    runner.started.clear()
    for t_ms in (1000, 2000, 3000):
        assert (await frames.still(ctx, item, t_ms, height=100)).approximate_colour is True
    assert len(runner.started) == 3
    flat = [" ".join(a) for a in runner.started]
    assert not any("-init_hw_device" in a or "libplacebo" in a or "lavfi" in a for a in flat)


class WeighingRunner(Runner):
    """Records the memory weight and the arguments of every start."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen: list[tuple[int, list[str]]] = []

    async def run(self, args, *, weight_mb, **kwargs):
        self.seen.append((weight_mb, args))
        return await super().run(args, weight_mb=weight_mb, **kwargs)


async def test_a_probe_that_reports_no_frame_size_is_planned_as_the_largest_class(tmp_path, sources) -> None:
    """Width or height 0 used to be estimated at the smallest size with every decoder thread."""
    runner = WeighingRunner(workers=2)
    ctx, item = make_ctx(tmp_path, sources["h264"], runner=runner)
    await facts_of(ctx, item)
    largest = replace(await facts_of(ctx, item), width=3840, height=2160, codec="hevc")      # 2160p, 10-bit
    con = ctx.connect()
    row = con.execute("SELECT facts FROM probe WHERE item_id = ?", (item,)).fetchone()
    con.execute("UPDATE probe SET facts = ? WHERE item_id = ?",
                (json.dumps({**json.loads(row[0]), "width": 0, "height": 0}), item))
    con.close()
    await frames.still(ctx, item, 1000, height=100)
    weight, args = runner.seen[-1]
    assert weight == admission.estimate_mb(largest, kind="still", threads=admission.BIG_FRAME_THREADS)
    assert args[args.index("-threads") + 1] == str(admission.BIG_FRAME_THREADS)
