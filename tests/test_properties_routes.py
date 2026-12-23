"""Property test for the request parameters of every route: strings, in-range integers and loose JSON or form bodies never
give a 5xx, and every 4xx answer carries the error shape (`error` sentence and a `code` from the closed set).

`test_web_bounds.py` already covers integers outside the allowed range; this file covers what it does not. The routes come
from the app's own route table, so a new route is walked without editing this file. The only routes left out are the ones
that render media, listed with the reason in `NOT_WALKED`. Plex and the share-link bucket are replaced by transports
that answer 503, and a guard on the socket module fails the test on any connection to an address that is not loopback,
so nothing here can leave the machine; the last test says how many tried."""
from __future__ import annotations

import ipaddress
import re
import socket
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

pytest.importorskip("hypothesis")
from fastapi.testclient import TestClient
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from plexiac import settings as app_settings
from plexiac.config import Config
from plexiac.plex.client import PlexError
from plexiac.web import errors
from plexiac.web.app import create_app
from plexiac.web.params import MAX_INT
from test_pages_make import _add_item
from test_web_api import FakeCrawler, FakeSearcher
from test_web_bounds import _routes

HTML = {"Accept": "text/html"}
JSON = {"Accept": "application/json"}

#: (method, path) -> why the route is not walked. A route outside this table is walked.
NOT_WALKED: dict[tuple[str, str], str] = {
    ("GET", "/api/frame"): "renders a picture with FFmpeg",
    ("GET", "/api/strip"): "renders a preview strip with FFmpeg",
    ("POST", "/api/meme"): "renders a picture with FFmpeg",
    ("POST", "/api/strip"): "renders a strip with FFmpeg",
    ("POST", "/api/clip"): "renders a clip with FFmpeg",
}

#: (method, path) -> why a 502 is allowed there: the route asks Plex (plex.tv or the server) and the answer says it
#: did not answer. A 502 from any route outside this table fails the test.
PLEX_502: dict[tuple[str, str], str] = {
    ("POST", "/api/plex/pin"): "asks plex.tv for a sign-in code",
    ("GET", "/api/plex/pin/{pin_id}"): "asks plex.tv whether the code was used",
    ("GET", "/api/plex/servers"): "asks plex.tv for the account's servers",
    ("POST", "/setup/connect/pin"): "page form of the sign-in code request",
    ("POST", "/setup/connect/check"): "page form of the sign-in poll",
    ("GET", "/setup/server"): "lists the account's servers",
    ("POST", "/setup/server"): "lists the account's servers, then tests the chosen one",
}

#: Form and body keys worth sending: the ones the handlers read, found in the web package so a new key joins by itself.
_WEB = Path(__file__).resolve().parents[1] / "src" / "plexiac" / "web"
_SOURCE = "\n".join(p.read_text(encoding="utf-8") for p in sorted(_WEB.glob("*.py")))
# shortcut: a pattern over the handler source finds the keys they read; a handler that builds its keys another way
# is not covered by name (the numbered rows below stand in for them), switch to a declared form model if that grows
_READ = set(re.findall(r'(?:form|body)\.get\("(\w+)"', _SOURCE))
_SETTINGS = set(app_settings.DEFAULTS) - set(app_settings.NETWORK_KEYS)
KEYS = [*sorted(_READ | _SETTINGS), "map_plex_1", "map_local_1", "map_remove_1", "lib_1", "lib_999", "other"]
# the network settings are left out of the pool on purpose: a drawn allowed host would lock the test client out
# and every later request would be a correct 421 that tests nothing

TEXT = st.one_of(
    st.text(max_size=60),
    st.text(alphabet=st.characters(codec="utf-8"), min_size=0, max_size=1500),
    st.sampled_from(["", "../../x", "%00", "\x00", "é" * 3000, "a" * 5000, "' OR 1=1 --", "<script>", "{}", "[]", "null",
                     "-1", "0", "1e3", " 7 ", "٣"]),
)
WHOLE = st.one_of(st.integers(-MAX_INT, MAX_INT), st.sampled_from([0, 1, -1, 2, MAX_INT, -MAX_INT, 59, 60, 61, 1000]))
FLAG = st.sampled_from(["", "yes", "no", "2", "true", "false", "0", "1", "on", "off", "TRUE"])
LOOSE = st.recursive(
    st.one_of(st.none(), st.booleans(), WHOLE, st.floats(allow_nan=False, allow_infinity=False), st.text(max_size=40)),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=8), inner, max_size=4), max_leaves=8)


