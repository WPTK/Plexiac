"""Security contract, T3 over a real small index: hostile subtitle lines and titles go through the fake Plex server, the
real crawler, the real index and the real searcher, then every page and API response that can show them is checked.

The subtitle parser strips tags and unescapes entities, so the hostile lines are written into the subtitle files as
entities; what reaches the index and the pages is the literal hostile text.
"""
from __future__ import annotations

import html
import io
import json
import re
from html.parser import HTMLParser

import httpx
import pytest
from markupsafe import escape
from PIL import Image

from plex_fixtures import episode, media, movie, sub
from plexiac import db, settings
from plexiac.config import Config
from plexiac.crawler.sync_all import sync_libraries
from plexiac.crawler.worker import Crawler, Deps, open_connection
from plexiac.plex import connection
from plexiac.plex.client import PlexClient
from plexiac.plex.sync import sync_library
from plexiac.web import render
from plexiac.web.app import create_app
from test_integration_m1 import FakeServer, srt, until_idle

SCRIPT = "<script>alert(1)</script>"
IMG = '"><img src=x onerror=alert(1)>'
BREAKOUT = "</script><script>alert(2)</script>"
HANDLER = "' onmouseover='alert(3)"
TEMPLATE = "{{7*7}}"
AMP = "Tom & Jerry <b>bold</b>"
HOSTILE = [SCRIPT, IMG, BREAKOUT, HANDLER, TEMPLATE, AMP]
# Raw forms that must never reach a page as markup. (`HANDLER` is checked separately: it is only dangerous in an attribute.)
RAW_MARKUP = [SCRIPT, "<img src=x", BREAKOUT, "<script>alert(2)", "<b>bold</b>", "onerror=alert(1)>"]

SHOW_TITLE = "Show " + IMG
EPISODE_TITLE = "Episode " + SCRIPT
FILM_TITLE = "Film " + BREAKOUT + " " + TEMPLATE
# The subtitle parser removes `{...}` override tags, so the template line is stored as a bare brace; the title keeps it.
STORED = [SCRIPT, IMG, BREAKOUT, HANDLER, "}", AMP]
CUE_SPAN_MS = 10_000


def _cues() -> bytes:
    cues = [(10 + 10 * i, 12 + 10 * i, html.escape(f"harbor {h}", quote=False)) for i, h in enumerate(HOSTILE)]
    return srt(*cues)


class HostileServer(FakeServer):
    """The fake server from the milestone test, with hostile titles and subtitle files."""

    def __init__(self) -> None:
        super().__init__()
        self.episodes = {101: episode(101, 10, title=EPISODE_TITLE, grandparentTitle=SHOW_TITLE, parentIndex=1, index=1,
                                      Media=[media(file="/lib/shows/one.mkv", subs=(sub(1, key="/library/streams/1"),))])}
        self.films = {201: movie(201, FILM_TITLE, [media(file="/lib/films/lost.mkv", subs=(sub(6, key="/library/streams/6"),))])}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/library/streams/"):
            return httpx.Response(200, content=_cues())
        if request.url.path == "/library/sections/1/all" and request.url.params["type"] == "2":
            from plex_fixtures import container, show
            return httpx.Response(200, json=container([show(10, SHOW_TITLE)], total=1))
        return super().__call__(request)


@pytest.fixture
async def site(tmp_path):
    cfg = Config(tmp_path, tmp_path, "127.0.0.1", 0)
    server = HostileServer()
    make_client = lambda: PlexClient("http://plex.test", "token", "client", transport=httpx.MockTransport(server))  # noqa: E731
    con = db.open_database(cfg.db_path)
    settings.set(con, "index_refresh_s", 0)
    connection.save(con, "http://plex.test", "token", {})
    await sync_libraries(con, make_client(), sync_library)
    con.close()
    crawler = Crawler(cfg, lambda: open_connection(cfg), make_client, deps=Deps.default(), tick_s=0.02)
    app = create_app(cfg, crawler=crawler, client_factory=make_client)
    async with app.router.lifespan_context(app):
        await until_idle(crawler)
        app.state.con.execute("UPDATE library SET path_ok = 1")
        app.state.con.commit()
        app.state.search_ready.wait(10)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Accept": "text/html"}) as client:
            ids = {r["kind"]: r["id"] for r in app.state.con.execute("SELECT id, kind FROM item")}
            yield client, app, ids


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.scripts: list[tuple[dict, str]] = []
        self.tags: list[tuple[str, dict]] = []
        self._open: list | None = None

    def handle_starttag(self, tag, attrs):
        attrs = {k: v for k, v in attrs}
        self.tags.append((tag, attrs))
        if tag == "script":
            self._open = [attrs, ""]
            self.scripts.append(self._open)

    def handle_endtag(self, tag):
        if tag == "script":
            self._open = None

    def handle_data(self, data):
        if self._open is not None:
            self._open[1] += data


