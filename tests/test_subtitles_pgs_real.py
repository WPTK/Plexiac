"""The picture reader against a real FFmpeg, on a Blu-ray picture subtitle track made by hand (scripts/generators/pgs.py).

FFmpeg cannot encode such a track from text, so the generator writes the stream itself. These tests first prove the
generator against FFmpeg (it must probe as a PGS track with its language and decode without an error line), then run the
reader's own render command and frame reading, then, where Tesseract is installed, the whole reader. Every file is made
at test time; nothing binary is kept in the repository.
"""
from __future__ import annotations

import itertools
import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from plexiac.crawler.readers import ReadOpts
from plexiac.subtitles import ocr
from plexiac.subtitles.extract import ExtractError
from plexiac.subtitles.parse import parse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from generators.pgs import make_subtitled, make_sup  # (shared with the container gate)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(FFMPEG is None or FFPROBE is None, reason="ffmpeg is not installed")]
needs_tesseract = pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract is not installed (runs in the container job)")

CUES = [(1000, 2500, "I think we should go now"), (3000, 4500, "Where did you put the keys"),
        (5200, 6000, "That is not what he said")]
OPTS = ReadOpts(readrate=None, timeout_s=60, threads=2)


@pytest.fixture(scope="module")
def clip(tmp_path_factory) -> Path:
    return make_subtitled(FFMPEG, tmp_path_factory.mktemp("pgs") / "movie.mkv", CUES)


def probe(path: Path) -> list[dict]:
    out = subprocess.run([FFPROBE, "-v", "error", "-show_streams", "-of", "json", str(path)], check=True,
                         capture_output=True, text=True).stdout
    return json.loads(out)["streams"]


def decode_errors(path: Path) -> str:
    """FFmpeg's own decode of every picture of the subtitle track; whatever it complains about."""
    return subprocess.run([FFMPEG, "-nostdin", "-v", "warning", "-i", str(path), "-filter_complex", "[0:1]showinfo[v]",
                           "-map", "[v]", "-f", "null", "-"], capture_output=True, text=True).stderr


def render(path: Path, index: int = 1) -> list[ocr.Frame]:
    import asyncio

    async def go():
        return [f async for f in ocr.render_frames(ocr.render_command(FFMPEG, path, index, None, 1))]
    return asyncio.run(go())


# ---- the generator, proved against FFmpeg itself --------------------------------------------------------------------

def test_ffprobe_lists_the_generated_track_as_a_picture_track_with_its_language(clip):
    sub = probe(clip)[1]
    assert sub["codec_name"] == "hdmv_pgs_subtitle"
    assert sub["tags"]["language"] == "eng"
    assert (sub["width"], sub["height"]) == (1920, 1080)


def test_ffmpeg_decodes_every_generated_picture_without_an_error_line(clip):
    err = decode_errors(clip)
    assert not [ln for ln in err.splitlines() if "Parsed_showinfo" not in ln], err


def test_ffmpeg_complains_about_a_wrong_segment_length(tmp_path):
    """The red state: the check above is only worth something if a broken stream trips it."""
    make_sup(tmp_path / "bad.sup", CUES, break_length=True)
    subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=10:duration=8",
                    "-i", str(tmp_path / "bad.sup"), "-map", "0:v", "-map", "1:s", "-c:v", "mpeg2video", "-c:s", "copy",
                    "-y", str(tmp_path / "bad.mkv")], check=True)
    assert [ln for ln in decode_errors(tmp_path / "bad.mkv").splitlines() if "Parsed_showinfo" not in ln]


# ---- the reader's FFmpeg half ---------------------------------------------------------------------------------------

def test_the_render_gives_one_picture_per_subtitle_at_the_right_times_with_the_drawn_text(clip):
    frames = render(clip)
    assert {(f.width, f.height) for f in frames} == {(1920, 1080)}
    changes = [frames[0]] + [f for prev, f in itertools.pairwise(frames) if f.gray != prev.gray]    # FFmpeg also repeats a picture a tick early
    ink = [ocr.crop_picture(np.frombuffer(f.gray, np.uint8).reshape(f.height, f.width)) for f in changes]
    assert [p is not None for p in ink] == [False, True, False, True, False, True, False, False][:len(ink)]
    assert [f.pts_us for f in changes][:7] == [0] + [t * 1000 for a, b, _ in CUES for t in (a, b)]
    assert frames[-1].pts_us >= ocr.NO_END_US                    # the end of the stream, read as "no end"
    for pic in ink[1::2]:
        assert pic.shape[1] > 300                                 # dark ink wide enough to be a line of text


async def test_a_track_tagged_japanese_is_refused_before_any_process_starts(tmp_path, monkeypatch):
    path = make_subtitled(FFMPEG, tmp_path / "jp.mkv", CUES[:1], language="jpn")
    started = []

    async def spawn(*argv, **kw):
        started.append(argv)
        raise AssertionError("a process was started")
    monkeypatch.setattr(ocr, "spawn_low_priority", spawn)
    tag = probe(path)[1]["tags"]["language"]
    assert tag == "jpn"
    with pytest.raises(ExtractError):
        await ocr.read_pictures(None, path, {"index": 1, "language": tag}, OPTS)
    assert started == []


# ---- with the real Tesseract (the image job runs these: "real" is in the name) ---------------------------------------

@needs_tesseract
async def test_real_ffmpeg_and_tesseract_read_the_generated_track_as_srt_with_the_right_times(clip):
    srt = await ocr.read_pictures(None, clip, {"index": 1, "language": "eng"}, OPTS)
    cues = parse(srt.decode())
    assert len(cues) == len(CUES)
    for got, (start, end, text) in zip(cues, CUES, strict=True):
        assert (round(got.start * 1000), round(got.end * 1000)) == (start, end)
        words = text.lower().split()
        assert sum(w in got.text.lower() for w in words) / len(words) >= 0.9, got.text
