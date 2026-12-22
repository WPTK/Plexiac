from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from plexiac.media import runner
from plexiac.subtitles import extract
from plexiac.subtitles.extract import ExtractError, build_command, extract_embedded
from plexiac.subtitles.parse import parse

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def test_build_command_is_a_list_with_read_only_input():
    cmd = build_command("ffmpeg", Path("/media/a b.mkv"), 3, None)
    assert cmd == ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                   "-threads", "1", "-protocol_whitelist", "file,pipe", "-format_whitelist", runner.MEDIA_FORMATS,
                   "-i", str(Path("/media/a b.mkv")), "-map", "0:3", "-c:s", "srt",
                   "-threads", "1", "-filter_threads", "1", "-filter_complex_threads", "1", "-f", "srt", "pipe:1"]


def test_build_command_readrate_before_input():
    cmd = build_command("ffmpeg", Path("x.mkv"), 1, 16)
    assert cmd[cmd.index("-readrate") + 1] == "16"
    assert cmd.index("-readrate") < cmd.index("-i")


@pytest.fixture
def clip(tmp_path: Path) -> Path:
    media = tmp_path / "media"
    media.mkdir()
    srt = tmp_path / "in.srt"
    srt.write_text("1\n00:00:00,200 --> 00:00:01,000\nHello from the clip.\n\n2\n00:00:01,200 --> 00:00:01,900\nSecond cue.\n")
    out = media / "clip.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=2:r=5",
                    "-i", str(srt), "-map", "0:v", "-map", "1:0", "-c:v", "mpeg4", "-c:s", "srt", str(out)],
                   check=True)
    return out


@pytest.mark.ffmpeg
@needs_ffmpeg
async def test_extract_embedded_round_trip_writes_nothing(clip: Path):
    before = sorted(p.name for p in clip.parent.iterdir())
    data = await extract_embedded(clip, 1, readrate=None, timeout_s=30)
    assert [c.text for c in parse(data, "srt")] == ["Hello from the clip.", "Second cue."]
    assert sorted(p.name for p in clip.parent.iterdir()) == before


@pytest.mark.ffmpeg
@needs_ffmpeg
async def test_extract_embedded_missing_stream_raises(clip: Path):
    with pytest.raises(ExtractError):
        await extract_embedded(clip, 9, readrate=None, timeout_s=30)


@pytest.fixture
def slow_process(monkeypatch):
    """Replace ffmpeg by a process that sleeps; record the processes started."""
    started = []
    real = asyncio.create_subprocess_exec

    async def spawn(*args, **kw):
        proc = await real(sys.executable, "-c", "import time; time.sleep(60)", **kw)
        started.append(proc)
        return proc

    monkeypatch.setattr(extract.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(extract.asyncio, "create_subprocess_exec", spawn)
    return started


async def test_timeout_kills_the_process(slow_process):
    with pytest.raises(TimeoutError):
        await extract_embedded(Path("x.mkv"), 1, readrate=None, timeout_s=0.5)
    assert slow_process[0].returncode is not None


async def test_cancellation_kills_the_process(slow_process):
    task = asyncio.create_task(extract_embedded(Path("x.mkv"), 1, readrate=None, timeout_s=30))
    while not slow_process:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert slow_process[0].returncode is not None


async def test_missing_ffmpeg(monkeypatch):
    monkeypatch.setattr(extract.shutil, "which", lambda _: None)
    with pytest.raises(ExtractError, match="not found"):
        await extract_embedded(Path("x.mkv"), 1, readrate=None, timeout_s=1)
