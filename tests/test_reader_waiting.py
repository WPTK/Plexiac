"""A reader that waits for memory is not reported as reading, starts with the pace of that moment, and is not started
at all for a title the sync removed or replaced meanwhile."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

from plexiac import settings
from plexiac.crawler import worker
from plexiac.crawler.readers import ReadNow, ReadOpts
from plexiac.media.admission import Admission
from plexiac.subtitles import captions, ocr, speech
from test_crawler_support import FakeDeps, add_library
from test_crawler_worker import make, running, states, until
from test_readers_plumbing import reader_item

LIMIT_MB = 1100


def picture_reader(con, monkeypatch) -> list:
    """The real picture reader, with its FFmpeg replaced; the list gets one entry for each time it starts."""
    started: list = []

    async def render(argv):
        started.append(argv)
        await asyncio.sleep(30)
        yield None
    monkeypatch.setattr(ocr, "render_frames", render)
    monkeypatch.setattr(ocr.shutil, "which", lambda name: name)
    con.execute("UPDATE item SET sub_detail = json_set(sub_detail, '$.track.language', 'eng')")
    settings.set(con, worker.LANE_SETTING["ocr"], True)
    return started


async def test_status_does_not_say_a_title_is_being_read_while_its_reader_waits_for_memory(con, tmp_path, monkeypatch):
    reader_item(con, add_library(con), "Pictures", "ocr")
    started = picture_reader(con, monkeypatch)
    room = Admission(LIMIT_MB, 1)
    render = await room.acquire(LIMIT_MB, asyncio.Event())
    crawler = make(tmp_path / "plexiac.db", FakeDeps(), room=room)
    async with running(crawler):
        await until(lambda: bool(room._borrowers))
        await asyncio.sleep(0.1)
        status = crawler.status()
        assert status["current"] is None and status["state"] == "idle" and "Waiting" in status["reason"]
        assert status["why"] == ""
        room.release(render)
        await until(lambda: bool(started))
        status = crawler.status()
        assert status["current"]["title"] == "Pictures" and status["state"] == "running"


async def test_a_title_replaced_while_its_reader_waits_is_not_read(con, tmp_path, monkeypatch):
    lib = add_library(con)
    item = reader_item(con, lib, "Pictures", "ocr")
    started = picture_reader(con, monkeypatch)
    room = Admission(LIMIT_MB, 1)
    render = await room.acquire(LIMIT_MB, asyncio.Event())
    crawler = make(tmp_path / "plexiac.db", FakeDeps(), room=room)
    async with running(crawler):
        await until(lambda: bool(room._borrowers))
        con.execute("UPDATE item SET gone = 1 WHERE id = ?", (item,))
        room.release(render)
        await until(lambda: states(tmp_path / "plexiac.db")[item] == "pending" and not room._borrowers)
        await asyncio.sleep(0.1)
        assert started == [] and crawler.status()["errors"] == 0 and room.used_mb == 0
    assert states(tmp_path / "plexiac.db", "job", "attempts")[item] == 0


async def held_for(room: Admission, seconds: float) -> None:
    share = await room.acquire(room.budget_mb, asyncio.Event())
    asyncio.get_running_loop().call_later(seconds, room.release, share)


async def test_speech_takes_the_pace_when_each_program_starts_not_before_the_wait():
    room = Admission(LIMIT_MB, 1)
    await held_for(room, 0.3)
    pace = [ReadNow(None, 2)]
    asyncio.get_running_loop().call_later(0.1, pace.__setitem__, 0, ReadNow(2.0, 2))     # a stream starts meanwhile
    seen = []

    async def run(argv, stdin, timeout_s):
        seen.append(argv)
        if stdin is None:
            pace[0] = ReadNow(2.0, 1)             # and again before the speech program starts
            return 0, b"\0\0" * 100, b""
        return 0, b"", b""
    opts = ReadOpts(None, 30, 2, live=lambda: pace[0], room=room)
    await speech.transcribe(Path("/m/a.mkv"), 1, opts, run=run, ffmpeg="ffmpeg")
    audio, program = seen
    assert audio[audio.index("-readrate") + 1] == "2.0"
    assert program[program.index("-t") + 1] == "1"


async def test_a_caption_run_stopped_for_a_slower_pace_does_not_use_up_the_limit(monkeypatch, tmp_path):
    left = []

    async def run(argv, cwd, started, opts, deadline):
        left.append(deadline - time.monotonic())
        if len(left) == 1:
            await asyncio.sleep(0.4)
            return None
        return b""
    monkeypatch.setattr(captions, "_run", run)
    monkeypatch.setattr(captions.shutil, "which", lambda name: name)
    monkeypatch.setattr(captions.os, "symlink", lambda *a: None)
    opts = ReadOpts(None, 0.6, 2, room=Admission(LIMIT_MB, 1))
    await captions.read_captions(None, tmp_path / "a.mkv", {"media": {"container": "mkv"}}, opts)
    assert len(left) == 2 and left[1] > 0.5
