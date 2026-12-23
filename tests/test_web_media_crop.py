"""The editor's black-bar control through the public routes: read the answer, never crop, detect again."""
from __future__ import annotations

import asyncio
import io
import json
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image

from plexiac import settings
from plexiac.config import Config
from plexiac.media import frames, probe
from plexiac.web.app import create_app
from test_web_api import FakeCrawler, FakeSearcher
from test_web_media import _add, _ffmpeg_children

pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]


@pytest.fixture(scope="module")
def bars_dir(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("bars")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x160:rate=25",
                    "-t", "6", "-vf", "pad=320:240:0:40:black", "-c:v", "libx264", "-preset", "ultrafast", "-g", "25",
                    "-pix_fmt", "yuv420p", str(root / "bars.mp4")], check=True)
    return root


def _app(tmp_path, bars_dir):
    cfg = Config(tmp_path / "data", bars_dir, "127.0.0.1", 0)
    return create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120)


def _height(r: httpx.Response) -> int:
    return Image.open(io.BytesIO(r.content)).height


def _aspect(r: httpx.Response) -> float:
    width, height = Image.open(io.BytesIO(r.content)).size
    return width / height


def _stored(app, item):
    row = app.state.con.execute("SELECT crop FROM probe WHERE item_id = ?", (item,)).fetchone()
    return row["crop"] if row else None


async def test_never_crop_returns_an_uncropped_frame_and_survives_a_restart(tmp_path, bars_dir):
    app = _app(tmp_path, bars_dir)
    async with app.router.lifespan_context(app):
        item = _add(app.state.con, "Bars", str(bars_dir / "bars.mp4"))
        async with _client(app) as client:
            assert (await client.get(f"/api/items/{item}/crop")).json()["state"] == "unknown"
            meme = {"item": item, "t": 2000, "boxes": [], "height": 240}
            cropped = await client.post("/api/meme", json=meme)
            assert cropped.status_code == 200 and _height(cropped) == 160
            assert _aspect(cropped) == 2.0, "320x160 once the bars are gone"
            state = (await client.get(f"/api/items/{item}/crop")).json()
            assert state == {"state": "cropped", "width": 320, "height": 160}
            r = await client.put(f"/api/items/{item}/crop", json={"mode": "never"})
            assert r.status_code == 200 and r.json()["state"] == "uncropped"
            assert _stored(app, item) == ""
            assert _aspect(await client.post("/api/meme", json=meme)) == pytest.approx(4 / 3, abs=0.01)
    again = _app(tmp_path, bars_dir)
    async with again.router.lifespan_context(again), _client(again) as client:
        assert (await client.get(f"/api/items/{item}/crop")).json()["state"] == "uncropped"
        assert _aspect(await client.post("/api/meme", json=meme)) == pytest.approx(4 / 3, abs=0.01)


async def test_detect_again_replaces_the_stored_answer(tmp_path, bars_dir):
    app = _app(tmp_path, bars_dir)
    async with app.router.lifespan_context(app):
        item = _add(app.state.con, "Bars", str(bars_dir / "bars.mp4"))
        async with _client(app) as client:
            await client.put(f"/api/items/{item}/crop", json={"mode": "never"})
            r = await client.put(f"/api/items/{item}/crop", json={"mode": "detect"})
            assert r.json() == {"state": "cropped", "width": 320, "height": 160}
            assert _stored(app, item) == "320:160:0:40"


async def test_the_state_is_off_when_auto_crop_is_off(tmp_path, bars_dir):
    app = _app(tmp_path, bars_dir)
    async with app.router.lifespan_context(app):
        item = _add(app.state.con, "Bars", str(bars_dir / "bars.mp4"))
        settings.set(app.state.con, "auto_crop", False)
        async with _client(app) as client:
            r = await client.get(f"/api/items/{item}/crop")
            assert r.json() == {"state": "off", "width": None, "height": None}


async def test_the_crop_routes_check_their_input(tmp_path, bars_dir):
    app = _app(tmp_path, bars_dir)
    async with app.router.lifespan_context(app), _client(app) as client:
        r = await client.put("/api/items/1/crop", json={"mode": "sometimes"})
        assert r.status_code == 422 and "mode" in r.json()["error"]
        assert (await client.get("/api/items/9999/crop")).status_code == 404
        assert (await client.put("/api/items/9999/crop", json={"mode": "never"})).status_code == 404
        r = await client.put("/api/items/99999999999999999999/crop", json={"mode": "never"})
        assert r.status_code in (404, 422)


