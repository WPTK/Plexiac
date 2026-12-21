"""Settings, Web address: the page, its errors, the origin check, and that a save applies at once."""
from __future__ import annotations

import re

import httpx
import pytest

from plexiac import settings
from plexiac.config import Config
from test_web_server import build, request_as

HTML = {"Accept": "text/html"}


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(tmp_path, tmp_path / "media", "127.0.0.1", 0)


async def client(app, **headers) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                             headers={**HTML, **headers})


async def test_settings_has_one_row_that_opens_the_page(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app), await client(app) as c:
        html = (await c.get("/settings")).text
        assert re.search(r'<h2 id="h-web">Web address</h2>\s*<p class="row"><a href="/settings/web">Change address</a>', html)
        page = await c.get("/settings/web")
        assert page.status_code == 200
        assert len(re.findall(r"<h1[ >]", page.text)) == 1 and "Web address" in page.text
        assert page.text.count('class="btn main"') == 1 and ">Save<" in page.text
        for label in ("Extra names", "Proxy address", "Path"):
            assert f"<span>{label}</span>" in page.text
        assert not re.search(r"\sstyle=|<style|\son[a-z]+=", page.text)
        assert not re.search(r"(?i)\b(host header|cidr|env|restart)\b", page.text)


async def test_saving_stores_the_values_and_applies_them_at_once(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app), await client(app, Origin="http://test") as c:
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="plex.example")).status_code == 421
        r = await c.post("/settings/web", data={"hosts": "Plex.Example, .tail.example", "proxies": "10.0.0.0/8",
                                                "path": "plexiac/"})
        assert r.status_code == 303 and r.headers["location"].endswith("/settings/web?saved=1")
        assert 'data-announce="Saved."' in (await c.get(r.headers["location"])).text
        con = app.state.con
        assert settings.get(con, "allowed_hosts") == ["plex.example", ".tail.example"]
        assert settings.get(con, "trusted_proxies") == ["10.0.0.0/8"] and settings.get(con, "root_path") == "/plexiac"
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="plex.example")).status_code == 200
        shown = (await c.get("/settings/web")).text
        assert 'value="plex.example, .tail.example"' in shown and 'value="/plexiac"' in shown
        # emptying the fields puts everything back to the defaults
        await c.post("/settings/web", data={"hosts": "", "proxies": "", "path": ""})
        assert settings.get(con, "allowed_hosts") == [] and settings.get(con, "root_path") == ""
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="plex.example")).status_code == 421


async def test_a_sub_path_applies_without_a_restart(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app), await client(app, Origin="http://test") as c:
        await c.post("/settings/web", data={"hosts": "", "proxies": "10.0.0.0/8", "path": "/plexiac"})
        proxied = httpx.ASGITransport(app=app, client=("10.1.1.1", 40000))
        async with httpx.AsyncClient(transport=proxied, base_url="http://test", headers=HTML) as p:
            html = (await p.get("/settings")).text
        assert 'href="/plexiac/settings/web"' in html


async def test_each_error_shows_next_to_its_field_and_keeps_what_was_typed(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app), await client(app, Origin="http://test") as c:
        r = await c.post("/settings/web", data={"hosts": "good.example, bad name", "proxies": "nonsense", "path": "a b"})
        assert r.status_code == 200
        for field in ("hosts", "proxies", "path"):
            assert re.search(rf'id="w-{field}-err"[^>]*>.*?</p>', r.text, re.S), field
            assert f'aria-describedby="w-{field}-err"' in r.text
        assert 'value="good.example, bad name"' in r.text and 'value="nonsense"' in r.text
        assert "PLEXIAC" not in r.text and "Saved." not in r.text
        assert settings.get(app.state.con, "allowed_hosts") == []        # nothing was stored


async def test_the_page_has_the_origin_check(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app), await client(app) as c:
        for origin in ("https://attacker.example", "null"):
            r = await c.post("/settings/web", data={"hosts": "evil.example"}, headers={"Origin": origin})
            assert r.status_code == 403
        r = await c.post("/settings/web", data={"hosts": "evil.example"}, headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403
        assert settings.get(app.state.con, "allowed_hosts") == []


async def test_a_field_that_is_too_long_is_refused_next_to_its_field(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app), await client(app, Origin="http://test") as c:
        r = await c.post("/settings/web", data={"hosts": "a.example," * 400, "proxies": "", "path": ""})
        assert r.status_code == 200 and re.search(r'id="w-hosts-err"[^>]*>.*?too long', r.text, re.S)
        assert settings.get(app.state.con, "allowed_hosts") == []


@pytest.mark.parametrize(("field", "value", "stored"), [
    ("hosts", "*", "allowed_hosts"), ("proxies", "0.0.0.0/0", "trusted_proxies"), ("proxies", "::/0", "trusted_proxies"),
    ("proxies", "10.0.0.0/7", "trusted_proxies"), ("proxies", "2001::/15", "trusted_proxies")])
async def test_a_star_or_a_range_that_covers_everything_is_refused_next_to_its_field(cfg, field, value, stored):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app), await client(app, Origin="http://test") as c:
        r = await c.post("/settings/web", data={"hosts": "", "proxies": "", "path": "", field: value})
        assert r.status_code == 200 and re.search(rf'id="w-{field}-err"[^>]*>.*?</p>', r.text, re.S)
        assert f'value="{value}"' in r.text and "Saved." not in r.text
        assert settings.get(app.state.con, stored) == []
