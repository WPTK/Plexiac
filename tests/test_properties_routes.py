"""Property test for the request parameters of every route: strings, in-range integers and loose JSON or form bodies never
give a 5xx, and every 4xx answer carries the error shape (`error` sentence and a `code` from the closed set).

`test_web_bounds.py` already covers integers outside the allowed range; this file covers what it does not. The routes come
from the app's own route table, so a new route is walked without editing this file. The only routes left out are the ones
that render media, listed with the reason in `NOT_WALKED`. Plex is replaced by a transport that answers 503 and counts
calls, so nothing here leaves the machine."""
from __future__ import annotations

import re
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


def _unwalked_is_current() -> list[tuple[str, str]]:
    return [k for k in NOT_WALKED if k not in ROUTES]


class Calls:
    """The stand-in for plex.tv and the Plex server: always 503, and it counts the requests it was asked for."""

    def __init__(self):
        self.count = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.count += 1
        return httpx.Response(503, json={})


@pytest.fixture(scope="module")
def world(tmp_path_factory):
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
    # the one 5xx the app may answer: Plex was asked, did not answer, and the answer says so
    if r.status_code == 502 and plex_asked:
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

    @settings(max_examples=25)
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


def test_the_checker_rejects_a_bad_answer():
    """The check itself: an error answer without a code, or with a code outside the set, fails it."""
    ok = httpx.Response(422, json={"error": "No.", "code": "invalid_value"})
    _check_answer("GET", "/api/x", "/api/x", ok)
    for bad in (httpx.Response(422, json={"error": "No."}), httpx.Response(422, json={"error": "No.", "code": "nope"}),
                httpx.Response(500, json={"error": "No.", "code": "internal"})):
        with pytest.raises(AssertionError):
            _check_answer("GET", "/api/x", "/api/x", bad)
