"""A clip pass never reads past the requested range: the input is bounded, whatever filter follows."""
from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from plexiac.media import clip
from test_media_clip import COMMON, builders, facts, make_ctx

ffmpeg_only = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]
RED_S = 10                       # the first 10 s are red, the remaining 170 s are blue
BOUND_S = 20.0


def long_source(path: Path) -> Path:
    """Red then blue, each with a moving box: `palettegen` in diff mode only counts pixels that change."""
    def part(bg: str, box: str, seconds: int, label: str) -> str:
        return (rf"color=c={bg}:s=160x90:r=10:d={seconds}[{label}b];color=c={box}:s=10x10:r=10:d={seconds}[{label}x];"
                rf"[{label}b][{label}x]overlay=x='mod(n*4\,150)':y=30[{label}]")
    graph = f"{part('red', 'green', RED_S, 'a')};{part('blue', 'magenta', 170, 'b')};[a][b]concat=n=2:v=1:a=0[v]"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-filter_complex", graph, "-map", "[v]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "250",
                    "-sc_threshold", "0", str(path)], check=True)
    return path


@pytest.fixture(scope="module")
def long_file(tmp_path_factory) -> Path:
    return long_source(tmp_path_factory.mktemp("longsrc") / "long.mp4")


def long_facts(path: Path, **changes):
    return facts(path=str(path), duration_ms=180_000, width=160, height=90, fps=10.0, **changes)


def blue_max(image: Image.Image) -> int:
    return int(np.asarray(image.convert("RGB"))[..., 2].max())


# --- the built commands -------------------------------------------------------------------------------------

@pytest.mark.parametrize("changes,run_in", [({}, 0), ({"interlaced": True}, 5_000), ({"codec": "mpeg2video"}, 5_000)])
@pytest.mark.parametrize("caption_png", [None, "cap.png"])
def test_every_pass_bounds_its_input_to_the_run_in_plus_the_clip_plus_a_margin(changes, run_in, caption_png) -> None:
    for name, cmd in builders(facts(**changes), caption_png).items():
        expected = (0 if name == "palette" else run_in) + 4_000 + clip.INPUT_MARGIN_MS   # the palette never has a run-in
        assert cmd.index("-t") < cmd.index("-i"), name                              # an input option, not only an output one
        assert cmd[cmd.index("-t") + 1] == f"{expected / 1000:.3f}", name


def test_hybrid_limit_covers_the_pre_roll_when_the_clip_starts_early() -> None:
    cmd = clip.mp4_cmd(facts(interlaced=True), 3_000, 4_000, "o.mp4", **COMMON)
    assert cmd[:2] == ["-ss", "0.000"] and cmd[cmd.index("-t") + 1] == "7.500"       # run-in is min(T, 10) = 3 s, plus the margin
    assert cmd[cmd.index("-ss", 2) + 1] == "3.000"


def test_palette_pass_is_bounded_too() -> None:
    cmd = clip.gif_palette_cmd(facts(interlaced=True), 65_000, 4_000, "p.png", **COMMON)
    assert cmd[:4] == ["-ss", "65.000", "-t", "4.500"] and "-frames:v" in cmd and cmd.index("-t") < cmd.index("-i")
    assert "trim=duration=4.000,palettegen" in cmd[cmd.index("-filter_complex") + 1]      # the exact length


# --- real renders ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("fmt", ["gif", "mp4", "webp"])
class TestLongSource:
    pytestmark = ffmpeg_only

    async def test_render_finishes_quickly_and_stays_in_range(self, tmp_path, long_file, fmt) -> None:
        ctx, item = make_ctx(tmp_path, long_file)
        began = time.monotonic()
        result = await clip.render_clip(ctx, item, 1_000, 5_000, fmt=fmt)
        assert time.monotonic() - began < BOUND_S
        if fmt == "gif":
            with Image.open(result.path) as image:
                for index in range(image.n_frames):
                    image.seek(index)
                    assert blue_max(image) < 100, "a frame came from after the clip range"


@pytest.mark.ffmpeg
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_palette_comes_only_from_the_requested_range(tmp_path, long_file) -> None:
    out = tmp_path / "palette.png"
    cmd = clip.gif_palette_cmd(long_facts(long_file), 1_000, 4_000, str(out), **COMMON)
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *cmd], check=True, timeout=60)
    with Image.open(out) as palette:
        assert blue_max(palette) < 100


