# ruff: noqa: F811
"""Fixes from the milestone 2 release-gate review: bounded uploads, safe images, clamped settings, single flight,
cache pins, the saved cap, scratch clean-up and the runner's priority handling. Real FFmpeg is used only where noted."""
from __future__ import annotations

import asyncio
import io
import json
import os
import struct
import sys
import threading
import time
import zlib
from pathlib import Path

import psutil
import pytest
from PIL import Image

from plexiac import db, settings
from plexiac.config import Config
from plexiac.media import caption, history, imagesafe, knobs, runner
from plexiac.media.cache import DiskCache
from plexiac.media.flight import Flights
from plexiac.media.runner import Cancelled
from plexiac.web import api_media, media_wiring
from plexiac.web.app import create_app
from test_media_frames import make_ctx, sources  # noqa: F401  (a pytest fixture)
from test_web_api import FakeCrawler, FakeSearcher
from test_web_media import env, media_dir  # noqa: F401  (pytest fixtures)

BOUNDARY = "xyzBOUNDARY"


# --- settings ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("name", "value"), [
    ("ffmpeg_workers", 0), ("ffmpeg_workers", 9), ("ffmpeg_threads", 100000), ("ffmpeg_threads", 0),
    ("still_timeout_s", 4), ("still_timeout_s", 121), ("clip_timeout_s", 9), ("clip_timeout_s", 601),
    ("cache_cap_mb", 99), ("cache_cap_mb", 10**9), ("still_height", 89), ("still_height", 1081),
    ("tonemap", "gamma"), ("saved_cap_mb", 49), ("saved_cap_mb", 200_001),
    ("clip_max_s", {"gif": 8, "webp": 10}), ("clip_max_s", {"gif": 8, "webp": 10, "mp4": 61}),
    ("clip_max_s", {"gif": 0, "webp": 10, "mp4": 20}), ("clip_max_s", {"gif": 8, "webp": 10, "mp4": 20, "avi": 5}),
    ("clip_max_s", {"gif": "8", "webp": 10, "mp4": 20}),
])
def test_media_settings_outside_their_bounds_are_refused(con, name, value) -> None:
    with pytest.raises(ValueError):
        settings.set(con, name, value)


@pytest.mark.parametrize(("name", "value"), [
    ("ffmpeg_workers", 1), ("ffmpeg_workers", 8), ("ffmpeg_threads", 16), ("still_timeout_s", 5),
    ("clip_timeout_s", 600), ("cache_cap_mb", 100), ("cache_cap_mb", 200_000), ("still_height", 90),
    ("still_height", 1080), ("tonemap", "mobius"), ("auto_crop", False), ("saved_cap_mb", 50),
    ("clip_max_s", {"gif": 1, "webp": 60, "mp4": 30.5}),
])
def test_media_settings_inside_their_bounds_are_stored(con, name, value) -> None:
    settings.set(con, name, value)
    assert settings.get(con, name) == value


def test_media_settings_of_the_wrong_kind_are_refused(con) -> None:
    for name, value in (("auto_crop", 1), ("ffmpeg_workers", True), ("tonemap", 3), ("clip_max_s", [8, 10, 20])):
        with pytest.raises((TypeError, ValueError)):
            settings.set(con, name, value)


def _store_raw(con, name, value) -> None:
    con.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("setting:" + name, json.dumps(value)))


def test_the_media_code_clamps_a_stored_bad_value(con) -> None:
    for name, raw, expected in (("ffmpeg_workers", 0, 1), ("ffmpeg_threads", 100000, 16), ("cache_cap_mb", 10**9, 200_000),
                                ("clip_timeout_s", -5, 10), ("still_height", 99999, 1080), ("saved_cap_mb", 0, 50),
                                ("tonemap", "gamma", "hable"), ("auto_crop", "yes", True), ("ffmpeg_threads", "many", 4),
                                ("ffmpeg_threads", float("nan"), 4)):
        _store_raw(con, name, raw)
        assert knobs.get(con, name) == expected, name
    _store_raw(con, "clip_max_s", {"gif": 10**6, "webp": "x", "mp4": 0})
    assert knobs.get(con, "clip_max_s") == {"gif": 60, "webp": 10, "mp4": 1}
    _store_raw(con, "clip_max_s", "nonsense")
    assert knobs.get(con, "clip_max_s") == settings.DEFAULTS["clip_max_s"]