def _walked() -> list[tuple[str, str]]:
    """Every (method, path template) in the app's route table; built from a throwaway app, which costs no database."""
    cfg = Config(Path("."), Path("."), "127.0.0.1", 0)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    return [(m, path) for path, methods, _ in _routes(app.routes) for m in methods]


ROUTES = _walked()

# One walk per route is 80 routes: a quarter of the profile's count keeps the default profile's run near 20 s here,
# and the nightly profile still digs in proportion. The profile decides; this module only scales it.
ROUTE_SETTINGS = settings(max_examples=max(5, settings().max_examples // 4))


def _unwalked_is_current() -> list[tuple[str, str]]:
    return [k for k in NOT_WALKED if k not in ROUTES]


class Calls:
    """The stand-in for plex.tv and the Plex server: always 503, and it counts the requests it was asked for."""

    def __init__(self):
        self.count = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.count += 1
        return httpx.Response(503, json={})


class OutsideGuard:
    """Fails any socket connection to an address that is not loopback (a Unix socket is local) and counts the tries."""

    def __init__(self) -> None:
        self.tried: list[str] = []
        self.mp = pytest.MonkeyPatch()
        real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

        def local(address) -> bool:
            if not isinstance(address, tuple):
                return True
            try:
                return ipaddress.ip_address(str(address[0]).split("%")[0]).is_loopback
            except ValueError:
                return False

        def connect(sock, address):
            if not local(address):
                self.tried.append(str(address[0]))
                raise OSError("a connection outside this machine was refused by the test")
            return real_connect(sock, address)

        def connect_ex(sock, address):
            if not local(address):
                self.tried.append(str(address[0]))
                return 1
            return real_connect_ex(sock, address)

        self.mp.setattr(socket.socket, "connect", connect)
        self.mp.setattr(socket.socket, "connect_ex", connect_ex)

    def close(self) -> None:
        self.mp.undo()


@pytest.fixture(scope="module")
def outside():
    guard = OutsideGuard()
    yield guard
    guard.close()


@pytest.fixture(scope="module")
def world(tmp_path_factory, outside):
    root = tmp_path_factory.mktemp("props")
    cfg = Config(root / "data", root, "127.0.0.1", 0)
    plex = Calls()

    def no_client():
        raise PlexError("Plex is not reachable.")

    async def no_sync(con, client, library_id):
        raise PlexError("Plex is not reachable.")

    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]), client_factory=no_client,
                     sync_library=no_sync, plextv_transport=httpx.MockTransport(plex),
                     plex_transport=httpx.MockTransport(plex))
    app.state.links_transport = httpx.MockTransport(plex)       # the uploader builds its own client: give it this one too
    with TestClient(app, base_url="http://127.0.0.1", raise_server_exceptions=True, follow_redirects=False) as client:
        _add_item(app.state.con, "The Long Weekend", year=1999)
        yield client, app, plex


def _route_of(app, method: str, path: str):
    for p, methods, dependant in _routes(app.routes):
        if p == path and method in methods:
            return dependant
    raise AssertionError((method, path))


def _strategy(kind: str):
    if "bool" in kind:
        return FLAG
    if "int" in kind:
        return st.one_of(WHOLE.map(str), TEXT)      # a number as text, now and then plain text where a number belongs
    return TEXT


def _check_answer(method: str, path: str, url: str, r: httpx.Response, *, plex_asked: bool = False) -> None:
    where = (method, path, url[:120], r.status_code)
    # the one 5xx the app may answer: the route asks Plex, Plex did not answer, and the answer says so
    if r.status_code == 502 and plex_asked and (method, path) in PLEX_502:
        if r.headers["content-type"].startswith("application/json"):
            assert r.json()["code"] == "bad_gateway", where
        else:
            assert "<h1" in r.text, where       # a Setup page that says Plex did not answer
        return
    assert r.status_code < 500, where
    if not 400 <= r.status_code < 500:
        return
    kind = r.headers.get("content-type", "")
    if path.startswith("/api/") or kind.startswith("application/json"):    # a page route answers JSON to a JSON client
        assert kind.startswith("application/json"), where
        body = r.json()
        assert isinstance(body.get("error"), str) and body["error"], where
        assert body.get("code") in errors.CODES, where
        if "field" in body:
            assert isinstance(body["field"], str), where
    else:
        assert kind.startswith("text/html"), where
        assert "<h1" in r.text, where


