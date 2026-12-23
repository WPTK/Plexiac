"""Second review round of the media pipeline: crop votes, cache races, the upload deadline, sweeps, single flight."""
from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import subprocess
import threading
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from plexiac import db
from plexiac.config import Config
from plexiac.media import probe
from plexiac.media.cache import DiskCache
from plexiac.media.context import MediaContext
from plexiac.media.runner import Runner
from plexiac.models import MediaFacts
from plexiac.web import api_media
from test_web_media import env, media_dir  # noqa: F401  (fixtures)
from test_web_media_delta import _png

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
needs_ffmpeg = [pytest.mark.ffmpeg, pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg is not installed")]
H264 = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, capture_output=True)


def make_ctx(tmp_path: Path, source: Path | None, runner: Runner | None = None, cap: int = 10**9,
             connect_wrap=None) -> MediaContext:
    db_path = tmp_path / "plexiac.db"
    con = db.open_database(db_path)
    con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Films', 'movie')")
    con.execute("INSERT INTO item(id, rating_key, library_id, kind, title, duration_ms, media) "
                "VALUES (1, '1', 1, 'movie', 't', 8000, ?)", (json.dumps({"file": str(source)} if source else {}),))
    con.close()
    cfg = Config(data_dir=tmp_path, media_root=tmp_path, host="127.0.0.1", port=1)

    def connect() -> sqlite3.Connection:
        con = db.connect(db_path)
        return connect_wrap(con) if connect_wrap else con

    return MediaContext(cfg, connect, runner or Runner(workers=3), DiskCache(connect, tmp_path / "cache", cap),
                        lambda row: Path(json.loads(row["media"])["file"]))


# --- M1: each distinct decoded frame votes once --------------------------------------------------------------------

@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg is not installed")
@pytest.mark.ffmpeg
async def test_one_keyframe_boxed_first_frame_is_not_a_crop(tmp_path: Path) -> None:
    """The only keyframe is a small bright box on black; every later frame is a full picture. All eight samples land
    on that keyframe, so they are one frame and must not outvote the picture."""
    source = tmp_path / "onekey.mp4"
    graph = ("color=c=black:s=640x360:r=25:d=8[b];color=c=white:s=320x180:r=25:d=8[w];[b][w]overlay=160:90[boxed];"
             "testsrc2=s=640x360:r=25:d=8[t];[boxed]trim=end_frame=1[first];"
             "[t]trim=start_frame=1,setpts=PTS-STARTPTS+1/25/TB[rest];[first][rest]concat=n=2:v=1[o]")
    ffmpeg("-filter_complex", graph, "-map", "[o]", *H264, "-g", "10000", "-keyint_min", "10000", "-sc_threshold", "0",
           str(source))
    ctx = make_ctx(tmp_path, source)
    assert await probe.crop(ctx, 1) is None
    con = ctx.connect()
    try:
        assert con.execute("SELECT crop FROM probe WHERE item_id = 1").fetchone()[0] == probe.NO_CROP
    finally:
        con.close()


@pytest.mark.skipif(not HAVE_FFMPEG or "libx265" not in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout,
                    reason="needs ffmpeg with libx265")
@pytest.mark.ffmpeg
async def test_letterboxed_ten_bit_hdr_source_gets_its_crop(tmp_path: Path) -> None:
    """Limited-range black is 64 at 10 bits, so a limit written for 8-bit values would see the bars as picture."""
    source = tmp_path / "ten.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=640x360:r=25", "-vf",
           "scale=640:200,pad=640:360:0:80:black,format=yuv420p10le,"
           "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc:range=tv",
           "-t", "8", "-c:v", "libx265", "-preset", "ultrafast", "-g", "25", "-x265-params", "log-level=error",
           str(source))
    ctx = make_ctx(tmp_path, source)
    assert (await probe.facts(ctx, 1)).hdr == "HDR10"
    assert await probe.crop(ctx, 1) == "640:200:0:80"


# --- M5: background and foreground detection share one flight --------------------------------------------------------