async def test_start_up_survives_bad_stored_media_settings(tmp_path, media_dir) -> None:
    cfg = Config(tmp_path / "data", media_dir, "127.0.0.1", 0, None, None)
    first = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    async with first.router.lifespan_context(first):
        _store_raw(first.state.con, "ffmpeg_workers", 0)
        _store_raw(first.state.con, "cache_cap_mb", 10**9)
    again = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    async with again.router.lifespan_context(again):
        assert again.state.media.runner.workers == 1
        assert again.state.media.cache.cap_bytes == 200_000 * 1024 * 1024


# --- images -----------------------------------------------------------------------------------------------------

def _png(width: int, height: int) -> bytes:
    """A valid, tiny PNG that claims a huge canvas (all rows are zeros)."""
    comp = zlib.compressobj(9)
    row = b"\0" * (4 * width + 1)
    data = b"".join(comp.compress(row) for _ in range(height)) + comp.flush()

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", data) + chunk(b"IEND", b""))


@pytest.fixture(scope="module")
def bomb() -> bytes:
    return _png(13000, 13000)


class _PeakRss:
    def __enter__(self):
        self.proc = psutil.Process()
        self.base = self.peak = self.proc.memory_info().rss
        self._stop = False
        self._thread = threading.Thread(target=self._run)
        self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop:
            self.peak = max(self.peak, self.proc.memory_info().rss)
            time.sleep(0.005)

    def __exit__(self, *exc) -> None:
        self._stop = True
        self._thread.join()

    @property
    def grew_mb(self) -> float:
        return (self.peak - self.base) / 2**20


def test_a_decompression_bomb_makes_no_thumbnail_and_costs_no_memory(tmp_path, bomb) -> None:
    with _PeakRss() as rss:
        made = history._thumbnail(bomb, tmp_path / "t.jpg")
    assert made is False and not (tmp_path / "t.jpg").exists()
    assert rss.grew_mb < 150, rss.grew_mb


def test_the_upload_check_refuses_a_bomb_without_decoding_it(bomb) -> None:
    with _PeakRss() as rss, pytest.raises(ValueError, match="too large"):
        api_media._check_image(bomb, "image/png")
    assert rss.grew_mb < 150, rss.grew_mb


def test_caption_inputs_go_through_the_same_check(tmp_path, bomb) -> None:
    path = tmp_path / "bomb.png"
    path.write_bytes(bomb)
    with pytest.raises(imagesafe.ImageTooLarge):
        caption.open_image(path)
    with pytest.raises(imagesafe.ImageTooLarge):
        imagesafe.open_image_safely(_png(20000, 10))        # few pixels but an absurd side


def test_an_ordinary_picture_still_opens_and_a_thumbnail_is_small(tmp_path) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (1600, 900), (10, 20, 30)).save(buf, "JPEG")
    assert history._thumbnail(buf.getvalue(), tmp_path / "t.jpg")
    with Image.open(tmp_path / "t.jpg") as thumb:
        assert max(thumb.size) <= 320


# --- runner priority --------------------------------------------------------------------------------------------