def check_page(response: httpx.Response, shown: list[str], where: str) -> None:
    """No hostile markup survives as markup, and the escaped text is where the text is shown."""
    text = response.text
    for raw in RAW_MARKUP:
        assert raw not in text, f"{where}: raw {raw!r} is in the page"
    page = _Page()
    page.feed(text)
    page.close()
    policy = response.headers.get("content-security-policy", "")
    nonce = re.search(r"'nonce-([^']+)'", policy)
    nonce = nonce.group(1) if nonce else None
    for attrs, body in page.scripts:
        if attrs.get("type") == "application/json" and "src" not in attrs:
            json.loads(body)              # a data block that something ended early does not parse
        elif str(attrs.get("src", "")).startswith("/static/") and not body.strip():
            continue                      # the app's own vendored files, allowed by the policy's 'self'
        else:
            assert nonce and attrs.get("nonce") == nonce, f"{where}: script without the page's nonce: {attrs}"
    for tag, attrs in page.tags:
        assert not (tag == "img" and "onerror" in attrs), f"{where}: img with onerror"
        assert not (tag == "img" and attrs.get("src") == "x"), f"{where}: injected img"
        assert not [k for k in attrs if k.lower().startswith("on")], f"{where}: {tag} has a handler attribute {attrs}"
    assert not re.search(r"harbor 49\b", text) and str(escape(FILM_TITLE.replace(TEMPLATE, "49"))) not in text, (
        f"{where}: template expression was evaluated")
    for line in shown:
        assert str(escape(line)) in text, f"{where}: the escaped text of {line!r} is not shown"


async def _get(client, path: str, **kw) -> httpx.Response:
    r = await client.get(path, **kw)
    assert r.headers["content-type"].startswith("text/html"), (path, r.headers["content-type"])
    return r


async def test_search_results_page_and_fragment_show_hostile_text_only_escaped(site):
    client, _, ids = site
    for path, headers in (("/search?q=harbor", {}), ("/search?q=harbor", {"HX-Request": "true"})):
        r = await _get(client, path, headers=headers)
        assert r.status_code == 200
        check_page(r, [SHOW_TITLE, FILM_TITLE], f"{path} {headers}")
        assert "<mark>harbor</mark>" in r.text
    for item in ids.values():                       # the lines of one title are listed at the title's own address
        for headers in ({}, {"HX-Request": "true"}):
            r = await _get(client, f"/search?q=harbor&item={item}", headers=headers)
            assert r.status_code == 200
            check_page(r, [], f"lines of item {item} {headers}")
            for line in STORED:
                assert f"<mark>harbor</mark> {escape(line)}" in r.text, f"item {item}: the marked snippet of {line!r} is not shown"
    for q in (SCRIPT, IMG, BREAKOUT, HANDLER, TEMPLATE):
        for headers in ({}, {"HX-Request": "true"}):
            r = await client.get("/search", params={"q": q}, headers=headers)
            check_page(r, [], f"query {q!r}")
    assert ids["episode"] and ids["movie"]


async def test_the_filter_sheet_lists_hostile_titles_only_escaped(site):
    client, _, _ = site
    for path in ("/search/filter?q=harbor", "/search/filter?q=harbor&fragment=1"):
        for headers in ({}, {"HX-Request": "true"}):
            r = await _get(client, path, headers=headers)
            assert r.status_code == 200
            check_page(r, [SHOW_TITLE], f"{path} {headers}")
            assert 'class="picks"' in r.text and "<li " in r.text


async def test_random_and_the_old_scene_address_redirect_without_echoing_text(site):
    client, _, ids = site
    r = await client.get("/random", follow_redirects=False)
    assert r.status_code == 302 and re.fullmatch(r"/edit/\d+\?t=\d+", r.headers["location"]), r.headers["location"]
    for item in ids.values():
        r = await client.get(f"/scene/{item}?t=10500", follow_redirects=False)
        assert r.status_code == 308 and r.headers["location"] == f"/edit/{item}?t=10500"
    r = await client.get(f"/scene/{SCRIPT}", follow_redirects=False)
    assert r.status_code in (400, 404, 422) and SCRIPT not in r.text


