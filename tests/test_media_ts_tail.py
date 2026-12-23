"""Pictures and clips near the end of a title stored as MPEG-TS.

A transport stream has no seek index, so an input seek aimed at its tail can land after the last keyframe: FFmpeg then
decodes nothing and still exits 0. The interlaced MPEG-2 file is built with the container gate's own command.
"""
from __future__ import annotations

import importlib.util
import json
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
async def test_a_keyframe_further_back_than_the_run_in_is_found_by_reading_from_the_start(tmp_path, ts_sources, accurate) -> None:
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
    assert len(runs) == 2 and runs[1][:2] == ["-ss", "19.000"]       # the empty quick seek, then the run-in
