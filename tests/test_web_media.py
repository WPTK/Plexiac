"""The media web API: stills, previews, memes, strips, clips, the saved gallery, the cache, cancellation and errors.

Sources are generated with FFmpeg's lavfi and registered as items the way plex/sync stores them (media JSON, key `file`).
"""
from __future__ import annotations

import asyncio
import io
import json
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

import httpx
import psutil
import pytest
from PIL import Image

from plexiac import db, settings
from plexiac.config import Config
from plexiac.media import history
from plexiac.media.runner import Busy
from plexiac.web import api_media
from plexiac.web.app import create_app
from test_web_api import FakeCrawler, FakeSearcher

pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]

SECRET = "media-folder-secret"


@pytest.fixture(scope="module")
def media_dir(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp(SECRET)
    for name, size, seconds in (("a.mp4", "640x360", 12), ("big.mp4", "1920x1080", 40)):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"testsrc2=size={size}:rate=25", "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
                        "-g", "25", "-pix_fmt", "yuv420p", str(root / name)], check=True)
    return root


def _add(con: sqlite3.Connection, title: str, file: str, *, show: str | None = None, season=None, episode=None,
         duration_ms: int = 12000) -> int:
    con.execute("INSERT OR IGNORE INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Generated', 'movie')")
    return con.execute(
        "INSERT INTO item(rating_key, library_id, kind, title, show_title, season, episode, duration_ms, media) "
        "VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?)",
        (f"rk-{title}", "episode" if show else "movie", title, show, season, episode, duration_ms,
         json.dumps({"file": file}))).lastrowid


@pytest.fixture
async def env(tmp_path, media_dir):
    cfg = Config(tmp_path / "data", media_dir, "127.0.0.1", 0)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    async with app.router.lifespan_context(app):
        con = app.state.con
        ids = {
            "ok": _add(con, "Pilot", str(media_dir / "a.mp4"), show="Test Show", season=1, episode=2),
            "big": _add(con, "Long", str(media_dir / "big.mp4"), duration_ms=40000),
            "missing": _add(con, "Gone", str(media_dir / "nope.mp4")),
            "climb": _add(con, "Climb", str(media_dir / ".." / ".." / "x.mp4")),
            "outside": _add(con, "Outside", str(tmp_path / "elsewhere.mp4")),
        }
        (tmp_path / "elsewhere.mp4").write_bytes((media_dir / "a.mp4").read_bytes())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=120) as client:
            yield client, app, ids


BOX = {"text": "hello there", "position": "bottom"}


def _img(r: httpx.Response) -> Image.Image:
    return Image.open(io.BytesIO(r.content))


def test_schema_migrates_v1_to_latest(tmp_path):
    con = sqlite3.connect(tmp_path / "old.db")
    con.executescript("BEGIN;" + db.SCHEMA_V1 + "PRAGMA user_version=1;COMMIT;")
    con.close()
    upgraded = db.open_database(tmp_path / "old.db")
    assert upgraded.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    upgraded.execute("SELECT * FROM saved").fetchall()
    upgraded.close()
    fresh = db.open_database(tmp_path / "new.db")
    assert fresh.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    fresh.close()


async def test_frame_etag_and_304(env):
    client, _, ids = env
    r = await client.get("/api/frame", params={"item": ids["ok"], "t": 3000, "h": 180})
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert _img(r).height == 180
    assert r.headers["cache-control"] == "private, max-age=86400"
    assert "x-plexiac-approximate-colour" not in r.headers
    etag = r.headers["etag"]
    again = await client.get("/api/frame", params={"item": ids["ok"], "t": 3000, "h": 180},
                             headers={"If-None-Match": etag})
    assert again.status_code == 304 and again.content == b"" and again.headers["etag"] == etag
    other = await client.get("/api/frame", params={"item": ids["ok"], "t": 3000, "h": 180, "accurate": "false"})
    assert other.status_code == 200 and other.headers["etag"] != etag


async def test_item_media_facts_give_the_frame_rate(env):
    client, _, ids = env
    r = await client.get(f"/api/items/{ids['ok']}/media")
    assert r.status_code == 200
    body = r.json()
    assert body["item_id"] == ids["ok"] and body["fps"] > 0 and body["duration_ms"] > 0
    assert abs(body["frame_ms"] * body["fps"] - 1000) < 1
    assert (await client.get("/api/items/9999/media")).status_code == 404


async def test_frame_validation_and_unknown_item(env):
    client, _, ids = env
    r = await client.get("/api/frame", params={"item": ids["ok"], "t": 0, "h": 50})
    assert r.status_code == 422 and "'h'" in r.json()["error"]
    r = await client.get("/api/frame", params={"item": ids["ok"], "t": -5})
    assert r.status_code == 422 and "'t'" in r.json()["error"]
    r = await client.get("/api/frame", params={"item": ids["ok"]})
    assert r.status_code == 422 and "'t'" in r.json()["error"]
    r = await client.get("/api/frame", params={"item": 9999, "t": 0})
    assert r.status_code == 404 and r.json() == {"error": "That title is gone. Search again.", "code": "title_gone"}