def _scripts(text: str):
    page = _Page()
    page.feed(text)
    return page.scripts


async def test_editor_pages_prefill_the_line_escaped_and_keep_the_json_block_closed(site):
    client, _, ids = site
    for kind, item in ids.items():
        for i, line in enumerate(STORED):
            start = (10 + 10 * i) * 1000
            path = f"/edit/{item}?t={start + 500}"
            r = await _get(client, path)
            assert r.status_code == 200, path
            check_page(r, [line], f"{path} ({kind})")
            blocks = [body for attrs, body in _scripts(r.text) if attrs.get("id") == "edit-data"]
            assert len(blocks) == 1, path
            assert "</" not in blocks[0] and "<script" not in blocks[0].lower(), path
            if line in (SCRIPT, BREAKOUT):
                assert "\\u003c" in blocks[0], f"{path}: the JSON block does not escape '<'"
        lines = await client.get(f"/edit/{item}/lines?t=10000")
        assert lines.status_code == 200 and lines.headers["content-type"].startswith("application/json")
        assert lines.headers.get("x-content-type-options") == "nosniff"      # JSON the browser never reads as a page


async def test_saved_pages_show_a_hostile_name_and_line_only_escaped(site):
    client, _, ids = site
    png = io.BytesIO()
    Image.new("RGB", (40, 30), "#336699").save(png, "PNG")
    title = "Saved " + IMG
    ids_by_title = {}
    for name, item in ((title, str(ids["episode"])), ("Loose " + SCRIPT, "")):
        form = {"kind": "strip", "title": name, "params": json.dumps({"t": 10500})}
        if item:
            form["item"] = item
        r = await client.post("/api/saved", data=form, files={"file": ("x.png", png.getvalue(), "image/png")})
        assert r.status_code == 201, r.text
        ids_by_title[name] = r.json()["id"]
    gallery = await _get(client, "/saved")
    check_page(gallery, [SHOW_TITLE, "Loose " + SCRIPT], "/saved")        # an entry made from an item shows the item's show title
    for name, saved_id in ids_by_title.items():
        page = await _get(client, f"/saved/{saved_id}")
        assert page.status_code == 200
        check_page(page, [SHOW_TITLE if name == title else name], f"/saved/{saved_id}")
        api = await client.get(f"/api/saved/{saved_id}")
        assert api.headers["content-type"].startswith("application/json") and api.json()["title"] == name


async def test_the_error_page_for_a_bad_id_never_echoes_markup(site):
    client, _, _ = site
    for path in ("/saved/999999", f"/saved/{BREAKOUT}",
                 f"/edit/{SCRIPT}", f"/edit/999999?t={IMG}", f"/edit/{IMG}"):
        r = await client.get(path)
        assert r.status_code in (404, 422, 400), (path, r.status_code)
        # every listed route answers with a page; none reaches a JSON error answer (that is covered by the JSON test below)
        assert r.headers["content-type"].startswith("text/html"), (path, r.headers["content-type"])
        assert r.headers.get("x-content-type-options") == "nosniff", path
        check_page(r, [], f"error page {path}")


async def test_json_responses_are_json_never_html(site):
    client, _, ids = site
    item = ids["episode"]
    paths = ["/api/search?q=harbor", f"/api/search?q={SCRIPT}", f"/api/items/{item}", f"/api/items/{item}/cues",
             "/api/saved", "/api/status", "/api/coverage", "/api/libraries", "/api/settings", "/api/presets",
             "/api/items/999999", "/api/items/999999/cues", "/api/saved/999999"]
    for path in paths:
        r = await client.get(path, headers={"Accept": "text/html"})
        assert r.headers["content-type"].startswith("application/json"), (path, r.headers["content-type"])
        assert r.headers.get("x-content-type-options") == "nosniff", path
        r.json()
    cues = (await client.get(f"/api/items/{item}/cues")).json()
    assert json.dumps(cues).count("alert(") >= 3          # the hostile text is data here, not markup
    found = (await client.get("/api/search", params={"q": "harbor"})).json()
    assert any(h["item"]["title"] == EPISODE_TITLE for h in found["hits"])
    bad = await client.post("/api/presets", json={"name": SCRIPT, "query": IMG, "filters": {}})
    assert bad.headers["content-type"].startswith("application/json")


def test_templates_autoescape_the_hostile_set_directly() -> None:
    for h in HOSTILE:
        out = render.env.from_string("<p>{{ x }}</p><input value=\"{{ x }}\">").render(x=h)
        assert str(escape(h)) in out and "<script" not in out and "<img" not in out
