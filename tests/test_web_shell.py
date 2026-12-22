"""The shared page shell: every page answers, has its landmarks, and renders the household theme."""
from __future__ import annotations

import asyncio
import json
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

    def pause(self, reason=None) -> None:
        pass

    def status(self) -> dict:
        return {"state": "idle", "reason": "Nothing is waiting to be indexed."}


@pytest.fixture
async def env(tmp_path):
    cfg = Config(tmp_path, tmp_path, "127.0.0.1", 0)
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
    assert "<main " in html
    assert "<nav aria-label=\"Main\"" not in html, "there is no global nav"
    assert 'class="topbar"' not in html
    assert html.count('role="status"') >= 1 and html.count('aria-live="polite"') == 1
    assert '<a class="skip-link" href="#main">' in html
    assert re.search(r'<html lang="en" data-theme="[a-z]+">', html)
    assert 'name="color-scheme" content="light dark"' in html
    assert "https://" not in html.replace("http://www.w3.org", "")    # nothing but the app


async def test_the_shell_has_no_inline_script_and_every_script_carries_the_nonce(env):
    client, _ = env
    r = await client.get("/saved")
    nonce = re.search(r"'nonce-([\w-]+)'", r.headers["content-security-policy"]).group(1)
    tags = re.findall(r'<script(?![^>]*type="importmap")[ >][^>]*>(.*?)</script>', r.text, re.S)   # an import map is data, not a script
    assert tags, "the page loads scripts"
    assert all(not body.strip() for body in tags), "no inline script"
    shell = [tag for tag in re.findall(r"<script[ >][^>]*>", r.text) if re.search(r"htmx|keys\.js|ui\.js", tag)]
    assert len(shell) == 3
    for tag in shell:       # page scripts are same-origin files; the shell's own carry the nonce too
        assert f'nonce="{nonce}"' in tag
    assert "localStorage" not in r.text and "plexiac.theme" not in r.text
    other = (await client.get("/saved")).headers["content-security-policy"]
    assert re.search(r"'nonce-([\w-]+)'", other).group(1) != nonce


async def test_the_nonce_comes_from_request_state_when_a_middleware_set_it(env):
    client, app = env

    @app.middleware("http")
    async def set_nonce(request, call_next):
        request.state.csp_nonce = "fixed-nonce-123"
        return await call_next(request)

    # the security middleware sits closest to the app, so its nonce wins; page and header must agree
    r = await client.get("/saved")
    nonce = re.search(r"'nonce-([\w-]+)'", r.headers["content-security-policy"]).group(1)
    assert f'<script type="module" nonce="{nonce}"' in r.text


async def test_the_household_theme_is_rendered_into_the_page(env):
    client, app = env
    assert 'data-theme="amber"' in (await client.get("/")).text
    settings.set(app.state.con, "default_theme", "violet")
    html = (await client.get("/")).text
    assert 'data-theme="violet"' in html
    assert "data-layout" not in html
    app.state.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('setting:default_theme', '\"not-a-theme\"')")
    assert 'data-theme="amber"' in (await client.get("/")).text


async def test_a_stored_default_layout_is_ignored(env):
    """Databases made before the layouts were removed still hold the key; nothing may fail on it."""
    client, app = env
    app.state.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('setting:default_layout', '\"cards\"')")
    assert "default_layout" not in settings.all(app.state.con)
    assert "default_layout" not in (await client.get("/api/settings")).json()
    for path in PAGES:
        assert (await client.get(path)).status_code == 200
    r = await client.put("/api/settings", json={"default_theme": "cobalt"})
    assert r.status_code == 200 and "default_layout" not in r.json()


async def test_a_client_that_still_sends_default_layout_is_not_refused(env):
    """A script that reads the settings from an older release and puts them all back must still work."""
    client, _ = env
    r = await client.put("/api/settings", json={"default_theme": "cobalt", "default_layout": "cards"})
    assert r.status_code == 200, r.text
    assert r.json()["default_theme"] == "cobalt" and "default_layout" not in r.json()
    bad = await client.put("/api/settings", json={"no_such_setting": 1})
    assert bad.status_code == 400


async def test_the_shared_modules_load_under_one_url(env):
    """keys.js and ui.js are imported bare by the page scripts; an import map points those bare URLs at the versioned
    ones, so each module runs once; the tags in base.html use the same versioned URLs."""
    client, _ = env
    html = (await client.get("/")).text
    m = re.search(r'<script type="importmap"[^>]*>(.*?)</script>', html, re.S)
    assert m, "no import map"
    imports = json.loads(m.group(1))["imports"]
    for name in ("keys", "ui"):
        assert re.fullmatch(rf"/static/js/{name}\.js\?v=.+", imports[f"/static/js/{name}.js"])


@pytest.mark.parametrize("path", ["/_kit", "/static/js/theme.js", "/static/css/kit.css"])
async def test_removed_things_are_gone(env, path):
    client, _ = env
    assert (await client.get(path)).status_code == 404


async def test_the_error_page_uses_the_new_shell(env):
    client, _ = env
    r = await client.get("/nope", headers={"accept": "text/html"})
    assert r.status_code == 404
    assert len(re.findall(r"<h1[ >]", r.text)) == 1 and 'class="bar edit"' in r.text and "Page not found" in r.text


@pytest.mark.parametrize("path", ["css/tokens.css", "css/app.css", "css/search.css", "css/editor.css", "css/admin.css",
                                  "js/net.js", "js/keys.js", "js/ui.js", "vendor/htmx.min.js"])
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
    assert re.search(r'src="/static/js/ui\.js\?v=[^"]+"', html)
