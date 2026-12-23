"""Pictures and clips near the end of a title stored as MPEG-TS.

A transport stream has no seek index, so an input seek aimed at its tail can land after the last keyframe: FFmpeg then
decodes nothing and still exits 0. The interlaced MPEG-2 file is built with the container gate's own command.
"""
from __future__ import annotations

import importlib.util
import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from plexiac.media import clip, frames
from plexiac.media.runner import FFmpegError, Runner
from plexiac.web import api_media
from test_media_frames import facts_of, make_ctx

pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _fixture_commands(out: Path) -> dict[str, list[str]]:
    spec = importlib.util.spec_from_file_location("build_ci_fixtures", SCRIPTS / "build_ci_fixtures.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["build_ci_fixtures"] = mod
    spec.loader.exec_module(mod)
    return mod.commands(out, out / "x.srt", out / "x.ass")


@pytest.fixture(scope="module")
def ts_sources(tmp_path_factory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("ts")
    subprocess.run(_fixture_commands(root)["interlaced_mpeg2.ts"], check=True, capture_output=True)
    long_h264 = root / "long_h264.ts"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                    "-t", "30", "-c:v", "libx264", "-preset", "ultrafast", "-g", "250", "-sc_threshold", "0",
                    "-pix_fmt", "yuv420p", "-f", "mpegts", str(long_h264)], check=True, capture_output=True)
    sparse = root / "sparse_h264.ts"       # a keyframe every 25 s: the run-in cannot reach back to one from the last seconds
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
                    "-t", "40", "-c:v", "libx264", "-preset", "ultrafast", "-g", "625", "-sc_threshold", "0",
                    "-pix_fmt", "yuv420p", "-f", "mpegts", str(sparse)], check=True, capture_output=True)
    return {"mpeg2": root / "interlaced_mpeg2.ts", "h264": long_h264, "sparse": sparse}


@pytest.mark.parametrize("accurate", [False, True])
@pytest.mark.parametrize("delta", [None, 2954, 2984])
async def test_a_picture_near_the_end_of_an_interlaced_transport_stream(tmp_path, ts_sources, accurate, delta) -> None:
    ctx, item = make_ctx(tmp_path, ts_sources["mpeg2"])
    duration = (await facts_of(ctx, item)).duration_ms
    t = duration - 1 if delta is None else delta
    assert t < duration
    result = await frames.still(ctx, item, t, accurate=accurate)
    assert result.height > 0


@pytest.mark.parametrize("accurate", [False, True])
@pytest.mark.parametrize("t", [5_000, 27_000, 29_000, 29_900])
async def test_a_picture_in_the_tail_of_an_h264_transport_stream(tmp_path, ts_sources, accurate, t) -> None:
    ctx, item = make_ctx(tmp_path, ts_sources["h264"])
    assert (await frames.still(ctx, item, t, accurate=accurate)).height > 0


@pytest.mark.parametrize("accurate", [False, True])
async def test_a_keyframe_further_back_than_the_first_window_is_found(tmp_path, ts_sources, accurate) -> None:
    ctx, item = make_ctx(tmp_path, ts_sources["sparse"])
    assert (await frames.still(ctx, item, 39_900, accurate=accurate)).height > 0


async def test_the_last_strip_panel_of_a_transport_stream_is_a_picture(tmp_path, ts_sources) -> None:
    ctx, item = make_ctx(tmp_path, ts_sources["h264"])
    f = await facts_of(ctx, item)
    times = frames.strip_times(f, f.duration_ms, 20_000, 5)
    assert (await frames.still(ctx, item, times[-1], accurate=False)).height > 0


@pytest.mark.parametrize("fmt", ["mp4", "gif"])
async def test_a_clip_that_starts_in_the_tail_has_pictures(tmp_path, ts_sources, fmt) -> None:
    ctx, item = make_ctx(tmp_path, ts_sources["h264"])
    result = await clip.render_clip(ctx, item, 28_000, 29_800, fmt=fmt)
    out = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                          "stream=nb_read_frames", "-of", "csv=p=0", str(result.path)], check=True,
                         capture_output=True, text=True).stdout
    assert int(out.strip().rstrip(",")) > 10


async def test_the_route_answers_a_picture_at_the_end_of_a_transport_stream(tmp_path, ts_sources) -> None:
    from plexiac.config import Config
    from plexiac.web.app import create_app
    from test_web_api import FakeCrawler, FakeSearcher
    from test_web_media import _add
    media = ts_sources["mpeg2"].parent
    app = create_app(Config(tmp_path / "data", media, "127.0.0.1", 0), crawler=FakeCrawler(),
                     searcher_factory=lambda con: FakeSearcher([]))
    async with app.router.lifespan_context(app):
        item = _add(app.state.con, "Ts", str(ts_sources["mpeg2"]), duration_ms=3003)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=120) as client:
            for accurate in ("false", "true"):
                r = await client.get("/api/frame", params={"item": item, "t": 2984, "accurate": accurate})
                assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"


