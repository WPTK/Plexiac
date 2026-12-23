"""Security contract, web side: tests that walk the real route table, so a new route is covered the day it is added.

Each test here backs a row in docs/qa/THREAT_MODEL.md or docs/qa/INVARIANTS.md.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

import httpx
import pytest

import plexiac
from plexiac import settings as plexiac_settings
from plexiac.config import Config
from plexiac.plex import connection
from plexiac.web import render
from plexiac.web.app import create_app
from plexiac.web.security import UNSAFE_METHODS, csp
from test_pages_make import _add_item
from test_web_api import FakeCrawler, FakeSearcher

TOKEN = "env-token-9f3a7c51d2e84b"
SAVED_TOKEN = "saved-token-71b0c6e49a23d5"
EVIL = "attacker.example:7539"
TEMPLATES = Path(plexiac.__file__).parent / "web" / "templates"
STATIC = Path(plexiac.__file__).parent / "web" / "static"


def _routes(routes, prefix=""):
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _routes(inner.routes, prefix + route.include_context.prefix)
        elif hasattr(route, "methods"):
            yield prefix + route.path, sorted(m for m in route.methods if m != "HEAD")


def _fill(path: str, value: object) -> str:
    return re.sub(r"\{[^}]+\}", str(value), path)


def _refuse_plex(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, json={"error": "not for tests"})


@pytest.fixture
async def site(tmp_path):
    cfg = Config(tmp_path / "data", tmp_path, "127.0.0.1", 0)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]),
                     plextv_transport=httpx.MockTransport(_refuse_plex), plex_transport=httpx.MockTransport(_refuse_plex))
    async with app.router.lifespan_context(app):
        await app.state.renorm_task      # the one-time startup pass writes meta; tests compare the database
        item = _add_item(app.state.con, "Plain Title")
        hostile = _add_item(app.state.con, "<script>alert(7)</script>", show='"><img src=x onerror=alert(8)>')
        connection.save(app.state.con, "http://192.0.2.10:32400", SAVED_TOKEN, {"name": "<b>Box</b>"})
        app.state.con.commit()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=60) as client:
            yield client, app, item, hostile


def _all_routes(app) -> list[tuple[str, str]]:
    out = [(m, p) for p, methods in _routes(app.routes) for m in methods]
    out.append(("GET", "/static/css/app.css"))
    return out


# T1: DNS rebinding -----------------------------------------------------------------------------------------------

async def test_every_route_answers_421_for_an_unknown_host(site):
    client, app, item, _ = site
    routes = _all_routes(app)
    assert len(routes) > 60
    for method, path in routes:
        r = await client.request(method, _fill(path, item), headers={"Host": EVIL})
        assert r.status_code == 421, (method, path, r.status_code)


# T2: cross-site changes ------------------------------------------------------------------------------------------

async def test_every_state_changing_route_refuses_a_cross_site_origin(site):
    client, app, item, _ = site
    unsafe = [(m, p) for m, p in _all_routes(app) if m in UNSAFE_METHODS]
    assert len(unsafe) > 20
    for method, path in unsafe:
        url = _fill(path, item)
        for headers in ({"Origin": "http://attacker.example"}, {"Origin": "null"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Origin": "http://test", "Sec-Fetch-Site": "cross-site"}):
            r = await client.request(method, url, headers=headers)
            assert r.status_code == 403, (method, path, headers, r.status_code)
            assert "another website" in r.json()["error"]


async def test_every_get_route_changes_nothing(site):
    """The guard lets reads through without an Origin check, so a GET must never change state. Checked on the table: no
    route that is declared GET writes the database (rows, settings and meta are the same after all of them)."""
    client, app, item, _ = site
    con = app.state.con

    def snapshot() -> tuple:
        return tuple(tuple(con.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall())
                     for t in ("meta", "item", "library", "cue"))

    skip = {"/api/plex/pin/{pin_id}", "/api/plex/servers"}        # these talk to plex.tv and keep a short-lived token in memory
    before = snapshot()
    for method, path in _all_routes(app):
        if method == "GET" and path not in skip:
            await client.get(_fill(path, item))
    assert snapshot() == before


# T3: script injection --------------------------------------------------------------------------------------------

async def test_hostile_titles_and_queries_are_escaped_on_every_page(site):
    client, _, _, hostile = site
    pages = [f"/scene/{hostile}?t=1000", f"/search?q=x&item={hostile}", f"/search/filter?q={hostile}",
             f"/make/meme?item={hostile}&t=1000",
             f"/make/strip?item={hostile}&t=1000", f"/make/clip?item={hostile}&start=1000&end=3000",
             "/search?q=%3Cscript%3Ealert(1)%3C/script%3E", '/search?q="><img src=x onerror=alert(2)>',
             "/saved", "/status", "/settings", "/setup/server"]
    for path in pages:
        r = await client.get(path, headers={"Accept": "text/html"})
        assert "<script>alert" not in r.text, path
        assert "<img src=x" not in r.text, path
        assert "<b>Box</b>" not in r.text, path


def test_templates_autoescape_by_default() -> None:
    assert render.env.from_string("{{ x }}").render(x="<script>alert(1)</script>") == "&lt;script&gt;alert(1)&lt;/script&gt;"
    assert render.env.autoescape is not False


async def test_each_response_gets_its_own_nonce_and_the_policy_has_no_inline_allowance(site):
    client, *_ = site
    seen = set()
    for _ in range(4):
        r = await client.get("/status")
        policy = r.headers["content-security-policy"]
        nonce = re.search(r"'nonce-([^']+)'", policy).group(1)
        assert f'nonce="{nonce}"' in r.text
        seen.add(nonce)
    assert len(seen) == 4
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy
    assert "unsafe" not in csp("abc")


def test_templates_have_no_inline_handlers_styles_or_unnonced_scripts() -> None:
    files = sorted(TEMPLATES.glob("*.html"))
    assert len(files) > 20
    for path in files:
        text = path.read_text(encoding="utf-8")
        name = path.name
        assert not re.search(r"<[a-zA-Z][^>]*\sstyle\s*=", text), f"{name}: inline style attribute"
        assert not re.search(r"<[a-zA-Z][^>]*\son[a-zA-Z]+\s*=", text), f"{name}: inline event handler"
        assert "<style" not in text.lower(), f"{name}: style element"
        assert "javascript:" not in text.lower(), f"{name}: javascript: URL"
        for tag in re.findall(r"<script\b[^>]*>", text):
            data_block = 'type="application/json"' in tag      # data the browser never runs; filled with |tojson
            assert " src=" in tag or data_block or 'nonce="{{ csp_nonce }}"' in tag, f"{name}: unnonced script: {tag}"


def test_templates_load_nothing_from_another_origin() -> None:
    allowed_links = {"https://plex.tv/link"}        # an ordinary link the person clicks, never fetched by the page
    for path in sorted(TEMPLATES.glob("*.html")):
        text = path.read_text(encoding="utf-8")
        for tag in re.findall(r"<(?:script|link|img|source|video|audio|iframe|embed|object|form)\b[^>]*>", text):
            assert not re.search(r"""(?:src|href|action|srcset|data)\s*=\s*["'](?:https?:)?//""", tag), (path.name, tag)
        for url in re.findall(r"""(?:src|href)\s*=\s*["']((?:https?:)?//[^"']+)""", text):
            assert url in allowed_links, (path.name, url)