def test_no_preexec_fn_on_posix(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert runner._process_kwargs(True) == {}


def test_priority_is_lowered_after_the_spawn_and_a_failure_is_ignored(monkeypatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "PRIO_PROCESS", 0, raising=False)
    monkeypatch.setattr(os, "setpriority", lambda *a: calls.append(a), raising=False)
    runner._lower_priority(1234)
    assert calls == [(0, 1234, 10)]

    def refuse(*a):
        raise PermissionError

    monkeypatch.setattr(os, "setpriority", refuse, raising=False)
    runner._lower_priority(1234)             # no exception


# --- cache pins -------------------------------------------------------------------------------------------------

@pytest.fixture
def cache(tmp_path) -> DiskCache:
    db_path = tmp_path / "plexiac.db"
    db.open_database(db_path).close()
    return DiskCache(lambda: db.connect(db_path), tmp_path / "cache", 250)


def test_evict_and_clear_skip_pinned_entries(cache) -> None:
    keep = cache.put("aa" + "0" * 62, "still", b"x" * 100, ".jpg")
    other = cache.put("bb" + "0" * 62, "still", b"y" * 100, ".jpg")
    with cache.pinned("aa" + "0" * 62):
        cache.cap_bytes = 1
        cache.evict()
        assert keep.is_file() and not other.is_file()
        assert cache.clear() == 0 and keep.is_file()
    cache._sweep.join(5)                      # the last unpin ran one eviction pass: the cache was over its cap
    assert not keep.is_file() and cache.clear() == 0


def test_pinning_a_missing_entry_fails(cache) -> None:
    assert cache.pin("cc" + "0" * 62) is False
    with pytest.raises(KeyError), cache.pinned("cc" + "0" * 62):
        pass


def test_a_file_that_cannot_be_deleted_does_not_stop_eviction(cache, monkeypatch) -> None:
    cache.cap_bytes = 10**6
    stuck = cache.put("aa" + "0" * 62, "still", b"x" * 100, ".jpg")
    cache.put("bb" + "0" * 62, "still", b"y" * 100, ".jpg")
    cache.put("cc" + "0" * 62, "still", b"z" * 100, ".jpg")
    real = Path.unlink

    def unlink(self, *a, **kw):
        if self == stuck:
            raise PermissionError("in use")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", unlink)
    cache.cap_bytes = 150
    cache.evict()                                  # no exception; the stuck file keeps its row for next time
    assert stuck.is_file()
    assert cache.usage()["entries"] >= 1
    cache.cap_bytes = 10
    assert cache.clear() >= 0


# --- single flight ----------------------------------------------------------------------------------------------

async def test_waiters_for_one_key_share_one_piece_of_work() -> None:
    flights, runs = Flights(), []

    async def work():
        runs.append(1)
        await asyncio.sleep(0.1)
        return "done"

    assert await asyncio.gather(*(flights.run("k", work) for _ in range(5))) == ["done"] * 5
    assert runs == [1] and flights.active() == 0


async def test_a_failure_reaches_every_waiter() -> None:
    flights = Flights()

    async def work():
        await asyncio.sleep(0.05)
        raise FileNotFoundError("boom")

    results = await asyncio.gather(*(flights.run("k", work) for _ in range(3)), return_exceptions=True)
    assert all(isinstance(r, FileNotFoundError) for r in results)


async def test_one_waiter_leaving_keeps_the_work_and_the_last_one_stops_it() -> None:
    flights, state = Flights(), {"cancelled": False}

    async def work():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    one, two = asyncio.Event(), asyncio.Event()
    a = asyncio.ensure_future(flights.run("k", work, one))
    b = asyncio.ensure_future(flights.run("k", work, two))
    await asyncio.sleep(0.05)
    one.set()
    with pytest.raises(Cancelled):
        await a
    assert state["cancelled"] is False and flights.active() == 1
    two.set()
    with pytest.raises(Cancelled):
        await b
    assert state["cancelled"] is True and flights.active() == 0


async def test_cancelling_the_task_of_the_last_waiter_stops_the_work() -> None:
    flights, state = Flights(), {"cancelled": False}

    async def work():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    task = asyncio.ensure_future(flights.run("k", work))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state["cancelled"] is True and flights.active() == 0


# --- the saved gallery ------------------------------------------------------------------------------------------

@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(data_dir=tmp_path / "data", media_root=tmp_path / "media", host="127.0.0.1", port=1,
                  plex_url=None, plex_token=None)


def test_a_full_gallery_removes_the_oldest_to_make_room_and_keeps_the_new_one(con, cfg) -> None:
    settings.set(con, "saved_cap_mb", 50)
    big = b"\0" * (26 * 1024 * 1024)
    history.save(con, cfg, kind="clip", title="one", item_id=None, params={}, data=big, mime="video/mp4")
    second = history.save(con, cfg, kind="clip", title="two", item_id=None, params={}, data=big, mime="video/mp4")
    assert [e["id"] for e in history.listing(con)] == [second]
    assert [p.name for p in cfg.saved_dir.iterdir()] == [f"{second}.mp4"]             # the old row and its file are gone
    assert history.usage(con) == {"bytes": len(big), "entries": 1, "cap": 50 * 1024 * 1024}
    assert history.get(con, cfg, second)[0]["title"] == "two" and history.get(con, cfg, second)[1].exists()


def test_the_oldest_go_first_and_only_as_many_as_needed(con, cfg) -> None:
    settings.set(con, "saved_cap_mb", 50)
    chunk = b"\0" * (20 * 1024 * 1024)
    ids = [history.save(con, cfg, kind="clip", title=str(i), item_id=None, params={}, data=chunk, mime="video/mp4")
           for i in range(2)]
    third = history.save(con, cfg, kind="clip", title="2", item_id=None, params={}, data=chunk, mime="video/mp4")
    assert [e["id"] for e in history.listing(con)] == [third, ids[1]]              # one removal made room for 20 MB


def test_a_file_larger_than_the_whole_cap_is_refused_and_nothing_is_removed(con, cfg) -> None:
    settings.set(con, "saved_cap_mb", 50)
    kept = history.save(con, cfg, kind="meme", title="s", item_id=None, params={}, data=b"\0" * 1000, mime="image/jpeg")
    with pytest.raises(ValueError, match="larger than the saved limit"):
        history.save(con, cfg, kind="clip", title="h", item_id=None, params={}, data=b"\0" * (51 * 1024 * 1024),
                     mime="video/mp4")
    assert [e["id"] for e in history.listing(con)] == [kept]
    assert history.get(con, cfg, kept)[1].exists()
    assert not [p for p in cfg.saved_dir.iterdir() if p.name.startswith(".pending")]


def test_pruning_a_meme_removes_its_thumbnail_and_keeps_the_entry_being_written(con, cfg) -> None:
    settings.set(con, "saved_cap_mb", 50)
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (200, 30, 30)).save(buf, "JPEG")
    meme = history.save(con, cfg, kind="meme", title="m", item_id=None, params={}, data=buf.getvalue(),
                        mime="image/jpeg")
    assert any(p.name == f"{meme}.thumb.jpg" for p in cfg.saved_dir.iterdir())              # the thumbnail exists
    big = b"\0" * (50 * 1024 * 1024 - 100)
    only = history.save(con, cfg, kind="clip", title="c", item_id=None, params={}, data=big, mime="video/mp4")
    assert [e["id"] for e in history.listing(con)] == [only]
    assert not [p for p in cfg.saved_dir.iterdir() if p.name.endswith(".thumb.jpg")]       # the meme's thumbnail went too
    assert history.get(con, cfg, only)[1].exists()