async def test_an_empty_render_is_not_called_an_unreadable_file(tmp_path, ts_sources, monkeypatch, caplog) -> None:
    """FFmpeg that exits 0 and writes nothing, even from the start of the file, is reported as it is."""
    class Silent(Runner):
        async def run(self, args, **kwargs):
            return b""
    ctx, item = make_ctx(tmp_path, ts_sources["mpeg2"], runner=Silent(workers=1))
    with caplog.at_level("WARNING"), pytest.raises(FFmpegError) as caught:
        await frames.still(ctx, item, 1000, accurate=False)
    assert caught.value.returncode == 0
    body = json.loads(api_media._translate(caught.value).body)
    assert body["code"] == "no_picture"
    assert any("no picture" in r.getMessage() for r in caplog.records)
    assert str(ts_sources["mpeg2"]) not in caplog.text


async def test_an_empty_render_of_another_container_is_not_repeated_from_the_start(tmp_path) -> None:
    """Only a transport stream has a seek that can miss. A damaged file of another kind fails after one run, instead of
    being read through a second time."""
    runs: list[list[str]] = []

    class Silent(Runner):
        async def run(self, args, **kwargs):
            runs.append(args)
            return b""
    source = tmp_path / "a.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
                    "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)], check=True, capture_output=True)
    ctx, item = make_ctx(tmp_path, source, runner=Silent(workers=1))
    with pytest.raises(FFmpegError) as caught:
        await frames.still(ctx, item, 1000)
    assert caught.value.returncode == 0
    assert len(runs) == 1


async def test_a_preview_away_from_the_tail_keeps_the_quick_seek(tmp_path, ts_sources) -> None:
    """The run-in decodes up to ten seconds, far too slow for scrubbing a large picture: a preview pays it only when the
    quick seek found no keyframe."""
    runs: list[list[str]] = []

    class Recording(Runner):
        async def run(self, args, **kwargs):
            runs.append(args)
            return await super().run(args, **kwargs)
    ctx, item = make_ctx(tmp_path, ts_sources["h264"], runner=Recording(workers=1))
    await frames.still(ctx, item, 15_000, accurate=False)
    assert len(runs) == 1 and runs[0][:3] == ["-noaccurate_seek", "-ss", "15.000"]
    runs.clear()
    await frames.still(ctx, item, 29_000, accurate=False)
    assert len(runs) == 2 and runs[1][:3] == ["-ss", "9.000", "-copyts"]    # empty, then a keyframe back from the last


# --- exactness: a recording has sound, and FFmpeg's clock after a seek into it cannot be relied on -------------------

SIZE = (64, 36)


def _grey_frames(path: Path, vf: str = "") -> list[bytes]:
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-an", "-vf", f"{vf}scale=64:36,format=gray",
                          "-fps_mode", "passthrough", "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
    n = SIZE[0] * SIZE[1]
    return [raw[i:i + n] for i in range(0, len(raw), n)]


def _nearest(frame: bytes, frames_: list[bytes]) -> int:
    return min(range(len(frames_)), key=lambda i: sum(abs(a - b) for a, b in zip(frame, frames_[i], strict=True)))


def _video_delay(path: Path) -> float:
    """Seconds the picture starts after the file does."""
    out = json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                     "stream=start_time:format=start_time", "-of", "json", str(path)],
                                    check=True, capture_output=True).stdout)
    return float(out["streams"][0]["start_time"]) - float(out["format"]["start_time"])


def _wanted(t_ms: int, delay: float, fps: float) -> int:
    """The first picture at or after `t_ms` of the file."""
    return max(0, math.ceil((t_ms / 1000 - delay) * fps - 1e-3))