@pytest.mark.parametrize("method, path", [r for r in ROUTES if r not in NOT_WALKED], ids=lambda v: str(v))
def test_every_route_param_never_gives_5xx(world, method, path):
    client, app, plex = world
    dependant = _route_of(app, method, path)
    names = {p.name: _strategy(str(p.field_info.annotation)) for p in dependant.path_params}
    query = {p.name: _strategy(str(p.field_info.annotation)) for p in dependant.query_params}
    body_models = [b.field_info.annotation for b in dependant.body_params]
    sends_body = method not in ("GET", "DELETE") or bool(body_models)
    fields: dict[str, st.SearchStrategy] = {}
    for model in body_models:
        for name, field in getattr(model, "model_fields", {}).items():
            fields[name] = _strategy(str(field.annotation)) if "str" in str(field.annotation) else LOOSE
    payload = st.dictionaries(st.sampled_from(sorted({*KEYS, *fields})), LOOSE, max_size=4).flatmap(
        lambda extra: st.fixed_dictionaries({}, optional=fields).map(lambda declared: {**extra, **declared}))

    @ROUTE_SETTINGS
    @given(path_values=st.fixed_dictionaries(names), query_values=st.fixed_dictionaries({}, optional=query),
           body=payload, html=st.booleans())
    def run(path_values, query_values, body, html):
        url = path
        for name, value in path_values.items():
            assume(value != "")         # an empty segment is a different address, not a value of this one
            url = url.replace(f"{{{name}}}", quote(str(value), safe=""))
        headers = HTML if html else JSON
        kwargs: dict = {"params": query_values, "headers": headers}
        if sends_body:
            if path.startswith("/api/"):
                kwargs["json"] = body
            else:
                kwargs["data"] = {k: v if isinstance(v, str) else str(v) for k, v in body.items()}
        asked = plex.count
        r = client.request(method, url, **kwargs)
        _check_answer(method, path, url, r, plex_asked=plex.count > asked)

    run()


def test_every_route_is_walked_or_listed(world):
    """A route nobody listed is walked (the parametrize reads the table), and a listed route must still exist."""
    assert not _unwalked_is_current(), "NOT_WALKED names a route that is gone"
    assert len(ROUTES) > 80
    assert all(NOT_WALKED.values())
    walked = [r for r in ROUTES if r not in NOT_WALKED]
    assert len(walked) + len(NOT_WALKED) == len(ROUTES)


def test_nothing_left_the_machine(world, outside):
    """Runs after the walks: no connection was tried to an address that is not loopback.

    Limits: run alone it passes trivially, because the `world` fixture builds nothing then (the test names it so the walks
    run first). The guard wraps `socket.socket.connect` only, so a transport that skips it (asyncio's `sock_connect`, a
    bare name lookup) is not counted; the uploader is covered because the app reads its transport from
    `app.state.links_transport`, which the walks replace.
    """
    assert outside.tried == []


def test_the_guard_refuses_an_outside_address(outside):
    with pytest.raises(OSError):
        socket.socket().connect(("192.0.2.1", 9))
    assert outside.tried == ["192.0.2.1"]
    outside.tried.clear()


def test_a_502_from_a_route_that_never_asks_plex_fails():
    bad = httpx.Response(502, json={"error": "No.", "code": "bad_gateway"})
    _check_answer("POST", "/api/plex/pin", "/api/plex/pin", bad, plex_asked=True)
    with pytest.raises(AssertionError):
        _check_answer("GET", "/api/search", "/api/search", bad, plex_asked=True)


def test_the_checker_rejects_a_bad_answer():
    """The check itself: an error answer without a code, or with a code outside the set, fails it."""
    ok = httpx.Response(422, json={"error": "No.", "code": "invalid_value"})
    _check_answer("GET", "/api/x", "/api/x", ok)
    for bad in (httpx.Response(422, json={"error": "No."}), httpx.Response(422, json={"error": "No.", "code": "nope"}),
                httpx.Response(500, json={"error": "No.", "code": "internal"})):
        with pytest.raises(AssertionError):
            _check_answer("GET", "/api/x", "/api/x", bad)
