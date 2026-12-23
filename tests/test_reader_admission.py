"""Every child of an optional reader holds a share of the renders' memory budget while it runs (I7)."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from plexiac.config import Config
from plexiac.crawler.readers import ReadNow, ReadOpts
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
    reading = asyncio.create_task(room.beside(300, work))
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


async def test_a_reader_waits_behind_renders_without_a_limit():
    room = Admission(1100, 1)
    first = await room.acquire(900, asyncio.Event())
    second = asyncio.create_task(room.acquire(100, asyncio.Event()))       # queued for the one worker
    await asyncio.sleep(0)
    reading = asyncio.create_task(room.beside(100, lambda: asyncio.sleep(0, "read")))
    await asyncio.sleep(0.05)
    assert not reading.done()                 # not lent while a render waits
    room.release(first)
    room.release(await second)
    assert await reading == "read" and room.used_mb == 0
    assert await room.beside(5000, lambda: asyncio.sleep(0, room.used_mb)) == 1100    # clamped, never refused


async def test_a_reader_is_stopped_for_any_waiting_render_its_memory_keeps_out():
    room = Admission(1100, 3)
    first = await room.acquire(500, asyncio.Event())
    reading = asyncio.create_task(room.beside(300, lambda: asyncio.sleep(30)))
    await asyncio.sleep(0.05)
    head = asyncio.create_task(room.acquire(700, asyncio.Event()))       # waits for the first render, loan or not
    await asyncio.sleep(0)
    behind = await asyncio.wait_for(room.acquire(400, asyncio.Event()), 1)     # may pass the head, but for the loan
    assert not head.done() and room.used_mb == 900
    room.release(first)
    room.release(behind)
    room.release(await asyncio.wait_for(head, 1))
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    assert room.used_mb == 0


async def test_a_second_cancellation_does_not_give_the_memory_back_before_the_child_is_gone():
    room = Admission(1100, 2)
    reaped = []

    async def work():
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.3)        # killing the child and waiting for it
            reaped.append(room.used_mb)
    reading = asyncio.create_task(room.beside(300, work))
    await asyncio.sleep(0.05)
    render = asyncio.create_task(room.acquire(900, asyncio.Event()))     # recalls the loan
    await asyncio.sleep(0.05)
    reading.cancel()                        # a pause while the child is being reaped
    await asyncio.sleep(0.05)
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    assert reaped == [300] and reading.cancelled()
    room.release(await asyncio.wait_for(render, 1))
    assert room.used_mb == 0


async def test_cancelling_a_reader_stops_its_child_and_frees_the_room():
    room = Admission(1100, 1)
    stopped = []

    async def work():
        try:
            await asyncio.sleep(30)
        finally:
            stopped.append(room.used_mb)
    reading = asyncio.create_task(room.beside(300, work))
    await asyncio.sleep(0.05)
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    assert stopped == [300] and room.used_mb == 0


# ---- waiting and being recalled never use up the job's time limit, so neither can count as a failed attempt --------

async def held_for(room: Admission, seconds: float) -> None:
    share = await room.acquire(room.budget_mb, asyncio.Event())
    asyncio.get_running_loop().call_later(seconds, room.release, share)


async def test_a_speech_read_that_waits_longer_than_its_limit_still_runs():
    room = Admission(1100, 2)
    await held_for(room, 0.6)

    async def run(argv, stdin, timeout_s):
        return 0, b"" if stdin is not None else b"\0\0" * 100, b""
    assert await speech.transcribe(Path("/m/a.mkv"), 1, opts(room, 0.3), run=run, ffmpeg="ffmpeg") == b""


async def test_a_recalled_speech_run_does_not_use_up_the_time_limit():
    room = Admission(1100, 2)
    runs = []

    async def run(argv, stdin, timeout_s):
        if stdin is None:
            return 0, b"\0\0" * 100, b""
        runs.append(timeout_s)
        await asyncio.sleep(0.4)
        return 0, b"", b""
    reading = asyncio.create_task(speech.transcribe(Path("/m/a.mkv"), 1, opts(room, 0.6), run=run, ffmpeg="ffmpeg"))
    while not runs:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.35)
    await held_for(room, 0.4)        # a render that needs everything: the program is stopped and run again
    await reading
    assert len(runs) == 2 and runs[1] > 0.5


async def test_a_picture_read_that_waits_longer_than_its_limit_still_runs(monkeypatch):
    room = Admission(1100, 2)
    await held_for(room, 0.6)

    async def render(argv):
        for frame in ():
            yield frame
    monkeypatch.setattr(ocr, "render_frames", render)
    monkeypatch.setattr(ocr.shutil, "which", lambda name: name)
    track = {"index": 2, "language": "eng"}
    assert await ocr.read_pictures(None, Path("/m/a.mkv"), track, opts(room, 0.3)) == b""


def fake_captions(monkeypatch, run):
    monkeypatch.setattr(captions, "_run", run)
    monkeypatch.setattr(captions.shutil, "which", lambda name: name)
    monkeypatch.setattr(captions.os, "symlink", lambda *a: None)


async def test_a_caption_read_that_waits_longer_than_its_limit_still_runs(monkeypatch, tmp_path):
    room = Admission(1100, 2)
    await held_for(room, 0.6)
    left = []

    async def run(argv, cwd, started, o, deadline):
        left.append(deadline - time.monotonic())
        return b""
    fake_captions(monkeypatch, run)
    await captions.read_captions(None, tmp_path / "a.mkv", {"media": {"container": "mkv"}}, opts(room, 0.3))
    assert left[0] > 0.2


async def test_the_caption_reader_runs_with_the_thread_count_it_was_weighed_with(monkeypatch, tmp_path):
    room = Admission(1100, 2)
    await held_for(room, 0.3)
    pace = [1]
    asyncio.get_running_loop().call_later(0.1, pace.__setitem__, 0, 2)      # the pace picks up while it waits
    seen = []

    async def run(argv, cwd, started, o, deadline):
        seen.append((room.used_mb, started.threads, argv[argv.index("-i") + 1]))
        return b""
    fake_captions(monkeypatch, run)
    o = ReadOpts(None, 30, 1, live=lambda: ReadNow(None, pace[0]), room=room)
    await captions.read_captions(None, tmp_path / "a.mkv", {"media": {"container": "mkv"}}, o)
    used, threads, graph = seen[0]
    assert used == admission.captions_mb(threads) and f"dec_threads={threads}:" in graph


async def test_a_stopped_renderer_is_drained_so_it_can_be_reaped(monkeypatch):
    """Python 3.12 does not finish `wait()` while a pipe still holds output nobody reads."""
    drained = asyncio.Event()

    class Out:
        async def readexactly(self, n):
            return bytes(n)

        async def read(self, n=-1):
            drained.set()
            return b""

    class Err:
        def __aiter__(self):
            async def lines():
                yield b"[Parsed_showinfo_0 @ x] n:0 pts:0 pts_time:0 s:4x4 \n"
                await asyncio.sleep(30)
            return lines()

        async def read(self, n=-1):
            return b""

    class Proc:
        stdout, stderr, returncode = Out(), Err(), None

        def kill(self):
            pass

        async def wait(self):
            await drained.wait()
            return -9

        async def communicate(self):
            await self.stdout.read()
            return b"", b""

    async def spawn(*argv, **kw):
        return Proc()
    monkeypatch.setattr(ocr, "spawn_low_priority", spawn)
    frames = ocr.render_frames(["ffmpeg"])
    await anext(frames)
    await asyncio.wait_for(frames.aclose(), 2)


async def test_the_app_gives_the_crawler_the_same_budget_as_the_renders(tmp_path):
    cfg = Config(tmp_path / "data", tmp_path / "media", "127.0.0.1", 0)
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        assert app.state.crawler.room is app.state.media.runner.admission


@pytest.mark.parametrize(("width", "height", "measured_mb"), [(1920, 1080, 175), (3840, 2160, 436)])
async def test_the_picture_reader_holds_what_its_canvas_takes(monkeypatch, width, height, measured_mb):
    """`measured_mb` is the most a long track of that canvas held (FFmpeg, Tesseract and the app's growth together)."""
    room = Admission(1100, 2)
    held, closed = [], []

    async def render(argv):
        held.append(room.used_mb)          # what is lent when the picture reaches the reader is the last entry
        try:
            yield ocr.Frame(1_000_000, width, height, bytes([255]) * (width * height))
        finally:
            closed.append(room.used_mb)    # the FFmpeg child is ended here, while its memory is still lent
    monkeypatch.setattr(ocr, "render_frames", render)
    monkeypatch.setattr(ocr.shutil, "which", lambda name: name)
    await ocr.read_pictures(None, Path("/m/a.mkv"), {"index": 2, "language": "eng"}, opts(room))
    assert held[-1] >= measured_mb and room.used_mb == 0
    assert closed == held
    assert height > 1080 or held == [admission.OCR_MB]      # an ordinary track is not read twice, nor lent the large share