@pytest.fixture(scope="module")
def recordings(tmp_path_factory) -> dict[str, tuple[Path, list[bytes]]]:
    root = tmp_path_factory.mktemp("rec")
    sound = ["-f", "lavfi", "-i", "sine=frequency=440"]
    h264 = root / "h264.ts"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30000/1001",
                    *sound, "-t", "20", "-c:v", "libx264", "-preset", "veryfast", "-g", "60", "-bf", "3", "-pix_fmt",
                    "yuv420p", "-c:a", "aac", "-f", "mpegts", str(h264)], check=True, capture_output=True)
    mpeg2 = root / "mpeg2.ts"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=720x480:rate=60000/1001",
                    *sound, "-t", "20", "-vf", "interlace=scan=tff,format=yuv420p", "-c:v", "mpeg2video", "-flags",
                    "+ildct+ilme", "-b:v", "6M", "-g", "15", "-bf", "2", "-c:a", "mp2", "-f", "mpegts", str(mpeg2)],
                   check=True, capture_output=True)
    return {"h264": (h264, _grey_frames(h264), _video_delay(h264)),
            "mpeg2": (mpeg2, _grey_frames(mpeg2, "bwdif=mode=send_frame,"), _video_delay(mpeg2))}


@pytest.mark.parametrize("name", ["h264", "mpeg2"])
@pytest.mark.parametrize("t", [0, 5_000, 10_483, 19_900])
async def test_an_accurate_still_of_a_recording_is_the_frame_asked_for(tmp_path, recordings, name, t) -> None:
    source, decoded, delay = recordings[name]
    ctx, item = make_ctx(tmp_path, source)
    result = await frames.still(ctx, item, t)
    got = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(result.path), "-vf", "scale=64:36,format=gray",
                          "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
    assert _nearest(got, decoded) == _wanted(t, delay, 30000 / 1001)


async def test_a_clip_of_a_recording_starts_at_the_frame_asked_for_and_keeps_its_sound(tmp_path, recordings) -> None:
    source, decoded, delay = recordings["h264"]
    ctx, item = make_ctx(tmp_path, source)
    result = await clip.render_clip(ctx, item, 10_483, 12_483, fmt="mp4", preset="full", sound=True)
    first = _wanted(10_483, delay, 30000 / 1001)
    assert _nearest(_grey_frames(result.path)[0], decoded) in (first, first + 1)    # 24 pictures a second from 29.97
    out = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time,duration",
                                     "-of", "json", str(result.path)], check=True, capture_output=True).stdout)
    for stream in out["streams"]:
        assert float(stream["start_time"]) < 0.1 and float(stream["duration"]) == pytest.approx(2.0, abs=0.1)


@pytest.mark.parametrize("fmt", ["mp4", "webp", "gif"])
async def test_a_clip_from_the_tail_of_a_sparse_keyframe_stream_has_pictures(tmp_path, ts_sources, fmt) -> None:
    ctx, item = make_ctx(tmp_path, ts_sources["sparse"])
    result = await clip.render_clip(ctx, item, 37_000, 39_000, fmt=fmt)
    assert result.path.stat().st_size > 2_000


async def test_an_empty_clip_is_an_error_and_is_not_cached(tmp_path, ts_sources) -> None:
    class Empty(Runner):
        async def run(self, args, **kwargs):
            if args[-1].endswith(".jpg"):               # the poster: not what is under test
                return b""
            Path(args[-1]).write_bytes(b"a container with no picture")
            return b"frame=0\nprogress=end\n"
    ctx, item = make_ctx(tmp_path, ts_sources["h264"], runner=Empty(workers=1))
    with pytest.raises(FFmpegError) as caught:
        await clip.render_clip(ctx, item, 1000, 2000, fmt="mp4")
    assert caught.value.returncode == 0
    con = ctx.connect()
    assert con.execute("SELECT count(*) FROM cache_entry WHERE kind = 'clip'").fetchone()[0] == 0
    con.close()


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, capture_output=True)


def _clip_ts(out: Path, *extra: str, seconds: int = 10, video: str = "testsrc2=size=320x180:rate=25",
             codec: tuple[str, ...] = ("-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-pix_fmt", "yuv420p")) -> Path:
    _ff("-f", "lavfi", "-i", video, "-f", "lavfi", "-i", "sine", "-t", str(seconds), *codec, "-c:a", "aac", *extra,
        "-f", "mpegts", str(out))
    return out


def _picture(path: Path) -> bytes:
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vf", "scale=64:36,format=gray",
                           "-frames:v", "1", "-f", "rawvideo", "-"], check=True, capture_output=True).stdout


@pytest.fixture(scope="module")
def late_picture(tmp_path_factory) -> tuple[Path, list[bytes], float]:
    """Sound from the start, the picture a second later."""
    path = tmp_path_factory.mktemp("late") / "late.ts"
    _ff("-itsoffset", "1", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine", "-t", "12",
        "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-f", "mpegts", str(path))
    return path, _grey_frames(path), _video_delay(path)


