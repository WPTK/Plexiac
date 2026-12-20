from __future__ import annotations

import httpx
import pytest

from plex_fixtures import CLIENT_ID, TOKEN
from plexiac.plex import auth
from plexiac.plex.client import PlexError


def transport(handler) -> httpx.MockTransport:
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)
    t = httpx.MockTransport(wrapped)
    t.seen = seen
    return t


async def test_start_pin_posts_strong_and_builds_the_sign_in_url():
    t = transport(lambda r: httpx.Response(201, json={"id": 77, "code": "ABCD"}))
    pin = await auth.start_pin(CLIENT_ID, transport=t)
    req = t.seen[0]
    assert req.method == "POST" and str(req.url) == "https://plex.tv/api/v2/pins"
    assert b"strong=true" in req.content
    assert req.headers["x-plex-client-identifier"] == CLIENT_ID and req.headers["x-plex-product"] == "Plexiac"
    assert req.headers["accept"] == "application/json"
    assert pin.id == 77 and pin.code == "ABCD"
    assert pin.url == (f"https://app.plex.tv/auth#?clientID={CLIENT_ID}&code=ABCD"
                       "&context[device][product]=Plexiac")


async def test_poll_pin_returns_none_until_approved_then_the_token():
    replies = iter([{"id": 77, "authToken": None}, {"id": 77, "authToken": "account-token"}])
    t = transport(lambda r: httpx.Response(200, json=next(replies)))
    assert await auth.poll_pin(CLIENT_ID, 77, transport=t) is None
    assert await auth.poll_pin(CLIENT_ID, 77, transport=t) == "account-token"
    assert str(t.seen[0].url) == "https://plex.tv/api/v2/pins/77"
    assert "x-plex-token" not in t.seen[0].headers


async def test_servers_keeps_servers_and_their_addresses():
    resources = [
        {"name": "Home", "clientIdentifier": "m1", "provides": "server", "owned": True, "accessToken": "srv-token",
         "connections": [{"uri": "http://192.0.2.10:32400", "local": True, "relay": False},
                         {"uri": "https://relay.example", "local": False, "relay": True}]},
        {"name": "Phone", "clientIdentifier": "m2", "provides": "player", "connections": []}]
    t = transport(lambda r: httpx.Response(200, json=resources))
    found = await auth.servers(CLIENT_ID, TOKEN, transport=t)
    assert [s["name"] for s in found] == ["Home"]
    assert found[0]["machine_id"] == "m1" and found[0]["owned"]
    assert found[0]["connections"][0] == {"uri": "http://192.0.2.10:32400", "local": True, "relay": False}
    assert t.seen[0].headers["x-plex-token"] == TOKEN
    assert t.seen[0].url.path == "/api/v2/resources"


async def test_auth_errors_do_not_leak_the_token():
    t = transport(lambda r: httpx.Response(401, json={"error": TOKEN}))
    with pytest.raises(PlexError) as err:
        await auth.servers(CLIENT_ID, TOKEN, transport=t)
    assert TOKEN not in str(err.value)
