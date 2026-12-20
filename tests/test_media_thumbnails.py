"""Small pictures never wait for black-bar detection: cold thumbnails of never-opened items must all be answered."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from plexiac import settings
from plexiac.config import Config
from plexiac.media import frames
from plexiac.web.app import create_app
from test_web_api import FakeCrawler, FakeSearcher

pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]


@pytest.fixture(scope="module")
def letterboxed(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("thumbs") / "lb.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x160:rate=25",
                    "-t", "20", "-vf", "setsar=1,pad=320:240:0:40:black", "-c:v", "libx264", "-preset", "ultrafast",
                    "-g", "25", "-pix_fmt", "yuv420p", str(path)], check=True, capture_output=True)
    return path


class Watch:
    """What the runner was asked to start, and the longest line of jobs waiting for a worker."""

    def __init__(self, runner) -> None:
        self.foreground = 0
        self.peak_waiting = 0
        real_run, real_probe = runner.run, runner.probe_json

        async def run(args, **kw):
            if not any("cropdetect" in a for a in args):
                self.foreground += 1
            self.sample(runner)
            return await real_run(args, **kw)

        async def probe_json(args, **kw):
            self.foreground += 1
            self.sample(runner)
            return await real_probe(args, **kw)
        runner.run, runner.probe_json = run, probe_json

    def sample(self, runner) -> None:
        self.peak_waiting = max(self.peak_waiting, runner.stats()["waiting"])


@pytest.fixture
async def library(tmp_path, letterboxed):
    """16 never-opened items, each its own copy of one letterboxed file."""
    root = tmp_path / "media"
    root.mkdir()
    cfg = Config(tmp_path / "data", root, "127.0.0.1", 0, None, None)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    async with app.router.lifespan_context(app):
        con = app.state.con
        settings.set(con, "still_timeout_s", 120)       # a loaded host must not turn a slow still into a 504
        con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Generated', 'movie')")
        ids = []
        for i in range(16):
            copy = root / f"m{i}.mp4"
            shutil.copy(letterboxed, copy)
            ids.append(con.execute(
                "INSERT INTO item(rating_key, library_id, kind, title, duration_ms, media) VALUES (?, 1, 'movie', ?, "
                "20000, ?)", (f"rk{i}", f"Title {i}", json.dumps({"file": str(copy)}))).lastrowid)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=120) as client:
            yield client, app, ids


async def _detections_finished(client, count: int, deadline_s: float = 90.0) -> None:
    """Poll the public cache report until `count` background detections have finished."""
    end = asyncio.get_running_loop().time() + deadline_s
    while (await client.get("/api/cache")).json()["crops"]["finished"] < count:
        assert asyncio.get_running_loop().time() < end, "background detection did not finish"
        await asyncio.sleep(0.2)


@pytest.mark.parametrize("n", [4, 8, 16])
async def test_cold_thumbnails_are_all_answered_and_cheap(library, n) -> None:
    client, app, ids = library
    watch = Watch(app.state.media.runner)
    answers = await asyncio.gather(*(client.get("/api/frame", params={"item": ids[i], "t": 1000 + i * 100, "h": 180})
                                     for i in range(n)))
    assert [a.status_code for a in answers] == [200] * n
    assert watch.peak_waiting <= n


async def test_a_thumbnail_is_answered_while_black_bar_detection_cannot_finish(library) -> None:
    """Every detection sample blocks for ever. A thumbnail that waited for detection (as before the fix) never answers."""
    client, app, ids = library
    runner = app.state.media.runner
    real_run, never = runner.run, asyncio.Event()

    async def run(args, **kw):
        if any("cropdetect" in a for a in args):
            await never.wait()
        return await real_run(args, **kw)
    runner.run = run
    try:
        answers = await asyncio.gather(*(client.get("/api/frame", params={"item": ids[i], "t": 1000, "h": 180}, timeout=30)
                                         for i in range(3)))
        assert [a.status_code for a in answers] == [200] * 3
    finally:
        runner.run = real_run


async def test_a_thumbnail_rendered_before_detection_is_replaced_by_a_cropped_one_once_the_answer_is_stored(
        library) -> None:
    client, app, ids = library
    first = await client.get("/api/frame", params={"item": ids[0], "t": 4000, "h": 180})
    await _detections_finished(client, 1)       # the background detection started by the first thumbnail is done
    second = await client.get("/api/frame", params={"item": ids[0], "t": 4000, "h": 180})
    assert first.status_code == second.status_code == 200
    assert first.headers["etag"] != second.headers["etag"]          # the key holds the crop: no stale 304
    assert first.content != second.content


def test_the_thumbnail_height_is_one_named_threshold() -> None:
    assert frames.THUMBNAIL_MAX_HEIGHT >= 240      # the search page asks for 180, the strip builder list for 240
