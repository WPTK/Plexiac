"""The shared page shell: every stub page answers, has its landmarks, and renders the saved look."""
from __future__ import annotations

import asyncio
import re

import httpx
import pytest

from plexiac import settings
from plexiac.config import Config
from plexiac.web.app import create_app

PAGES = ["/", "/search", "/make/meme", "/make/strip", "/make/clip", "/saved", "/status",
         "/settings", "/setup", "/setup/connect"]


class IdleCrawler:
    async def run(self) -> None:
        await asyncio.Event().wait()

    def status(self) -> dict:
        return {"state": "idle", "reason": "Nothing is waiting to be indexed."}


@pytest.fixture
async def env(tmp_path):
    cfg = Config(tmp_path, tmp_path, "127.0.0.1", 0, None, None)
    app = create_app(cfg, crawler=IdleCrawler(), searcher_factory=lambda con: None, client_factory=lambda: None)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", follow_redirects=True) as client:
            yield client, app


@pytest.mark.parametrize("path", PAGES)
async def test_every_page_has_landmarks_and_one_heading(env, path):
    client, _ = env
    r = await client.get(path)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    html = r.text
    assert len(re.findall(r"<h1[ >]", html)) == 1
    for landmark in ("<main ", "<nav ", "<header "):
        assert landmark in html
    assert html.count('role="status"') >= 1 and html.count('aria-live="polite"') == 1
    assert '<a class="skip-link" href="#main">' in html
    assert re.search(r'<html lang="en" data-theme="[a-z]+" data-layout="[a-z]+">', html)
    assert "https://" not in html.replace("http://www.w3.org", "")    # nothing but the app


async def test_colour_scheme_meta_is_followed_by_the_nonced_script(env):
    client, _ = env
    html = (await client.get("/")).text
    m = re.search(r'<meta name="color-scheme" content="light dark">\s*<script nonce="([\w-]+)">(.*?)</script>', html, re.S)
    assert m, "the inline no-flash script must come right after the meta"
    script = m.group(2)
    assert "try{" in script and "catch" in script
    for key in ("color-scheme", "plexiac.theme", "plexiac.layout"):
        assert key in script
    # the same nonce is not reused between requests
    other = re.search(r'<script nonce="([\w-]+)">', (await client.get("/")).text)
    assert other.group(1) != m.group(1)


async def test_the_nonce_comes_from_request_state_when_a_middleware_set_it(env):
    client, app = env

    @app.middleware("http")
    async def set_nonce(request, call_next):
        request.state.csp_nonce = "fixed-nonce-123"
        return await call_next(request)

    # the security middleware sits closest to the app, so its nonce wins; page and header must agree
    r = await client.get("/saved")
    nonce = re.search(r"'nonce-([\w-]+)'", r.headers["content-security-policy"]).group(1)
    assert f'<script nonce="{nonce}">' in r.text


async def test_server_defaults_are_rendered_into_the_page(env):
    client, app = env
    html = (await client.get("/")).text
    assert 'data-theme="amber" data-layout="rows"' in html
    settings.set(app.state.con, "default_theme", "violet")
    settings.set(app.state.con, "default_layout", "panels")
    html = (await client.get("/")).text
    assert 'data-theme="violet" data-layout="panels"' in html
    app.state.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('setting:default_theme', '\"not-a-theme\"')")
    assert 'data-theme="amber"' in (await client.get("/")).text


async def test_nav_marks_the_current_destination(env):
    client, _ = env
    html = (await client.get("/saved")).text
    assert re.search(r'<a href="/saved" aria-current="page">', html)
    assert html.count('aria-current="page"') == 1


async def test_kit_is_hidden_without_the_dev_flag(env, monkeypatch):
    client, _ = env
    monkeypatch.delenv("PLEXIAC_DEV", raising=False)
    assert (await client.get("/_kit")).status_code == 404
    monkeypatch.setenv("PLEXIAC_DEV", "1")
    r = await client.get("/_kit")
    assert r.status_code == 200 and len(re.findall(r"<h1[ >]", r.text)) == 1


@pytest.mark.parametrize("path", ["css/tokens.css", "css/app.css", "js/theme.js", "js/net.js", "js/keys.js",
                                  "js/ui.js", "vendor/htmx.min.js"])
async def test_static_files_are_served_and_versioned_ones_are_cached(env, path):
    client, _ = env
    r = await client.get(f"/static/{path}")
    assert r.status_code == 200 and r.content
    versioned = await client.get(f"/static/{path}?v=1")
    assert "immutable" in versioned.headers["cache-control"]


async def test_pages_link_their_assets_with_a_version_and_a_root_path(env):
    client, _ = env
    html = (await client.get("/")).text
    assert re.search(r'href="/static/css/app\.css\?v=[^"]+"', html)
    assert re.search(r'src="/static/js/theme\.js\?v=[^"]+"', html)


async def test_every_theme_is_offered_in_the_appearance_sheet(env):
    from plexiac.web.themes import THEMES
    client, _ = env
    html = (await client.get("/")).text
    for t in THEMES:
        assert f'name="theme" value="{t.id}"' in html
    for layout in ("rows", "cards", "panels"):
        assert f'name="layout" value="{layout}"' in html