async def test_strip_preview_lists_frame_urls(env):
    client, _, ids = env
    r = await client.get("/api/strip", params={"item": ids["ok"], "t": 6000, "span": 4000, "count": 5})
    assert r.status_code == 200
    body = r.json()
    assert [e["t"] for e in body] == sorted(e["t"] for e in body) and len(body) == 5
    frame = await client.get(body[0]["url"])
    assert frame.status_code == 200 and _img(frame).height == 180
    r = await client.get("/api/strip", params={"item": ids["ok"], "t": 0, "count": 99})
    assert r.status_code == 422


async def test_meme_names_the_characters_no_font_draws(env):
    client, _, ids = env
    r = await client.post("/api/meme", json={"item": ids["ok"], "t": 2000, "boxes": [{"text": "ok 漢字 漢"}]})
    assert r.status_code == 200 and r.headers["x-plexiac-caption-missing"] == "%E6%BC%A2%E5%AD%97"
    r = await client.post("/api/meme", json={"item": ids["ok"], "t": 2000, "boxes": [BOX]})
    assert r.status_code == 200 and "x-plexiac-caption-missing" not in r.headers


async def test_meme(env):
    client, _, ids = env
    r = await client.post("/api/meme", json={"item": ids["ok"], "t": 2000, "boxes": [BOX], "style": {"font": "noto"},
                                              "height": 240})
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and _img(r).height == 240
    r = await client.post("/api/meme", json={"item": ids["ok"], "t": 2000, "boxes": [BOX] * 7})
    assert r.status_code == 422 and "boxes" in r.json()["error"]
    r = await client.post("/api/meme", json={"item": ids["ok"], "t": 2000, "boxes": [{"text": "x" * 301}]})
    assert r.status_code == 422 and "boxes.0.text" in r.json()["error"]
    r = await client.post("/api/meme", json={"item": ids["ok"], "t": 2000, "style": {"fill": "red"}})
    assert r.status_code == 422 and "style.fill" in r.json()["error"]


async def test_strip_image(env):
    client, _, ids = env
    panels = [{"item": ids["ok"], "t": 1000, "boxes": [BOX]}, {"item": ids["ok"], "t": 5000, "boxes": []}]
    r = await client.post("/api/strip", json={"panels": panels, "width": 400})
    assert r.status_code == 200 and _img(r).width == 400 and _img(r).height > 2 * 200
    for bad in (panels[:1], panels * 3):
        r = await client.post("/api/strip", json={"panels": bad})
        assert r.status_code == 422 and "panels" in r.json()["error"]


async def test_a_strip_panel_that_fails_answers_like_a_single_picture_would(env):
    """One panel's failure is the answer for the whole strip, as its own error, never a 500."""
    client, _, ids = env
    panels = [{"item": ids["ok"], "t": 1000, "boxes": []}, {"item": 987654, "t": 1000, "boxes": []}]
    r = await client.post("/api/strip", json={"panels": panels})
    assert (r.status_code, r.json()) == (404, {"error": "That title is gone. Search again.", "code": "title_gone"})
    r = await client.get("/api/strip", params={"item": 987654, "t": 0})
    assert r.status_code == 404


@pytest.mark.parametrize("fmt,mime", [("mp4", "video/mp4"), ("webp", "image/webp"), ("gif", "image/gif")])
async def test_clip_in_each_format(env, fmt, mime):
    client, _, ids = env
    r = await client.post("/api/clip", json={"item": ids["ok"], "start": 2000, "end": 4000, "format": fmt,
                                              "preset": "small", "boxes": [BOX]})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == mime and len(r.content) > 500
    assert int(r.headers["x-plexiac-attempts"]) >= 1 and r.headers["x-plexiac-over-budget"] in ("0", "1")
    disposition = r.headers["content-disposition"]
    assert f"Test Show S01E02 Pilot 00m02s.{fmt}" in disposition
    assert SECRET not in disposition


async def test_clip_errors(env):
    client, _, ids = env
    base = {"item": ids["ok"], "start": 0, "end": 9000, "format": "gif", "preset": "small"}
    r = await client.post("/api/clip", json=base)
    assert r.status_code == 422 and "8 seconds" in r.json()["error"]
    r = await client.post("/api/clip", json={**base, "end": 0})
    assert r.status_code == 422 and "after the start" in r.json()["error"]
    r = await client.post("/api/clip", json={**base, "format": "avi"})
    assert r.status_code == 422 and "format" in r.json()["error"]
    r = await client.post("/api/clip", json={**base, "preset": "huge", "end": 2000})
    assert r.status_code == 422 and "preset" in r.json()["error"]