@pytest.mark.ffmpeg
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
@pytest.mark.parametrize("hybrid", [False, True])
def test_a_start_off_the_keyframe_is_still_exact_with_a_long_source(tmp_path, long_file, hybrid) -> None:
    """Keyframes sit at 0 and 25 s; the clip starts 0.5 s before the colour change at 10 s and runs 1 s."""
    out = tmp_path / "c.mp4"
    cmd = clip.mp4_cmd(long_facts(long_file, interlaced=hybrid), 9_500, 1_000, str(out), **COMMON)
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *cmd], check=True, timeout=60)
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(out), "-f", "rawvideo", "-pix_fmt", "rgb24",
                          "-"], check=True, capture_output=True, timeout=60).stdout
    frames = np.frombuffer(raw, np.uint8).reshape(-1, 270, 480, 3)
    assert len(frames) == 15                                  # 1 s at the 15 fps of the shape
    red = [bool(fr[..., 0].mean() > fr[..., 2].mean()) for fr in frames]
    assert red in ([True] * 8 + [False] * 7, [True] * 7 + [False] * 8), red


@pytest.mark.ffmpeg
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_palette_ending_at_the_colour_change_has_no_blue_despite_the_input_margin(tmp_path, long_file) -> None:
    """The clip ends exactly where the blue starts (10 s); the input margin reads 0.5 s of it, the trim drops it."""
    out = tmp_path / "palette.png"
    cmd = clip.gif_palette_cmd(long_facts(long_file), RED_S * 1000 - 4_000, 4_000, str(out), **COMMON)
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *cmd], check=True, timeout=60)
    with Image.open(out) as palette:
        assert blue_max(palette) < 100


def _length_and_first(path: Path) -> tuple[int, bool]:
    """(frames of an MP4, the length in ms of a GIF, or the frame count of a WebP) and whether the first frame is red.

    GIF and WebP encoders merge identical neighbouring frames (the 10 fps source repeats frames at 15 fps), so only
    their total duration is exact."""
    if path.suffix == ".mp4":
        raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vsync", "0", "-f", "rawvideo",
                              "-pix_fmt", "rgb24", "-"], check=True, capture_output=True, timeout=60).stdout
        frames = np.frombuffer(raw, np.uint8).reshape(-1, 270, 480, 3)
        return len(frames), bool(frames[0][..., 0].mean() > frames[0][..., 2].mean())
    if path.suffix == ".webp":                       # no demuxer or Pillow field gives its length; frames are merged too
        with Image.open(path) as image:
            first = np.asarray(image.convert("RGB"))
            return image.n_frames, bool(first[..., 0].mean() > first[..., 2].mean())
    seconds = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             check=True, capture_output=True, text=True, timeout=60).stdout       # the demuxer sums them
    with Image.open(path) as image:                  # FFmpeg cannot decode animated WebP; Pillow reads both
        first = np.asarray(image.convert("RGB"))
    return round(float(seconds) * 1000), bool(first[..., 0].mean() > first[..., 2].mean())


@pytest.mark.ffmpeg
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
@pytest.mark.parametrize("hybrid", [False, True])
@pytest.mark.parametrize("fmt", ["mp4", "webp", "gif"])
@pytest.mark.parametrize("start_ms", [0, 50, 5_000, 24_900])        # on a keyframe, half a frame in, mid-GOP, last frame before one
def test_the_frame_count_is_exact_at_any_offset_from_the_keyframe(tmp_path, long_file, hybrid, fmt, start_ms) -> None:
    f = long_facts(long_file, interlaced=hybrid)
    out = tmp_path / f"c.{fmt}"
    if fmt == "gif":
        palette = tmp_path / "p.png"
        subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                        *clip.gif_palette_cmd(f, start_ms, 1_000, str(palette), **COMMON)], check=True, timeout=60)
        cmd = clip.gif_render_cmd(f, start_ms, 1_000, str(palette), str(out), **COMMON)
    else:
        cmd = (clip.mp4_cmd if fmt == "mp4" else clip.webp_cmd)(f, start_ms, 1_000, str(out), **COMMON)
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *cmd], check=True, timeout=60)
    length, first_red = _length_and_first(out)
    exact = {"mp4": length == 15, "gif": abs(length - 1000) <= 70, "webp": 8 <= length <= 15}[fmt]   # 1 s at 15 fps
    assert exact, (fmt, hybrid, start_ms, length)
    assert first_red is (start_ms < RED_S * 1000)                   # the first frame is from the requested moment
