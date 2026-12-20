"""Connecting to Plex: sign in with a PIN, pick a server, or type an address and token.

No token is ever returned. The account token from plex.tv and each server's own access token stay in the app's
memory (`app.state.plex_pending`) for a few minutes, only until a server is chosen; the chosen server's token is
saved in the database and used only for that server. plex.tv never sees a server token.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from plexiac.plex import auth, connection
from plexiac.plex.client import PlexClient, PlexError
from plexiac.web.api import ApiError, _con, _json_object
from plexiac.web.params import Whole

router = APIRouter()

PENDING_TTL_S = 600
MAX_PINS = 10
NO_PLEX_TV = "Could not reach plex.tv. Check this machine's internet connection and try again."
NO_SERVER = "Could not reach a Plex server at that address. Check the address and that the server is running."


def _pending(request: Request) -> dict[str, Any]:
    """The in-memory sign-in state, emptied once it is older than the time limit."""
    app = request.app
    now = app.state.clock()
    p = app.state.plex_pending
    if p["token"] is not None and now > p["expires"]:
        p.update(token=None, servers={}, expires=0.0)
    p["pins"] = {i: t for i, t in p["pins"].items() if now - t < PENDING_TTL_S}
    return p


@router.post("/api/plex/pin")
async def start_pin(request: Request) -> dict:
    app = request.app
    p = _pending(request)
    try:
        pin = await auth.start_pin(connection.client_id(_con(request)), transport=app.state.plextv_transport)
    except PlexError:
        raise ApiError(502, NO_PLEX_TV) from None
    p["pins"][pin.id] = app.state.clock()
    while len(p["pins"]) > MAX_PINS:
        p["pins"].pop(next(iter(p["pins"])))
    return {"id": pin.id, "code": pin.code, "link": pin.url}


@router.get("/api/plex/pin/{pin_id}")
async def poll_pin(request: Request, pin_id: Whole) -> dict:
    app = request.app
    p = _pending(request)
    if pin_id not in p["pins"]:
        raise ApiError(404, "That sign-in has expired. Start again.")
    try:
        token = await auth.poll_pin(connection.client_id(_con(request)), pin_id, transport=app.state.plextv_transport)
    except PlexError:
        raise ApiError(502, NO_PLEX_TV) from None
    if token is None:
        return {"done": False}
    del p["pins"][pin_id]
    p.update(token=token, servers={}, expires=app.state.clock() + PENDING_TTL_S)
    return {"done": True}


def _rank(c: dict) -> int:
    return 2 if c["relay"] else 0 if c["local"] else 1      # local first, relays last


@router.get("/api/plex/servers")
async def list_servers(request: Request) -> dict:
    app = request.app
    p = _pending(request)
    if p["token"] is None:
        raise ApiError(409, "Sign in with Plex first.")
    try:
        found = await auth.servers(connection.client_id(_con(request)), p["token"], transport=app.state.plextv_transport)
    except PlexError as e:
        if e.status in (401, 403):
            p.update(token=None, servers={}, expires=0.0)
            raise ApiError(409, "The Plex sign-in has expired. Sign in again.") from None
        raise ApiError(502, NO_PLEX_TV) from None
    p["servers"] = {}
    out = []
    for s in sorted(found, key=lambda s: not s["owned"]):
        conns = sorted(s["connections"], key=_rank)
        for c in conns:     # remembered here, never sent to the page
            p["servers"][c["uri"]] = {"name": s["name"], "token": s["access_token"]}   # None: no access for this account
        out.append({"name": s["name"], "owned": s["owned"],
                    "connections": [{"uri": c["uri"], "local": c["local"], "relay": c["relay"]} for c in conns]})
    return {"servers": out}


async def _identify(request: Request, url: str, token: str, field: str) -> dict[str, Any]:
    try:
        async with PlexClient(url, token, connection.client_id(_con(request)),
                              transport=request.app.state.plex_transport) as client:
            who = await client.identity()
    except PlexError as e:
        if e.status in (401, 403):
            raise ApiError(422, "The Plex server refused that token.", "token") from None
        raise ApiError(422, NO_SERVER, field) from None
    except Exception:       # any other failure is reported without its text, which could carry the address
        raise ApiError(422, NO_SERVER, field) from None
    if not who.get("machine_id"):
        raise ApiError(422, "That address answered, but it does not look like a Plex server.", field)
    return who


@router.post("/api/plex/server")
async def choose_server(request: Request) -> dict:
    """`{uri}` from the list the page got, or `{url, token}` typed in. Validated by asking the server who it is."""
    app = request.app
    body = await _json_object(request)
    if "uri" in body:
        uri = body["uri"]
        known = _pending(request)["servers"].get(uri) if isinstance(uri, str) else None
        if known is None:
            raise ApiError(422, "Pick a server from the list.", "uri")
        if not known["token"]:
            raise ApiError(422, "Plex gave this account no access to that server.", "uri")
        url, token, field = connection.check_url(uri), known["token"], "uri"
    else:
        try:
            url = connection.check_url(body.get("url"))
        except ValueError as e:
            raise ApiError(422, str(e), "url") from None
        token, field = body.get("token"), "url"
        if not isinstance(token, str) or not token.strip():
            raise ApiError(422, "Enter the server's token.", "token")
        token = token.strip()
    who = await _identify(request, url, token, field)
    connection.save(_con(request), url, token, {"name": who.get("name"), "version": who.get("version"),
                                               "machine_id": who.get("machine_id")})
    app.state.plex_pending.update(token=None, servers={}, expires=0.0, pins={})
    return connection.state(app.state.cfg, _con(request))


@router.get("/api/plex/state")
async def plex_state(request: Request) -> dict:
    return connection.state(request.app.state.cfg, _con(request))


@router.delete("/api/plex/server")
async def disconnect(request: Request) -> dict:
    """Forget the saved address and token. The index stays. An environment override cannot be cleared here."""
    connection.clear(_con(request))
    return connection.state(request.app.state.cfg, _con(request))