async def test_saved_from_json_and_multipart(env):
    client, app, ids = env
    r = await client.post("/api/saved", json={"from": "meme", "item": ids["ok"], "t": 2000, "boxes": [BOX]})
    assert r.status_code == 201, r.text
    meme = r.json()
    assert meme["kind"] == "meme" and meme["title"] == "Test Show S01E02 Pilot" and meme["thumb_url"]
    assert meme["params"]["t"] == 2000 and meme["mime"] == "image/jpeg"
    r = await client.post("/api/saved", json={"from": "clip", "title": "My clip", "item": ids["ok"], "start": 1000,
                                              "end": 3000, "format": "mp4", "preset": "small"})
    assert r.status_code == 201, r.text
    clip = r.json()
    assert clip["title"] == "My clip" and clip["mime"] == "video/mp4" and clip["thumb_url"]
    png = io.BytesIO()
    Image.new("RGB", (40, 30), "#336699").save(png, "PNG")
    r = await client.post("/api/saved", data={"kind": "strip", "title": "Upload", "item": str(ids["ok"]),
                                              "params": json.dumps({"t": 40})},
                          files={"file": ("x.png", png.getvalue(), "image/png")})
    assert r.status_code == 201, r.text
    upload = r.json()
    assert upload["params"] == {"t": 40} and upload["item"] == ids["ok"]

    listing = (await client.get("/api/saved", params={"limit": 2})).json()
    assert [e["id"] for e in listing["items"]] == [upload["id"], clip["id"]]
    assert listing["next_before"] == clip["id"]
    rest = (await client.get("/api/saved", params={"limit": 2, "before": listing["next_before"]})).json()
    assert [e["id"] for e in rest["items"]] == [meme["id"]] and rest["next_before"] is None

    assert (await client.get(f"/api/saved/{clip['id']}")).json()["id"] == clip["id"]
    f = await client.get(clip["file_url"])
    assert f.status_code == 200 and f.headers["content-type"] == "video/mp4" and len(f.content) > 500
    t = await client.get(upload["thumb_url"])
    assert t.status_code == 200 and t.headers["content-type"] == "image/jpeg"
    assert (await client.get(clip["thumb_url"])).status_code == 200      # the poster frame
    assert "path" not in json.dumps(listing)

    assert (await client.delete(f"/api/saved/{upload['id']}")).status_code == 204
    assert (await client.delete(f"/api/saved/{upload['id']}")).status_code == 404
    assert (await client.get(f"/api/saved/{upload['id']}/file")).status_code == 404
    assert not list((app.state.media.cfg.saved_dir).glob(f"{upload['id']}.*"))


async def test_saved_rejections(env):
    client, _, ids = env
    r = await client.post("/api/saved", data={"kind": "meme"}, files={"file": ("x.html", b"<b>", "text/html")})
    assert r.status_code == 415
    r = await client.post("/api/saved", data={"kind": "meme"}, files={"file": ("x.png", b"not an image", "image/png")})
    assert r.status_code == 422
    r = await client.post("/api/saved", data={"kind": "poster"}, files={"file": ("x.png", b"x", "image/png")})
    assert r.status_code == 422 and "kind" in r.json()["error"]
    r = await client.post("/api/saved", json={"from": "gif"})
    assert r.status_code == 422 and "from" in r.json()["error"]
    r = await client.post("/api/saved", json={"from": "meme", "item": ids["ok"]})
    assert r.status_code == 422 and "'t'" in r.json()["error"]
    r = await client.post("/api/saved", content=b"x", headers={"content-type": "text/plain"})
    assert r.status_code == 415
    assert (await client.get("/api/saved/999")).status_code == 404
    assert (await client.get("/api/saved/999/thumb")).status_code == 404


async def test_a_saved_entry_whose_thumbnail_file_is_gone_answers_404(env):
    client, app, ids = env
    r = await client.post("/api/saved", json={"from": "meme", "item": ids["ok"], "t": 2000, "boxes": [BOX]})
    assert r.status_code == 201, r.text
    url = r.json()["thumb_url"]
    assert (await client.get(url)).status_code == 200
    con = app.state.con_factory()
    try:
        history.thumb(con, app.state.media.cfg, r.json()["id"]).unlink()
    finally:
        con.close()
    gone = await client.get(url)
    assert gone.status_code == 404 and "no frame" in gone.json()["error"]


async def test_upload_over_the_limit(env, monkeypatch):
    client, *_ = env
    monkeypatch.setattr(api_media, "UPLOAD_LIMIT", 100)
    png = io.BytesIO()
    Image.new("RGB", (60, 60), "#336699").save(png, "PNG")
    r = await client.post("/api/saved", data={"kind": "meme"}, files={"file": ("x.png", png.getvalue(), "image/png")})
    assert r.status_code == 413