async def test_a_client_that_leaves_stops_detect_again(tmp_path, bars_dir):
    app = _app(tmp_path, bars_dir)
    async with app.router.lifespan_context(app):
        item = _add(app.state.con, "Bars", str(bars_dir / "bars.mp4"))
        await app.state.media_selftest
        body = json.dumps({"mode": "detect"}).encode()
        inbox: asyncio.Queue = asyncio.Queue()
        inbox.put_nowait({"type": "http.request", "body": body, "more_body": False})
        sent: list[dict] = []

        async def receive():
            return await inbox.get()

        async def send(message):
            sent.append(message)

        path = f"/api/items/{item}/crop"
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "PUT",
                 "path": path, "raw_path": path.encode(), "query_string": b"", "scheme": "http",
                 "headers": [(b"host", b"test"), (b"content-type", b"application/json"),
                             (b"content-length", str(len(body)).encode())],
                 "server": ("test", 80), "client": ("test", 1)}
        call = asyncio.create_task(app(scope, receive, send))
        deadline = time.monotonic() + 30
        while not _ffmpeg_children() and not call.done() and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        inbox.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(call, 30)
        assert _ffmpeg_children() == []
        assert app.state.media.runner.stats()["running"] == 0


async def test_a_piece_saved_before_the_answer_changed_is_not_handed_back(tmp_path, bars_dir):
    app = _app(tmp_path, bars_dir)
    async with app.router.lifespan_context(app):
        item = _add(app.state.con, "Bars", str(bars_dir / "bars.mp4"))
        async with _client(app) as client:
            body = {"from": "meme", "item": item, "t": 2000, "boxes": [], "height": 240}
            first = await client.post("/api/saved", json=body)
            assert first.status_code == 201, first.text
            assert (await client.put(f"/api/items/{item}/crop", json={"mode": "never"})).status_code == 200
            after = await client.post("/api/saved", json=body)
            assert after.status_code == 201 and after.json()["id"] != first.json()["id"], after.text
            again = await client.post("/api/saved", json=body)
            assert again.status_code == 200 and again.json()["id"] == after.json()["id"], again.text


def _save_body(item: int) -> dict:
    return {"from": "meme", "item": item, "t": 2000, "boxes": [], "height": 240}


async def test_a_save_still_rendering_when_the_answer_changes_is_not_handed_back(tmp_path, bars_dir, monkeypatch):
    app = _app(tmp_path, bars_dir)
    rendered, release = asyncio.Event(), asyncio.Event()
    real = frames.still

    async def slow(*args, **kwargs):
        result = await real(*args, **kwargs)
        if not rendered.is_set():
            rendered.set()
            await release.wait()
        return result

    async with app.router.lifespan_context(app):
        item = _add(app.state.con, "Bars", str(bars_dir / "bars.mp4"))
        async with _client(app) as client:
            monkeypatch.setattr(frames, "still", slow)
            saving = asyncio.ensure_future(client.post("/api/saved", json=_save_body(item)))
            await asyncio.wait_for(rendered.wait(), 60)
            assert (await client.put(f"/api/items/{item}/crop", json={"mode": "never"})).status_code == 200
            release.set()
            first = await saving
            assert first.status_code == 201, first.text
            after = await client.post("/api/saved", json=_save_body(item))
            assert after.status_code == 201 and after.json()["id"] != first.json()["id"], after.text


async def test_a_save_made_while_the_answer_is_changing_is_not_handed_back(tmp_path, bars_dir, monkeypatch):
    app = _app(tmp_path, bars_dir)
    entered, release = asyncio.Event(), asyncio.Event()
    real = probe.set_crop

    async def slow(*args, **kwargs):
        entered.set()
        await release.wait()
        return await real(*args, **kwargs)

    async with app.router.lifespan_context(app):
        item = _add(app.state.con, "Bars", str(bars_dir / "bars.mp4"))
        async with _client(app) as client:
            monkeypatch.setattr(probe, "set_crop", slow)
            changing = asyncio.ensure_future(client.put(f"/api/items/{item}/crop", json={"mode": "never"}))
            await asyncio.wait_for(entered.wait(), 60)
            first = await client.post("/api/saved", json=_save_body(item))
            assert first.status_code == 201, first.text
            release.set()
            assert (await changing).status_code == 200
            after = await client.post("/api/saved", json=_save_body(item))
            assert after.status_code == 201 and after.json()["id"] != first.json()["id"], after.text