class SlowSamples:
    """Answers every cropdetect sample after a short wait and keeps the commands it was given."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def stats(self) -> dict:
        return {"waiting": 0}

    async def run(self, args, **_kwargs) -> bytes:
        self.commands.append(args)
        number = len(self.commands)
        await asyncio.sleep(0.15)
        return (f"frame:0 pts:0 pts_time:{number * 10 - float(args[args.index('-ss') + 1])}\n"
                "lavfi.cropdetect.w=640\nlavfi.cropdetect.h=200\nlavfi.cropdetect.x=0\nlavfi.cropdetect.y=80\n").encode()


async def test_an_accurate_request_during_background_detection_shares_it(tmp_path: Path) -> None:
    source = tmp_path / "media.bin"
    source.write_bytes(b"x")
    ctx = make_ctx(tmp_path, source)
    found = MediaFacts(path=str(source), duration_ms=8000, width=640, height=360, fps=25.0, codec="h264",
                       interlaced=False, sar=1.0, hdr="SDR", fingerprint=probe._fingerprint(source))
    con = ctx.connect()
    con.execute("INSERT INTO probe(item_id, fingerprint, facts, crop, probed_at) VALUES (1, ?, ?, NULL, 0)",
                (probe._row_key(found.fingerprint), json.dumps(asdict(found))))
    con.close()
    fake = SlowSamples()
    ctx = replace(ctx, runner=fake)
    ctx.crops.request(ctx, 1, probe.crop)
    while not fake.commands:
        await asyncio.sleep(0.01)
    assert await probe.crop(ctx, 1) == "640:200:0:80"
    await ctx.crops.close()
    assert len(fake.commands) == probe.CROP_SAMPLES


class SwappedFile(SlowSamples):
    """SlowSamples that can also answer ffprobe, for a file that is replaced while a detection runs."""

    async def probe_json(self, args, **_kwargs) -> dict:
        return {"streams": [{"codec_type": "video", "width": 640, "height": 360, "codec_name": "h264"}],
                "format": {"duration": "8"}}


async def test_a_request_for_a_replaced_file_does_not_join_the_old_files_detection(tmp_path: Path) -> None:
    source = tmp_path / "media.bin"
    source.write_bytes(b"x")
    ctx = make_ctx(tmp_path, source)
    old = MediaFacts(path=str(source), duration_ms=8000, width=640, height=360, fps=25.0, codec="h264",
                     interlaced=False, sar=1.0, hdr="SDR", fingerprint=probe._fingerprint(source))
    con = ctx.connect()
    con.execute("INSERT INTO probe(item_id, fingerprint, facts, crop, probed_at) VALUES (1, ?, ?, NULL, 0)",
                (probe._row_key(old.fingerprint), json.dumps(asdict(old))))
    con.close()
    fake = SwappedFile()
    ctx = replace(ctx, runner=fake)
    first = asyncio.ensure_future(probe.crop(ctx, 1))
    while not fake.commands:
        await asyncio.sleep(0.01)
    source.write_bytes(b"a longer, replaced file")             # another size: another fingerprint
    second = asyncio.ensure_future(probe.crop(ctx, 1))
    await asyncio.gather(first, second)
    assert len(fake.commands) == 2 * probe.CROP_SAMPLES        # the replaced file was sampled on its own


# --- M3: a body must keep a minimum average rate, however steadily it trickles ---------------------------------------------

def _multipart(boundary: str) -> tuple[bytes, bytes]:
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="kind"\r\n\r\nmeme\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="x.png"\r\n'
            f'Content-Type: image/png\r\n\r\n').encode()
    return head, f"\r\n--{boundary}--\r\n".encode()


async def test_a_dripping_upload_is_ended_as_too_slow_and_frees_its_permit(env, monkeypatch) -> None:  # noqa: F811
    client, app, _ = env
    monkeypatch.setattr(api_media, "UPLOAD_IDLE_S", 5.0)       # every drip arrives well inside the idle timeout
    monkeypatch.setattr(api_media, "UPLOAD_GRACE_S", 0.3)
    head, _ = _multipart("bnd")

    async def body():
        yield head
        for _ in range(100):
            await asyncio.sleep(0.2)
            yield b"x"

    r = await client.post("/api/saved", content=body(), headers={"content-type": "multipart/form-data; boundary=bnd"})
    assert r.status_code == 408
    assert "too slow" in r.json()["error"]
    assert app.state.media.gates.upload.inside == 0
    monkeypatch.undo()
    ok = await client.post("/api/saved", data={"kind": "meme"}, files={"file": ("x.png", _png(), "image/png")})
    assert ok.status_code == 201


async def test_a_slow_but_steady_upload_longer_than_two_minutes_is_accepted(env, monkeypatch) -> None:  # noqa: F811
    client, _, _ = env
    now = [1000.0]
    monkeypatch.setattr(api_media, "_clock", lambda: now[0])
    head, tail = _multipart("bnd")
    chunk = int(api_media.UPLOAD_MIN_RATE * 0.1 * 1.1)         # 10 % above the floor, one chunk per simulated 0.1 s

    async def body():
        yield head + _png()
        for _ in range(1300):                                  # 130 s of simulated time
            now[0] += 0.1
            yield b"\0" * chunk
        yield tail

    r = await client.post("/api/saved", content=body(), headers={"content-type": "multipart/form-data; boundary=bnd"})
    assert now[0] - 1000.0 > 120
    assert r.status_code == 201, r.text

# --- M4: a sweep starts when the last pin goes, not when one key's count does ------------------------------------------

def test_releasing_many_keys_while_another_stays_pinned_starts_no_sweep(tmp_path: Path) -> None:
    db.open_database(tmp_path / "plexiac.db").close()
    cache = DiskCache(lambda: db.connect(tmp_path / "plexiac.db"), tmp_path / "cache", 1000)
    cache.reserve("held-for-the-whole-run")
    for i in range(200):
        cache.reserve(f"tile-{i}")
        cache.unpin(f"tile-{i}")
    assert cache.stats()["sweeps"] == 0
    cache.unpin("held-for-the-whole-run")
    assert cache.stats()["sweeps"] == 1


def test_a_sweep_that_fails_is_logged(tmp_path: Path, monkeypatch, caplog) -> None:
    db.open_database(tmp_path / "plexiac.db").close()
    cache = DiskCache(lambda: db.connect(tmp_path / "plexiac.db"), tmp_path / "cache", -1)      # always over its cap

    def broken() -> None:
        raise OSError("disk trouble")

    monkeypatch.setattr(cache, "evict", broken)
    cache.reserve("k")
    cache.unpin("k")
    cache._sweep.join(10)
    assert "cache sweep failed" in caplog.text and "disk trouble" in caplog.text


# --- M2: a hit is a hit only when this request's own touch matched the row --------------------------------------------

class Gated:
    """A connection whose statements first pass through `before(sql)`, so a test can pause one thread at a statement."""

    def __init__(self, con: sqlite3.Connection, before) -> None:
        self._con = con
        self._before = before

    def execute(self, sql, *args):
        self._before(sql)
        return self._con.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._con, name)


class Race:
    """The evictor pauses between claiming a key and deleting its row; a request reserves the key and pauses between
    finding the row and touching it; then the evictor finishes first."""

    def __init__(self) -> None:
        self.evictor_at_delete, self.evictor_go = threading.Event(), threading.Event()
        self.request_at_touch, self.request_go = threading.Event(), threading.Event()
        self.armed = False

    def before(self, sql: str) -> None:
        evictor = threading.current_thread().name == "evictor"
        if evictor and sql.startswith("DELETE FROM cache_entry WHERE key = ? AND last_used"):
            self.evictor_at_delete.set()
            assert self.evictor_go.wait(10)
        elif self.armed and not evictor and sql.startswith("UPDATE cache_entry SET last_used"):
            self.request_at_touch.set()
            assert self.request_go.wait(10)


def test_get_of_an_entry_that_eviction_just_took_is_a_miss(tmp_path: Path) -> None:
    race = Race()
    db.open_database(tmp_path / "plexiac.db").close()
    cache = DiskCache(lambda: Gated(db.connect(tmp_path / "plexiac.db"), race.before), tmp_path / "cache", 10**9)
    key = cache.key("still")
    cache.put(key, "still", b"abc", ".jpg")
    cache.cap_bytes = 0
    evictor = threading.Thread(target=cache.evict, name="evictor")
    evictor.start()
    assert race.evictor_at_delete.wait(10)
    race.armed = True
    answers: list = []

    def request() -> None:
        cache.reserve(key)
        answers.append(cache.get(key))

    asker = threading.Thread(target=request)
    asker.start()
    assert race.request_at_touch.wait(10)
    race.evictor_go.set()
    evictor.join(10)
    race.request_go.set()
    asker.join(10)
    assert answers == [None]
    cache.unpin(key)


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg is not installed")
@pytest.mark.ffmpeg
async def test_a_still_requested_while_eviction_takes_its_entry_is_rendered_again(tmp_path: Path) -> None:
    from plexiac import settings
    from plexiac.media import frames
    source = tmp_path / "plain.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=25", "-t", "4", *H264, "-g", "25", str(source))
    race = Race()
    ctx = make_ctx(tmp_path, source, connect_wrap=lambda con: Gated(con, race.before))
    con = ctx.connect()
    settings.set(con, "auto_crop", False)
    con.close()
    first = await frames.still(ctx, 1, 1000, height=120)
    key = ctx.cache.entries()[0]["key"]
    ctx.cache.cap_bytes = 0
    evictor = threading.Thread(target=ctx.cache.evict, name="evictor")
    evictor.start()
    assert await asyncio.to_thread(race.evictor_at_delete.wait, 10)
    ctx.cache.cap_bytes = 10**9
    race.armed = True
    holder = ctx.cache.holder()
    task = asyncio.create_task(frames.still(ctx, 1, 1000, height=120, hold=holder))
    assert await asyncio.to_thread(race.request_at_touch.wait, 10)
    race.evictor_go.set()
    await asyncio.to_thread(evictor.join, 10)
    race.request_go.set()
    again = await task                                  # a picture, not an FFmpegError (502)
    assert again.path.is_file() and again.path == first.path
    assert key in {e["key"] for e in ctx.cache.entries()}
    holder.release()


# --- R4: the rate rule pinned from both sides, and a ceiling on one whole body ---------------------------------------------

async def _post_steady(client, monkeypatch, rate_factor: float, seconds: float) -> tuple[int, dict]:
    """A body that sends `rate_factor` times the minimum rate for `seconds` of simulated time (one chunk per 0.1 s)."""
    now = [1000.0]
    monkeypatch.setattr(api_media, "_clock", lambda: now[0])
    head, tail = _multipart("bnd")
    chunk = int(api_media.UPLOAD_MIN_RATE * 0.1 * rate_factor)

    async def body():
        yield head + _png()
        for _ in range(int(seconds * 10)):
            now[0] += 0.1
            yield b"\0" * chunk
        yield tail

    r = await client.post("/api/saved", content=body(), headers={"content-type": "multipart/form-data; boundary=bnd"})
    return r.status_code, r.json()


async def test_a_body_just_under_the_rate_floor_is_dropped_and_frees_its_slot(env, monkeypatch) -> None:  # noqa: F811
    client, app, _ = env
    status, payload = await _post_steady(client, monkeypatch, 0.9, 30)
    assert status == 408
    assert "too slow" in payload["error"]
    assert app.state.media.gates.upload.inside == 0


async def test_a_body_just_above_the_rate_floor_is_accepted(env, monkeypatch) -> None:  # noqa: F811
    client, _, _ = env
    status, _ = await _post_steady(client, monkeypatch, 1.1, 30)
    assert status == 201


class _IdleCtx:
    """What the drain asks of a context: whether any FFmpeg job is waiting."""

    class runner:
        @staticmethod
        def stats() -> dict:
            return {"waiting": 0}


async def test_a_closed_crop_queue_starts_no_detection() -> None:
    from plexiac.media.background import BackgroundCrops

    started: list[int] = []

    async def detect(_ctx, item_id: int) -> None:
        started.append(item_id)

    crops = BackgroundCrops()
    await crops.close()
    crops.request(_IdleCtx, 1, detect)              # a thumbnail that finished after the stop began
    await asyncio.sleep(0.05)
    assert started == [] and crops.stats() == {"queued": 0, "finished": 0}


async def test_a_reopened_crop_queue_detects_again() -> None:
    from plexiac.media.background import BackgroundCrops

    started: list[int] = []

    async def detect(_ctx, item_id: int) -> None:
        started.append(item_id)

    crops = BackgroundCrops()
    await crops.close()
    crops.reopen()
    crops.request(_IdleCtx, 2, detect)
    while crops.stats()["finished"] < 1:
        await asyncio.sleep(0.01)
    assert started == [2]


async def test_a_body_above_the_floor_is_dropped_once_it_passes_fifteen_minutes(env, monkeypatch) -> None:  # noqa: F811
    client, app, _ = env
    status, payload = await _post_steady(client, monkeypatch, 1.1, 15 * 60 + 60)
    assert status == 408
    assert "too slow" in payload["error"]
    assert app.state.media.gates.upload.inside == 0
