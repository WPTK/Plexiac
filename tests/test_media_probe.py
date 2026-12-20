from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from dataclasses import asdict
from pathlib import Path

import pytest

from plexiac import db, settings
from plexiac.config import Config
from plexiac.media import probe
from plexiac.media.cache import DiskCache
from plexiac.media.context import MediaContext
from plexiac.media.runner import FFmpegError, Runner
from plexiac.models import MediaFacts

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
needs_ffmpeg = [pytest.mark.ffmpeg, pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg is not installed")]


def encoders() -> str:
    return subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout if HAVE_FFMPEG else ""


def make_source(path: Path, *args: str, size: str = "320x240", seconds: int = 10, rate: int = 25) -> Path:
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}",
           "-t", str(seconds), *args, str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


H264 = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]


@pytest.fixture
def con(tmp_path: Path):
    c = db.open_database(tmp_path / "plexiac.db")
    c.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Films', 'movie')")
    yield c
    c.close()


def add_item(con: sqlite3.Connection, path: Path | None, item_id: int = 1) -> int:
    media = json.dumps({"file": str(path)} if path else {})
    con.execute("INSERT INTO item(id, rating_key, library_id, kind, title, duration_ms, media) VALUES (?, ?, 1, 'movie', 't', 1234, ?)",
                (item_id, str(item_id), media))
    return item_id


def resolve(row: sqlite3.Row) -> Path | None:
    file = json.loads(row["media"]).get("file")
    return Path(file) if file else None


def ctx_of(con: sqlite3.Connection, runner: Runner) -> MediaContext:
    """A context on the same database file as `con`."""
    db_path = Path(con.execute("PRAGMA database_list").fetchone()["file"])
    cfg = Config(data_dir=db_path.parent, media_root=db_path.parent, host="127.0.0.1", port=1, plex_url=None,
                 plex_token=None)

    def connect() -> sqlite3.Connection:
        return db.connect(db_path)

    return MediaContext(cfg, connect, runner, DiskCache(connect, db_path.parent / "cache", 10**9), resolve)


@pytest.fixture
def runner() -> Runner:
    return Runner(workers=3)


# --- pure parsing -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("transfer", "dv", "expected"), [
    (None, None, "SDR"),
    ("bt709", None, "SDR"),
    ("smpte2084", None, "HDR10"),
    ("arib-std-b67", None, "HLG"),
    ("smpte2084", {"dv_profile": 5}, "DV5"),
    (None, {"dv_profile": 5, "dv_bl_signal_compatibility_id": 0}, "DV5"),
    ("smpte2084", {"dv_profile": 8, "dv_bl_signal_compatibility_id": 1}, "DV-HDR10"),
    ("arib-std-b67", {"dv_profile": 8, "dv_bl_signal_compatibility_id": 4}, "DV-HLG"),
    ("bt709", {"dv_profile": 8, "dv_bl_signal_compatibility_id": 2}, "DV-SDR"),
    (None, {"dv_profile": 8, "dv_bl_signal_compatibility_id": 1}, "DV-HDR10"),     # no transfer tag: use the id
    (None, {"dv_profile": 8, "dv_bl_signal_compatibility_id": 4}, "DV-HLG"),
    (None, {"dv_profile": 7, "dv_bl_signal_compatibility_id": 6}, "DV-HDR10"),
    (None, {"dv_profile": 8}, "DV-SDR"),
])
def test_classify_hdr(transfer, dv, expected) -> None:
    assert probe.classify_hdr(transfer, dv) == expected


def ffprobe_doc(**video) -> dict:
    stream = {"codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160,
              "avg_frame_rate": "24000/1001", "sample_aspect_ratio": "1:1", **video}
    return {"streams": [{"codec_type": "audio"}, stream], "format": {"duration": "7265.250000"}}


def test_facts_from_ffprobe_reads_dolby_vision_side_data() -> None:
    doc = ffprobe_doc(color_transfer="smpte2084", side_data_list=[
        {"side_data_type": "DOVI configuration record", "dv_profile": 8, "dv_bl_signal_compatibility_id": 1}])
    f = probe.facts_from_ffprobe(doc, path="/m/a.mkv", fingerprint="fp")
    assert (f.hdr, f.codec, f.width, f.height, f.duration_ms) == ("DV-HDR10", "hevc", 3840, 2160, 7_265_250)
    assert f.fps == pytest.approx(23.976, abs=1e-3)


@pytest.mark.parametrize(("order", "expected"), [("tt", True), ("bb", True), ("tb", True), ("bt", True),
                                                 ("progressive", False), ("unknown", False), (None, False)])