@pytest.mark.parametrize("t", [500, 5_000, 8_200, None])
async def test_a_picture_that_starts_after_the_sound_is_timed_from_the_start_of_the_file(tmp_path, late_picture, t) -> None:
    source, decoded, delay = late_picture
    assert delay > 0.9
    ctx, item = make_ctx(tmp_path, source)
    duration = (await facts_of(ctx, item)).duration_ms
    t = duration - 1 if t is None else t
    wanted = min(_wanted(min(t, duration - 81), delay, 25), len(decoded) - 1)
    exact = await frames.still(ctx, item, t)
    assert _nearest(_picture(exact.path), decoded) == wanted
    preview = await frames.still(ctx, item, t, accurate=False)
    assert abs(_nearest(_picture(preview.path), decoded) - wanted) <= 50            # the nearest keyframe


async def test_a_clip_of_a_picture_that_starts_late_is_timed_the_same_way(tmp_path, late_picture) -> None:
    source, decoded, delay = late_picture
    ctx, item = make_ctx(tmp_path, source)
    result = await clip.render_clip(ctx, item, 5_000, 6_000, fmt="mp4", preset="full")
    first = _wanted(5_000, delay, 25)
    assert _nearest(_grey_frames(result.path)[0], decoded) in (first, first + 1)


@pytest.fixture(scope="module")
def spliced(tmp_path_factory) -> dict[str, Path]:
    """Two recordings joined byte for byte: the clock leaps forward, or back, at the join."""
    root = tmp_path_factory.mktemp("spliced")
    early = _clip_ts(root / "a.ts")
    later = _clip_ts(root / "b.ts", "-output_ts_offset", "1000", video="testsrc=size=320x180:rate=25")
    jump, back = root / "jump.ts", root / "back.ts"
    jump.write_bytes(early.read_bytes() + later.read_bytes())
    back.write_bytes(later.read_bytes() + early.read_bytes())
    return {"a": early, "jump": jump, "back": back}


@pytest.mark.parametrize("name,t", [("jump", 15_000), ("jump", 500_000), ("back", 15_000), ("back", 500_000)])
async def test_a_stream_whose_clock_jumps_still_gives_a_picture(tmp_path, spliced, name, t) -> None:
    ctx, item = make_ctx(tmp_path, spliced[name])
    assert (await frames.still(ctx, item, t)).height > 0
    runs: list[list[str]] = []
    real = ctx.runner.run

    async def record(args, **kwargs):
        runs.append(args)
        return await real(args, **kwargs)
    ctx.runner.run = record
    assert (await frames.still(ctx, item, t + 40)).height > 0
    assert all("-copyts" not in args for args in runs)          # the file's clock cannot be addressed


async def test_the_keyframe_lookup_reads_a_bounded_number_of_packets(tmp_path, spliced) -> None:
    asked: list[list[str]] = []

    class Recording(Runner):
        async def probe_json(self, args, **kwargs):
            asked.append(args)
            data = await super().probe_json(args, **kwargs)
            assert len(data.get("packets", [])) < 20_000
            return data
    ctx, item = make_ctx(tmp_path, spliced["jump"], runner=Recording(workers=1))
    await frames.still(ctx, item, 500_000)
    intervals = [a[a.index("-read_intervals") + 1] for a in asked if "-read_intervals" in a]
    assert intervals and all("%+#" in i for i in intervals)


async def test_an_intra_refresh_stream_is_decoded_from_a_full_period_back(tmp_path) -> None:
    source = tmp_path / "ir.ts"
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-t", "20", "-c:v", "libx264", "-preset", "ultrafast",
        "-x264-params", "intra-refresh=1:keyint=75:min-keyint=75", "-pix_fmt", "yuv420p", "-f", "mpegts", str(source))
    decoded = _grey_frames(source)
    ctx, item = make_ctx(tmp_path, source)
    result = await frames.still(ctx, item, 12_050)
    assert _nearest(_picture(result.path), decoded) == _wanted(12_050, 0.0, 25)


async def test_an_interlaced_mpeg2_stream_keeps_its_ten_second_run_in(tmp_path, ts_sources, recordings) -> None:
    source, _, _ = recordings["mpeg2"]
    runs: list[list[str]] = []

    class Recording(Runner):
        async def run(self, args, **kwargs):
            runs.append(args)
            return await super().run(args, **kwargs)
    ctx, item = make_ctx(tmp_path, source, runner=Recording(workers=1))
    await frames.still(ctx, item, 15_000)
    assert float(runs[0][runs[0].index("-ss") + 1]) <= 5.0