def test_save_with_reuse_returns_the_existing_entry_inside_the_transaction(con, cfg) -> None:
    params = {"t": 1, "boxes": []}
    first = history.save(con, cfg, kind="meme", title="a", item_id=7, params=params, data=b"\0" * 10,
                         mime="image/jpeg", reuse=True)
    again = history.save(con, cfg, kind="meme", title="a", item_id=7, params=params, data=b"\0" * 10,
                         mime="image/jpeg", reuse=True)
    assert again == first and len(history.listing(con)) == 1
    assert sorted(p.name for p in cfg.saved_dir.iterdir()) == [f"{first}.jpg"]


def test_find_same_matches_kind_item_and_params(con, cfg) -> None:
    saved = history.save(con, cfg, kind="meme", title="a", item_id=7, params={"t": 1, "boxes": []}, data=b"\0" * 10,
                         mime="image/jpeg")
    assert history.find_same(con, kind="meme", item_id=7, params={"t": 1, "boxes": []})["id"] == saved
    assert history.find_same(con, kind="strip", item_id=7, params={"t": 1, "boxes": []}) is None
    assert history.find_same(con, kind="meme", item_id=8, params={"t": 1, "boxes": []}) is None
    assert history.find_same(con, kind="meme", item_id=7, params={"t": 2, "boxes": []}) is None


def test_a_failed_insert_cleans_up_the_files(con, cfg, monkeypatch) -> None:
    real = db.transaction.__exit__

    def failing_commit(self, exc_type, exc, tb):
        if exc_type is None:
            self.con.execute("ROLLBACK")
            raise sqlite3_error()
        return real(self, exc_type, exc, tb)

    def sqlite3_error():
        import sqlite3
        return sqlite3.OperationalError("disk full")

    monkeypatch.setattr(db.transaction, "__exit__", failing_commit)
    buf = io.BytesIO()
    Image.new("RGB", (64, 64)).save(buf, "JPEG")
    with pytest.raises(Exception, match="disk full"):
        history.save(con, cfg, kind="meme", title="x", item_id=None, params={}, data=buf.getvalue(), mime="image/jpeg")
    assert list(cfg.saved_dir.iterdir()) == []