def test_interlaced_field_orders(order, expected) -> None:
    f = probe.facts_from_ffprobe(ffprobe_doc(field_order=order), path="p", fingerprint="f")
    assert f.interlaced is expected


@pytest.mark.parametrize(("sar", "expected"), [("32:27", 32 / 27), ("1:1", 1.0), ("0:1", 1.0), ("N/A", 1.0), (None, 1.0)])
def test_sample_aspect_ratio(sar, expected) -> None:
    f = probe.facts_from_ffprobe(ffprobe_doc(sample_aspect_ratio=sar), path="p", fingerprint="f")
    assert f.sar == pytest.approx(expected)


def test_cover_art_is_not_the_video_stream() -> None:
    doc = ffprobe_doc()
    doc["streams"].insert(0, {"codec_type": "video", "codec_name": "mjpeg", "width": 600, "height": 600,
                              "disposition": {"attached_pic": 1}})
    assert probe.facts_from_ffprobe(doc, path="p", fingerprint="f").codec == "hevc"


def test_a_file_without_video_is_refused() -> None:
    with pytest.raises(ValueError):
        probe.facts_from_ffprobe({"streams": [{"codec_type": "audio"}], "format": {}}, path="p", fingerprint="f")


def test_missing_duration_falls_back_to_the_stored_one() -> None:
    doc = ffprobe_doc()
    del doc["format"]["duration"]
    assert probe.facts_from_ffprobe(doc, path="p", fingerprint="f", fallback_duration_ms=5000).duration_ms == 5000


# --- facts from real files --------------------------------------------------------------------------------------

class TestFacts:
    pytestmark = needs_ffmpeg

    async def test_progressive_h264(self, con, runner, tmp_path) -> None:
        item = add_item(con, make_source(tmp_path / "a.mp4", *H264))
        f = await probe.facts(ctx_of(con, runner), item)
        assert (f.width, f.height, f.codec, f.interlaced, f.sar, f.hdr) == (320, 240, "h264", False, 1.0, "SDR")
        assert f.fps == pytest.approx(25)
        assert f.duration_ms == pytest.approx(10_000, abs=100)
        assert f.path == str(tmp_path / "a.mp4")
        assert f.fingerprint

    async def test_interlaced_mpeg2(self, con, runner, tmp_path) -> None:
        source = make_source(tmp_path / "a.mpg", "-c:v", "mpeg2video", "-flags", "+ilme+ildct", "-top", "1", "-b:v", "2M")
        f = await probe.facts(ctx_of(con, runner), add_item(con, source))
        assert (f.codec, f.interlaced) == ("mpeg2video", True)

    async def test_anamorphic(self, con, runner, tmp_path) -> None:
        source = make_source(tmp_path / "a.mp4", "-vf", "setsar=32/27", *H264)
        f = await probe.facts(ctx_of(con, runner), add_item(con, source))
        assert f.sar == pytest.approx(32 / 27)

    @pytest.mark.skipif("libx265" not in encoders(), reason="libx265 is not available")
    @pytest.mark.parametrize(("transfer", "expected"), [("smpte2084", "HDR10"), ("arib-std-b67", "HLG")])
    async def test_hdr_ten_bit(self, con, runner, tmp_path, transfer, expected) -> None:
        source = make_source(tmp_path / "a.mkv", "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
                             "-vf", f"setparams=color_primaries=bt2020:color_trc={transfer}:colorspace=bt2020nc",
                             "-x265-params", "log-level=error", seconds=2)
        f = await probe.facts(ctx_of(con, runner), add_item(con, source))
        assert (f.codec, f.hdr) == ("hevc", expected)

    async def test_result_is_cached_until_the_file_changes(self, con, runner, tmp_path) -> None:
        source = make_source(tmp_path / "a.mp4", *H264, seconds=2)
        item = add_item(con, source)
        first = await probe.facts(ctx_of(con, runner), item)
        assert runner.stats()["completed"] == 1
        again = await probe.facts(ctx_of(con, runner), item)
        assert again == first
        assert runner.stats()["completed"] == 1                       # served from the probe table
        stored = con.execute("SELECT facts FROM probe WHERE item_id = ?", (item,)).fetchone()[0]
        assert json.loads(stored) == asdict(first)

        stat = source.stat()
        os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
        changed = await probe.facts(ctx_of(con, runner), item)
        assert runner.stats()["completed"] == 2                       # fingerprint moved: probed again
        assert changed.fingerprint != first.fingerprint

    async def test_unreadable_video_is_an_error_not_a_crash(self, con, runner, tmp_path) -> None:
        broken = tmp_path / "a.mp4"
        broken.write_bytes(b"not a video")
        with pytest.raises(FFmpegError):
            await probe.facts(ctx_of(con, runner), add_item(con, broken))


