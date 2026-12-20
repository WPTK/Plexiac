"""Upload limits: at most two uploads handled at once, a stalled body is dropped, decode work is gated."""
from __future__ import annotations

import asyncio
import io

import pytest
from PIL import Image

from plexiac.media.context import Gate
from plexiac.media.runner import Busy
from plexiac.web import api_media
from test_web_media import env, media_dir  # noqa: F401  (fixtures)


def _png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (40, 30), "#336699").save(out, "PNG")
    return out.getvalue()


async def test_many_concurrent_uploads_never_run_more_than_two_at_once(env, monkeypatch):  # noqa: F811
    client, app, _ = env
    seen = {"now": 0, "max": 0}
    real = api_media._spool_to_file

    def counting(upload, target):
        seen["now"] += 1
        seen["max"] = max(seen["max"], seen["now"])
        import time
        time.sleep(0.15)
        try:
            return real(upload, target)
        finally:
            seen["now"] -= 1
    monkeypatch.setattr(api_media, "_spool_to_file", counting)
    app.state.media.gates.upload.wait_s = 30
    png = _png()
    replies = await asyncio.gather(*(client.post("/api/saved", data={"kind": "meme"},
                                                 files={"file": ("x.png", png, "image/png")}) for _ in range(8)))
    assert [r.status_code for r in replies] == [201] * 8
    assert seen["max"] <= 2
    assert not list(app.state.media.cfg.saved_dir.glob(".pending-*"))


async def test_an_upload_past_the_wait_limit_gets_429_with_retry_after(env):  # noqa: F811
    client, app, _ = env
    gate = app.state.media.gates.upload
    gate.wait_s = 0.2
    async with gate.enter(), gate.enter():
        r = await client.post("/api/saved", data={"kind": "meme"}, files={"file": ("x.png", _png(), "image/png")})
    assert r.status_code == 429 and r.headers["Retry-After"]


async def test_a_stalled_upload_is_dropped_and_leaves_no_file(env, monkeypatch):  # noqa: F811
    client, app, _ = env
    monkeypatch.setattr(api_media, "UPLOAD_IDLE_S", 0.3)
    boundary = "bnd"
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="kind"\r\n\r\nmeme\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="x.png"\r\n'
            f'Content-Type: image/png\r\n\r\n').encode() + _png()[:50]

    async def body():
        yield head
        await asyncio.sleep(5)          # never finishes
        yield b"rest"
    r = await client.post("/api/saved", content=body(),
                          headers={"content-type": f"multipart/form-data; boundary={boundary}"})
    assert r.status_code == 408
    saved = app.state.media.cfg.saved_dir
    assert not saved.exists() or not [p for p in saved.iterdir() if p.is_file()]


async def test_the_gate_lets_in_its_size_and_refuses_the_next():
    gate = Gate(2, 0.1)
    async with gate.enter(), gate.enter():
        assert gate.inside == 2
        with pytest.raises(Busy):
            async with gate.enter():
                pass
    assert gate.inside == 0


async def test_a_render_requested_while_the_stop_is_cancelling_is_refused_with_503(env):  # noqa: F811
    from plexiac.web.media_wiring import cancel_media_work
    client, app, ids = env
    release = asyncio.Event()
    real_close = app.state.media.crops.close

    async def slow_close():
        await release.wait()                 # the stop is in progress, before it has looked at the running requests
        await real_close()
    app.state.media.crops.close = slow_close
    stopping = asyncio.ensure_future(cancel_media_work(app))
    await asyncio.sleep(0.05)
    r = await client.get("/api/frame", params={"item": ids["ok"], "t": 1000})
    release.set()
    await stopping
    assert r.status_code == 503
    assert r.headers["Retry-After"]
    assert not app.state.media_tasks