async def test_a_slow_save_neither_blocks_the_loop_nor_holds_the_writer(tmp_path, sources, monkeypatch) -> None:
    ctx, item = make_ctx(tmp_path, sources["h264"])
    from plexiac.media import frames
    await frames.still(ctx, item, 1000, height=100)                         # warm the cache: the next one is a hit
    real_thumbnail = history._thumbnail

    def slow_thumbnail(source, target):
        time.sleep(1.2)                                                     # a fake slow writer
        return real_thumbnail(source, target)

    monkeypatch.setattr(history, "_thumbnail", slow_thumbnail)
    buf = io.BytesIO()
    Image.new("RGB", (64, 64)).save(buf, "JPEG")
    con = ctx.connect()
    saving = asyncio.ensure_future(asyncio.to_thread(history.save, con, ctx.cfg, kind="meme", title="x", item_id=None,
                                                     params={}, data=buf.getvalue(), mime="image/jpeg"))
    await asyncio.sleep(0.2)
    gaps, stop = [], False

    async def ticker():
        last = time.perf_counter()
        while not stop:
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    tick = asyncio.ensure_future(ticker())
    started = time.perf_counter()
    hit = await frames.still(ctx, item, 1000, height=100)
    elapsed = time.perf_counter() - started
    stop = True
    await tick
    assert hit.path.is_file()
    assert elapsed < 0.6, f"a cache hit waited {elapsed:.2f}s for the slow save"
    assert max(gaps) < 0.3, f"the event loop stalled for {max(gaps):.2f}s"
    await saving
    con.close()


# --- uploads ----------------------------------------------------------------------------------------------------

def _part(name: str, value: str) -> bytes:
    return f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()


def _file_part(name: str = "file", mime: str = "video/mp4") -> bytes:
    return (f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"x.bin\"\r\n"
            f"Content-Type: {mime}\r\n\r\n").encode()


MULTIPART = {"content-type": f"multipart/form-data; boundary={BOUNDARY}"}


async def test_a_chunked_upload_without_a_length_is_cut_off_at_the_limit(env) -> None:
    client, *_ = env
    sent = {"bytes": 0}
    chunk = b"\0" * (1 << 20)

    async def body():
        yield _part("kind", "meme") + _file_part("file", "image/png")
        for _ in range(200):
            sent["bytes"] += len(chunk)
            yield chunk
        yield f"\r\n--{BOUNDARY}--\r\n".encode()

    r = await client.post("/api/saved", content=body(), headers=MULTIPART)
    assert r.status_code == 413
    assert sent["bytes"] <= api_media.UPLOAD_LIMIT + 3_000_000, "the body was read well past the limit"


@pytest.mark.parametrize("length", ["abc", "-5", "12 34", "1e9", ""])
async def test_a_malformed_content_length_is_a_400(env, length) -> None:
    client, *_ = env
    body = _part("kind", "meme") + _file_part() + b"data" + f"\r\n--{BOUNDARY}--\r\n".encode()
    r = await client.post("/api/saved", content=body, headers={**MULTIPART, "content-length": length})
    assert r.status_code == 400, (length, r.status_code, r.text)
    assert "Content-Length" in r.json()["error"]


async def test_a_second_file_part_is_refused(env) -> None:
    client, *_ = env
    body = (_part("kind", "clip") + _file_part() + b"one\r\n" + _file_part("other") + b"two"
            + f"\r\n--{BOUNDARY}--\r\n".encode())
    r = await client.post("/api/saved", content=body, headers=MULTIPART)
    assert r.status_code == 422


async def test_too_many_fields_are_refused(env) -> None:
    client, *_ = env
    body = b"".join(_part(f"f{i}", "x") for i in range(api_media.UPLOAD_MAX_FIELDS + 2)) + _file_part() + b"data" \
        + f"\r\n--{BOUNDARY}--\r\n".encode()
    r = await client.post("/api/saved", content=body, headers=MULTIPART)
    assert r.status_code == 422