async def test_unmapped_and_unknown_items(con, runner) -> None:
    item = add_item(con, None)
    with pytest.raises(FileNotFoundError):
        await probe.facts(ctx_of(con, runner), item)
    with pytest.raises(KeyError):
        await probe.facts(ctx_of(con, runner), 99)
    with pytest.raises(FileNotFoundError):
        await probe.facts(ctx_of(con, runner), add_item(con, Path("missing.mkv"), 2))


# --- crop -------------------------------------------------------------------------------------------------------

class FakeRunner:
    """Stands in for Runner: answers each cropdetect sample from a list (an exception entry fails that sample)."""

    def __init__(self, answers: list[str | Exception]):
        self.answers = list(answers)

    async def run(self, args, **_kwargs) -> bytes:
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        w, h, x, y = answer.split(":")
        return f"lavfi.cropdetect.w={w}\nlavfi.cropdetect.h={h}\nlavfi.cropdetect.x={x}\nlavfi.cropdetect.y={y}\n".encode()


FILM = MediaFacts(path="p", duration_ms=100_000, width=1920, height=1080, fps=24.0, codec="h264",
                        interlaced=False, sar=1.0, hdr="SDR", fingerprint="fp")
BARS = "1920:800:0:140"
FULL = "1920:1080:0:0"


@pytest.mark.parametrize(("answers", "expected"), [
    ([BARS] * 4, BARS),
    ([BARS, BARS, BARS, FULL], BARS),
    ([BARS, BARS, FULL, FULL], None),                                  # only two agree
    ([BARS, BARS, "1920:700:0:190", "1920:600:0:240"], None),
    ([BARS, BARS, BARS, FFmpegError(1, "", [])], BARS),
    ([BARS, BARS, FFmpegError(1, "", []), FFmpegError(1, "", [])], None),
    ([FULL] * 4, None),                                                # nothing to remove
    (["1920:1040:0:20"] * 4, None),                                    # removes under 4 percent of the height
    (["1920:1036:0:22"] * 4, "1920:1036:0:22"),                        # just over 4 percent
])
async def test_crop_decision(answers, expected) -> None:
    assert await probe.detect_crop(FakeRunner(answers), FILM) == expected


class TestCropOnRealFiles:
    pytestmark = needs_ffmpeg

    async def test_letterboxed_source_yields_a_crop(self, con, runner, tmp_path) -> None:
        source = make_source(tmp_path / "a.mp4", "-vf", "scale=320:160,setsar=1,pad=320:240:0:40:black", *H264)
        item = add_item(con, source)
        assert await probe.crop(ctx_of(con, runner), item) == "320:160:0:40"

    async def test_full_frame_source_yields_none(self, con, runner, tmp_path) -> None:
        item = add_item(con, make_source(tmp_path / "a.mp4", *H264))
        assert await probe.crop(ctx_of(con, runner), item) is None

    async def test_result_is_cached_and_a_changed_fingerprint_probes_again(self, con, runner, tmp_path) -> None:
        source = make_source(tmp_path / "a.mp4", "-vf", "scale=320:160,setsar=1,pad=320:240:0:40:black", *H264)
        item = add_item(con, source)
        assert await probe.crop(ctx_of(con, runner), item) == "320:160:0:40"
        after_first = runner.stats()["completed"]
        assert after_first == 5                                        # one ffprobe, four samples
        assert await probe.crop(ctx_of(con, runner), item) == "320:160:0:40"
        assert runner.stats()["completed"] == after_first
        assert con.execute("SELECT crop FROM probe WHERE item_id = ?", (item,)).fetchone()[0] == "320:160:0:40"

        make_source(source, *H264)                                     # replaced by a full-frame file
        assert await probe.crop(ctx_of(con, runner), item) is None
        assert runner.stats()["completed"] == after_first + 5

    async def test_no_crop_is_cached_too(self, con, runner, tmp_path) -> None:
        item = add_item(con, make_source(tmp_path / "a.mp4", *H264))
        await probe.crop(ctx_of(con, runner), item)
        done = runner.stats()["completed"]
        assert await probe.crop(ctx_of(con, runner), item) is None
        assert runner.stats()["completed"] == done

    async def test_auto_crop_setting_off_skips_detection(self, con, runner, tmp_path) -> None:
        source = make_source(tmp_path / "a.mp4", "-vf", "scale=320:160,setsar=1,pad=320:240:0:40:black", *H264)
        item = add_item(con, source)
        settings.set(con, "auto_crop", False)
        assert await probe.crop(ctx_of(con, runner), item) is None
        assert runner.stats()["completed"] == 0