# T7: the Plex token ----------------------------------------------------------------------------------------------

async def test_no_get_route_shows_the_token_in_a_body_a_header_or_the_log(site, caplog):
    client, app, item, _ = site
    caplog.set_level(logging.DEBUG)
    skip = {"/api/plex/pin/{pin_id}", "/api/plex/servers"}
    checked = 0
    for method, path in _all_routes(app):
        if method != "GET" or path in skip:
            continue
        url = _fill(path, item)
        for accept in ("application/json", "text/html"):
            r = await client.get(url, headers={"Accept": accept})
            blob = r.text + " ".join(f"{k}: {v}" for k, v in r.headers.items())
            assert TOKEN not in blob and SAVED_TOKEN not in blob, (path, accept)
            checked += 1
    assert checked > 40
    state = (await client.get("/api/plex/state")).json()
    assert state["plex_token_set"] is True and TOKEN not in str(state)
    stored = plexiac_settings.all(app.state.con)
    assert connection.TOKEN_KEY not in stored and TOKEN not in str(stored) and SAVED_TOKEN not in str(stored)
    settings = (await client.get("/api/settings")).text
    assert TOKEN not in settings and SAVED_TOKEN not in settings
    for record in caplog.records:
        assert TOKEN not in record.getMessage() and SAVED_TOKEN not in record.getMessage()


async def test_a_failing_route_does_not_echo_the_token_either(site):
    client, *_ = site
    for path in ("/api/plex/servers", "/api/plex/pin/5"):
        r = await client.get(path)
        assert TOKEN not in r.text and SAVED_TOKEN not in r.text
    r = await client.post("/api/plex/server", json={"url": "http://192.0.2.10:32400", "token": "typed-secret-0001"})
    assert "typed-secret-0001" not in r.text and TOKEN not in r.text


async def test_a_hostile_saved_name_is_escaped_in_the_gallery_and_on_its_page(site):
    import io
    import json

    from PIL import Image
    client, _, item, _ = site
    png = io.BytesIO()
    Image.new("RGB", (40, 30), "#336699").save(png, "PNG")
    hostile = "<img src=x onerror=alert(9)><script>alert(10)</script>"
    r = await client.post("/api/saved", data={"kind": "strip", "title": hostile, "item": str(item),
                                              "params": json.dumps({"t": 40})},
                          files={"file": ("x.png", png.getvalue(), "image/png")})
    assert r.status_code == 201, r.text
    for path in ("/saved", f"/saved/{r.json()['id']}"):
        page = await client.get(path, headers={"Accept": "text/html"})
        assert page.status_code == 200
        assert "<img src=x" not in page.text and "<script>alert(10)" not in page.text, path
        assert path == "/saved" or "&lt;img src=x" in page.text, path
