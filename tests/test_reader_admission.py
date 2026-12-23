"""Every child of an optional reader holds a share of the renders' memory budget while it runs (I7)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from plexiac.config import Config
from plexiac.crawler.readers import ReadOpts
from plexiac.media import admission
from plexiac.media.admission import Admission
from plexiac.subtitles import captions, ocr, speech
from plexiac.web.app import create_app


def opts(room: Admission, timeout_s: float = 30) -> ReadOpts:
    return ReadOpts(None, timeout_s, 2, room=room)


async def test_each_child_of_the_speech_reader_holds_its_weight_while_it_runs():
    room = Admission(1100, 2)
    held = []

    async def run(argv, stdin, timeout_s):
        held.append(room.used_mb)
        return 0, b"" if stdin is not None else b"\0\0" * 100, b""
    await speech.transcribe(Path("/m/a.mkv"), 1, opts(room), run=run, ffmpeg="ffmpeg")
    assert held == [admission.AUDIO_MB, admission.SPEECH_MB] and room.used_mb == 0


async def test_the_picture_reader_holds_its_weight_and_stops_its_renderer_before_giving_it_up(monkeypatch):
    room = Admission(1100, 2)
    log: list = []

    async def render(argv):
        try:
            log.append(room.used_mb)
            yield ocr.Frame(1_000_000, 4, 4, bytes(16))
            await asyncio.sleep(30)
        finally:
            log.append(("closed", room.used_mb > 0))

    async def tesseract(argv, threads):
        await asyncio.sleep(30)
        return ""
    monkeypatch.setattr(ocr, "render_frames", render)
    monkeypatch.setattr(ocr, "run_tesseract", tesseract)
    monkeypatch.setattr(ocr, "BATCH", 1)        # so the reader is stopped while it is past the frame, in Tesseract
    monkeypatch.setattr(ocr.shutil, "which", lambda name: name)
    reading = asyncio.create_task(ocr.read_pictures(None, Path("/m/a.mkv"), {"index": 2, "language": "eng"}, opts(room)))
    for _ in range(200):
        if log:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert log == [admission.OCR_MB]
    big = await asyncio.wait_for(room.acquire(1100, asyncio.Event()), 5)        # a render that needs all of it
    assert log[1] == ("closed", True)
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    room.release(big)
    assert room.used_mb == 0


async def test_the_caption_reader_holds_the_weight_of_a_1080p_decode(monkeypatch, tmp_path):
    room = Admission(1100, 2)
    held = []

    async def run(argv, cwd, started, o, deadline):
        held.append(room.used_mb)
        return b""
    monkeypatch.setattr(captions, "_run", run)
    monkeypatch.setattr(captions.shutil, "which", lambda name: name)
    monkeypatch.setattr(captions.os, "symlink", lambda *a: None)
    await captions.read_captions(None, tmp_path / "a.mkv", {"media": {"container": "mkv", "height": 1080}}, opts(room))
    assert held == [admission.captions_mb(2)] and held[0] >= 165 and room.used_mb == 0


async def test_a_reader_is_stopped_for_a_render_that_needs_its_room_and_starts_again_after_it():
    room = Admission(1100, 1)
    started, stopped = [], []

    async def work():
        started.append(room.used_mb)
        try:
            await asyncio.sleep(0 if len(started) > 1 else 30)
        finally:
            stopped.append(True)
        return "done"
    reading = asyncio.create_task(room.beside(300, work, 30))
    await asyncio.sleep(0.05)
    assert room.running == 0 and room.waiting() == 0        # it takes no worker and is in nobody's way in the line
    small = await asyncio.wait_for(room.acquire(700, asyncio.Event()), 1)     # fits beside it: it goes on
    assert stopped == []
    room.release(small)
    big = await asyncio.wait_for(room.acquire(900, asyncio.Event()), 1)       # does not fit beside it
    assert stopped == [True] and room.used_mb == 900
    await asyncio.sleep(0.05)
    assert len(started) == 1
    room.release(big)
    assert await asyncio.wait_for(reading, 1) == "done" and started == [300, 300] and room.used_mb == 0


async def test_a_reader_waits_behind_renders_and_gives_up_at_its_time_limit():
    room = Admission(1100, 1)
    first = await room.acquire(900, asyncio.Event())
    second = asyncio.create_task(room.acquire(100, asyncio.Event()))       # queued for the one worker
    await asyncio.sleep(0)

    async def work():
        raise AssertionError("started while a render waited")
    with pytest.raises(TimeoutError, match="memory"):
        await room.beside(100, work, 0.05)
    room.release(first)
    room.release(await second)
    assert room.used_mb == 0
    assert await room.beside(5000, lambda: asyncio.sleep(0, room.used_mb), 1) == 1100    # clamped, never refused


async def test_cancelling_a_reader_stops_its_child_and_frees_the_room():
    room = Admission(1100, 1)
    stopped = []

    async def work():
        try:
            await asyncio.sleep(30)
        finally:
            stopped.append(room.used_mb)
    reading = asyncio.create_task(room.beside(300, work, 30))
    await asyncio.sleep(0.05)
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    assert stopped == [300] and room.used_mb == 0


async def test_the_app_gives_the_crawler_the_same_budget_as_the_renders(tmp_path):
    cfg = Config(tmp_path / "data", tmp_path / "media", "127.0.0.1", 0)
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        assert app.state.crawler.room is app.state.media.runner.admission
