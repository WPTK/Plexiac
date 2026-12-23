"""Every JSON error answer carries a code from a closed set next to its sentence, whichever part of the app builds it."""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest

from plexiac.config import Config
from plexiac.media import probe
from plexiac.media.paths import MediaMissing, MediaOutsideRoots
from plexiac.media.runner import Busy, Cancelled, FFmpegError
from plexiac.web import api_media, errors
from plexiac.web.api import ApiError
from test_web_server import build, request_as

SRC = Path(__file__).resolve().parent.parent / "src" / "plexiac"


@pytest.fixture
async def env(tmp_path):
    app, *_ = await build(Config(tmp_path, tmp_path / "media", "127.0.0.1", 0))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, app


def _checked(r: httpx.Response, status: int, code: str) -> dict:
    data = r.json()
    assert r.status_code == status, r.text
    assert data["code"] == code and data["code"] in errors.CODES, data
    assert isinstance(data["error"], str) and data["error"], data
    return data


async def test_every_json_error_has_a_code_from_the_closed_set(env, monkeypatch):
    client, app = env
    _checked(await client.get("/api/items/999999"), 404, "title_gone")
    _checked(await client.get("/api/nothing-here"), 404, "not_found")
    _checked(await client.post("/api/items/1"), 405, "bad_request")
    _checked(await client.get("/api/items/abc"), 422, "invalid_value")
    bad_body = await client.put("/api/settings", content=b"not json", headers={"content-type": "application/json"})
    _checked(bad_body, 400, "bad_request")
    unknown = _checked(await client.put("/api/settings", json={"nonsense": 1}), 400, "bad_request")
    assert unknown["field"] == "nonsense"
    out_of_range = _checked(await client.put("/api/settings", json={"near_distance": 5000}), 422, "invalid_value")
    assert out_of_range["field"] == "near_distance"
    _checked(await client.post("/api/presets", json={}), 400, "bad_request")
    _checked(await client.delete("/api/presets/99999"), 404, "not_found")
    _checked(await client.post("/api/sync", headers={"Origin": "http://evil.example"}), 403, "forbidden")
    _checked(await request_as(app, "192.0.2.50", "GET", "/api/version", Host="attacker.example"), 421, "host_not_allowed")

    def boom(*a, **k):
        raise RuntimeError("secret internals")
    monkeypatch.setattr("plexiac.web.api.settings.all", boom)
    crashed = _checked(await client.get("/api/settings"), 500, "internal")
    assert "secret internals" not in json.dumps(crashed)


async def test_a_refusal_keeps_the_sentence_it_always_had(env):
    client, _ = env
    r = await client.get("/api/items/999999")
    assert r.json()["error"] == "That title is gone. Search again."
    assert (await client.get("/api/nothing-here")).json()["error"] == "There is nothing at this address."


@pytest.mark.parametrize(("exc", "status", "code"), [
    (Cancelled(), 499, "cancelled"),
    (Busy(), 429, "busy"),
    (FFmpegError(-1, "", []), 504, "render_timeout"),
    (FFmpegError(1, "", []), 502, "source_unreadable"),
    (FFmpegError(0, "", []), 502, "no_picture"),
    (KeyError(5), 404, "title_gone"),
    (MediaMissing("x"), 404, "file_missing"),
    (MediaOutsideRoots("x"), 409, "file_outside_roots"),
    (probe.NoVideo("the file has no video stream"), 422, "no_video"),
    (ValueError("a plain bad value"), 422, "invalid_value"),
])
def test_the_media_layer_exceptions_each_have_their_own_code(exc, status, code):
    r = api_media._translate(exc)
    assert r.status_code == status
    assert json.loads(r.body) == {"error": json.loads(r.body)["error"], "code": code}


def test_no_video_is_a_value_error_with_its_own_type():
    data = {"streams": [{"codec_type": "audio"}], "format": {}}
    with pytest.raises(probe.NoVideo) as caught:
        probe.facts_from_ffprobe(data, path="/m/x.mkv", fingerprint="f")
    assert isinstance(caught.value, ValueError)
    assert str(caught.value) == "the file has no video stream"


def test_every_status_the_app_raises_finds_a_code():
    """Walk the source for each status a raise site or a handler names; none may need a code that does not exist."""
    statuses = {403, 421, 499, 500, 503, 507}
    pattern = re.compile(r"(?:ApiError|_fail|errors\.body|status_code=|HTTPException)\(?\s*(?:status_code=)?([45][0-9]{2})\b")
    for path in (SRC / "web").glob("*.py"):
        statuses |= {int(m) for m in pattern.findall(path.read_text(encoding="utf-8"))}
    assert {400, 404, 408, 409, 413, 415, 422, 429, 502} <= statuses
    for status in sorted(statuses):
        assert errors.body(status, "x")["code"] in errors.CODES, status
    for status in (401, 405, 410, 418, 501):        # a status the router or a library can add
        assert errors.body(status, "x")["code"] in errors.CODES, status


def test_every_code_named_in_the_source_is_in_the_closed_set():
    named: set[str] = set()
    for path in SRC.rglob("*.py"):
        named |= set(re.findall(r"\bcode=\"([a-z_]+)\"", path.read_text(encoding="utf-8")))
    assert named and named <= set(errors.CODES), named - set(errors.CODES)
    assert set(errors.DEFAULT_CODE.values()) <= set(errors.CODES)


def test_a_code_outside_the_set_fails_at_once():
    with pytest.raises(KeyError):
        errors.body(400, "x", code="made_up")
    with pytest.raises(KeyError):
        ApiError(400, "x", code="made_up")
    assert errors.body(400, "x", "name") == {"error": "x", "code": "bad_request", "field": "name"}