async def test_a_transport_stream_whose_video_has_no_start_time_still_renders(tmp_path, ts_sources) -> None:
    class NoStart(Runner):
        async def probe_json(self, args, **kwargs):
            data = await super().probe_json(args, **kwargs)
            for stream in data.get("streams", []):
                stream.pop("start_time", None)
            return data
    ctx, item = make_ctx(tmp_path, ts_sources["h264"], runner=NoStart(workers=1))
    assert (await frames.still(ctx, item, 15_000)).height > 0


def _count(args: list[str]) -> int:
    return int(args[args.index("-read_intervals") + 1].split("%+#")[1])


async def test_the_lookup_reads_about_the_window_it_searches(tmp_path, ts_sources) -> None:
    counts: list[int] = []

    class Recording(Runner):
        async def probe_json(self, args, **kwargs):
            if "-read_intervals" in args:
                counts.append(_count(args))
            return await super().probe_json(args, **kwargs)
    ctx, item = make_ctx(tmp_path, ts_sources["h264"], runner=Recording(workers=1))
    await frames.still(ctx, item, 29_000)
    for count, window in zip(counts, (4, 20, 80), strict=False):
        assert count <= (window + 2) * 25 + 16          # 25 pictures a second


async def test_a_stream_of_two_packets_a_picture_is_read_again_not_called_a_jumping_clock(tmp_path, ts_sources) -> None:
    """Field-coded pictures come as two packets each, so a count sized by pictures covers half the window."""
    counts: list[int] = []
    runs: list[list[str]] = []

    class Fields(Runner):
        async def probe_json(self, args, **kwargs):
            if "-read_intervals" not in args:
                return await super().probe_json(args, **kwargs)
            counts.append(_count(args))
            low = float(args[args.index("-read_intervals") + 1].split("%")[0] or 1.4)
            times = [(low + n / 50, n % 50 == 0) for n in range(counts[-1])]
            return {"packets": [{"pts_time": f"{at:.6f}", "dts_time": f"{at:.6f}", "flags": "K__" if key else "___"}
                                for at, key in times]}

        async def run(self, args, **kwargs):
            runs.append(args)
            return await super().run(args, **kwargs)
    ctx, item = make_ctx(tmp_path, ts_sources["h264"], runner=Fields(workers=1))
    await frames.still(ctx, item, 15_000)
    assert "-copyts" in runs[0]
    assert len(counts) <= 3


@pytest.fixture(scope="module")
def very_late_picture(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("verylate") / "late.ts"
    _ff("-itsoffset", "4.7", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine", "-t", "20",
        "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-f", "mpegts", str(path))
    return path


async def test_a_moment_before_a_late_picture_starts_is_not_a_jumping_clock(tmp_path, very_late_picture, caplog) -> None:
    runs: list[list[str]] = []

    class Recording(Runner):
        async def run(self, args, **kwargs):
            runs.append(args)
            return await super().run(args, **kwargs)
    ctx, item = make_ctx(tmp_path, very_late_picture, runner=Recording(workers=1))
    decoded = _grey_frames(very_late_picture)
    with caplog.at_level("WARNING"):
        result = await frames.still(ctx, item, 4_400)
    assert "-copyts" in runs[0] and "timestamps" not in caplog.text
    assert _nearest(_picture(result.path), decoded) == 0


@pytest.mark.parametrize("t", [29_000, 29_900])
async def test_a_quick_seek_that_fails_for_want_of_a_frame_takes_the_exact_seek(tmp_path, ts_sources, t) -> None:
    """FFmpeg 7.1 (the image's) does not exit 0 when a seek decodes nothing: the encoder gets no packet and it fails."""
    class Strict(Runner):
        async def run(self, args, **kwargs):
            out = await super().run(args, **kwargs)
            if args[-1].endswith(".jpg") and not Path(args[-1]).is_file():
                raise FFmpegError(234, "Nothing was written into output file, because at least one of its streams received "
                                       "no packets.", [])
            return out
    ctx, item = make_ctx(tmp_path, ts_sources["h264"], runner=Strict(workers=1))
    assert (await frames.still(ctx, item, t, accurate=False)).height > 0


async def test_a_transport_stream_with_no_frame_at_all_is_still_answered_no_picture(tmp_path, ts_sources) -> None:
    class Empty(Runner):
        async def run(self, args, **kwargs):
            if args[-1].endswith(".jpg"):
                raise FFmpegError(234, "at least one of its streams received no packets.", [])
            return await super().run(args, **kwargs)
    ctx, item = make_ctx(tmp_path, ts_sources["h264"], runner=Empty(workers=1))
    with pytest.raises(FFmpegError) as raised:
        await frames.still(ctx, item, 29_000, accurate=False)
    assert raised.value.returncode == 0          # the route's "no_picture", not "source_unreadable"