async def test_a_picture_bomb_upload_is_refused_before_it_is_decoded(env, bomb) -> None:
    client, *_ = env
    r = await client.post("/api/saved", data={"kind": "meme"}, files={"file": ("b.png", bomb, "image/png")})
    assert r.status_code == 422 and "too large" in r.json()["error"]


async def test_a_full_gallery_makes_room_through_the_api_and_the_usage_is_listed(env) -> None:
    client, app, _ = env
    settings.set(app.state.con, "saved_cap_mb", 50)
    big = b"\0" * (26 * 1024 * 1024)
    first = await client.post("/api/saved", data={"kind": "clip"}, files={"file": ("a.mp4", big, "video/mp4")})
    assert first.status_code == 201
    second = await client.post("/api/saved", data={"kind": "clip"}, files={"file": ("b.mp4", big, "video/mp4")})
    assert second.status_code == 201
    listed = (await client.get("/api/saved")).json()["items"]
    assert [e["id"] for e in listed] == [second.json()["id"]]
    info = (await client.get("/api/cache")).json()
    assert info["saved"] == {"bytes": len(big), "entries": 1, "cap": 50 * 1024 * 1024}
    limits = (await client.get("/api/media/limits")).json()
    assert limits["saved"] == info["saved"]


async def test_a_piece_larger_than_the_whole_gallery_is_refused_with_a_sentence(env) -> None:
    client, app, _ = env
    settings.set(app.state.con, "saved_cap_mb", 50)
    kept = await client.post("/api/saved", data={"kind": "clip"}, files={"file": ("a.mp4", b"\0" * 1000, "video/mp4")})
    assert kept.status_code == 201
    big = b"\0" * (51 * 1024 * 1024)
    r = await client.post("/api/saved", data={"kind": "clip"}, files={"file": ("b.mp4", big, "video/mp4")})
    assert r.status_code == 422 and "larger than the saved limit" in r.json()["error"]
    assert [e["id"] for e in (await client.get("/api/saved")).json()["items"]] == [kept.json()["id"]]


async def test_saving_the_same_piece_twice_answers_with_the_entry_that_exists(env) -> None:
    client, app, ids = env
    body = {"item": ids["ok"], "t": 1000, "boxes": [], "style": {"font": "noto", "uppercase": False}, "height": 480}
    from plexiac.web.api_media import MemeIn
    params = MemeIn.model_validate(body).model_dump()
    kept = history.save(app.state.con, app.state.media.cfg, kind="meme", title="t", item_id=ids["ok"], params=params,
                        data=b"\0" * 100, mime="image/jpeg")
    again = await client.post("/api/saved", json={"from": "meme", "title": "other title", **body})
    assert again.status_code == 200 and again.json()["id"] == kept               # nothing was rendered or stored
    assert len((await client.get("/api/saved")).json()["items"]) == 1


async def test_a_clip_response_releases_its_pins_once_sent(env) -> None:
    client, app, ids = env
    r = await client.post("/api/clip", json={"item": ids["ok"], "start": 0, "end": 2000, "format": "webp",
                                              "preset": "small"})
    assert r.status_code == 200 and len(r.content) > 0
    assert app.state.media.cache._pins == {}


# --- start-up ---------------------------------------------------------------------------------------------------

def test_clean_scratch_removes_everything_and_never_follows_a_link_out(tmp_path) -> None:
    scratch, outside = tmp_path / "tmp", tmp_path / "outside"
    (scratch / "r-1" / "deep").mkdir(parents=True)
    (scratch / "r-1" / "deep" / "x.png").write_bytes(b"x")
    (scratch / "loose.tmp").write_bytes(b"x")
    outside.mkdir()
    (outside / "precious.txt").write_text("keep")
    try:
        (scratch / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("cannot create symlinks here")
    media_wiring.clean_scratch(scratch)
    assert list(scratch.iterdir()) == []
    assert (outside / "precious.txt").read_text() == "keep"


async def test_start_up_empties_the_scratch_directory(tmp_path, media_dir) -> None:
    cfg = Config(tmp_path / "data", media_dir, "127.0.0.1", 0, None, None)
    (cfg.data_dir / "tmp" / "r-crashed").mkdir(parents=True)
    (cfg.data_dir / "tmp" / "r-crashed" / "frame.jpg").write_bytes(b"x")
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    async with app.router.lifespan_context(app):
        assert list((cfg.data_dir / "tmp").iterdir()) == []