async def test_cache_info_clear_and_limits(env):
    client, _, ids = env
    await client.get("/api/frame", params={"item": ids["ok"], "t": 1000})
    await client.post("/api/saved", json={"from": "meme", "item": ids["ok"], "t": 1000})
    info = (await client.get("/api/cache")).json()
    assert info["usage"]["entries"] >= 1 and info["usage"]["cap"] == 5000 * 1024 * 1024
    assert info["entries"][0]["kind"] in ("still", "preview") and "path" not in info["entries"][0]
    assert {"running", "waiting", "completed"} <= set(info["runner"])
    assert (await client.post("/api/cache/clear")).json()["removed"] >= 1
    assert (await client.get("/api/cache")).json()["usage"]["entries"] == 0
    assert len((await client.get("/api/saved")).json()["items"]) == 1       # saved items are untouched
    limits = (await client.get("/api/media/limits")).json()
    assert {p["name"] for p in limits["presets"]} == {"discord", "universal", "small", "full"}
    assert limits["clip_max_s"] == {"gif": 8, "webp": 10, "mp4": 20} and limits["runner"]["workers"] == 3


async def test_missing_and_unsafe_files_fail_cleanly(env):
    client, _, ids = env
    for name, status in (("missing", 404), ("climb", 409), ("outside", 409)):
        for r in (await client.get("/api/frame", params={"item": ids[name], "t": 0}),
                  await client.post("/api/meme", json={"item": ids[name], "t": 0}),
                  await client.post("/api/clip", json={"item": ids[name], "start": 0, "end": 1000, "format": "mp4"})):
            assert r.status_code == status, (name, r.text)
            assert "error" in r.json() and SECRET not in r.text and "Traceback" not in r.text
            assert ".mp4" not in r.text and "elsewhere" not in r.text


async def test_busy_is_429_and_failures_are_plain(env, monkeypatch):
    client, _, ids = env

    async def busy(*a, **k):
        raise Busy()
    monkeypatch.setattr(api_media.frames, "still", busy)
    r = await client.get("/api/frame", params={"item": ids["ok"], "t": 0})
    assert r.status_code == 429 and r.headers["retry-after"] == "2"

    from plexiac.media.runner import FFmpegError

    async def broken(*a, **k):
        raise FFmpegError(1, f"boom {SECRET}", ["ffmpeg", "-i", "<input>"])

    async def slow(*a, **k):
        raise FFmpegError(-1, "timeout", [])
    monkeypatch.setattr(api_media.frames, "still", broken)
    r = await client.get("/api/frame", params={"item": ids["ok"], "t": 0})
    assert r.status_code == 502 and SECRET not in r.text and "ffmpeg" not in r.text
    monkeypatch.setattr(api_media.frames, "still", slow)
    assert (await client.get("/api/frame", params={"item": ids["ok"], "t": 0})).status_code == 504


def _ffmpeg_children() -> list[psutil.Process]:
    return [p for p in psutil.Process().children(recursive=True) if "ffmpeg" in p.name().lower()]


async def test_disconnect_mid_clip_stops_ffmpeg_and_leaves_no_scratch(env):
    _, app, ids = env
    await app.state.media_selftest          # its short-lived FFmpeg process must not look like the clip
    con = app.state.con
    settings.set(con, "auto_crop", False)
    settings.set(con, "clip_max_s", {"gif": 8, "webp": 10, "mp4": 40})
    body = json.dumps({"item": ids["big"], "start": 0, "end": 30000, "format": "mp4", "preset": "full"}).encode()
    inbox: asyncio.Queue = asyncio.Queue()
    inbox.put_nowait({"type": "http.request", "body": body, "more_body": False})
    sent: list[dict] = []

    async def receive():
        return await inbox.get()

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "path": "/api/clip", "raw_path": b"/api/clip", "query_string": b"", "scheme": "http",
             "headers": [(b"host", b"test"), (b"content-type", b"application/json"),
                             (b"content-length", str(len(body)).encode())],
             "server": ("test", 80), "client": ("test", 1)}
    call = asyncio.create_task(app(scope, receive, send))
    deadline = time.monotonic() + 30
    while not _ffmpeg_children() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert _ffmpeg_children(), "the clip never started"
    inbox.put_nowait({"type": "http.disconnect"})
    await asyncio.wait_for(call, 30)
    assert sent[0]["status"] == 499
    assert _ffmpeg_children() == []
    tmp = app.state.media.tmp_dir
    assert not tmp.exists() or not any(tmp.iterdir())
    cache = app.state.media.cache.directory
    assert not [p for p in cache.rglob("*") if p.is_file() and p.name.startswith(".tmp")]
    assert app.state.media.runner.stats()["running"] == 0
