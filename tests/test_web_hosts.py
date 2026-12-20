"""The Host check (DNS rebinding), the cross-site rule, and the headers every response carries."""
from __future__ import annotations

import httpx
import pytest

from plexiac.config import Config, parse_allowed_hosts
from plexiac.web.security import host_allowed, host_name
from test_web_server import build, request_as

LISTED = ("plex.example", ".tail.example")


@pytest.mark.parametrize(("host", "allowed", "expected"), [
    ("127.0.0.1", (), True), ("127.0.0.1:7539", (), True), ("192.0.2.5", (), True), ("10.1.2.3:80", (), True),
    ("[::1]", (), True), ("[::1]:7539", (), True), ("[2001:db8::5]:7539", (), True),
    ("localhost", (), True), ("localhost:7539", (), True), ("LOCALHOST", (), True),
    ("plexiac", (), True), ("my-nas:7539", (), True),
    ("nas.local", (), True), ("nas.lan", (), True), ("nas.home.arpa", (), True), ("nas.internal:8080", (), True),
    ("attacker.example", (), False), ("attacker.example:7539", (), False), ("nas.local.attacker.example", (), False),
    ("evil.lan.example", (), False),
    ("plex.example", LISTED, True), ("PLEX.Example:443", LISTED, True), ("plex.example.", LISTED, True),
    ("other.example", LISTED, False), ("xplex.example", LISTED, False),
    ("box.tail.example", LISTED, True), ("a.b.tail.example", LISTED, True), ("tail.example", LISTED, False),
    ("anything.example", ("*",), True), ("", ("*",), True),
    ("", (), False), (None, (), False), ("a" * 300 + ".example", LISTED, False), ("a b", (), False),
    ("a.example/x", (), False), ("[::1", (), False),
])
def test_host_table(host, allowed, expected):
    assert host_allowed(host, allowed) is expected


def test_host_name_strips_port_case_and_brackets():
    assert host_name("Plex.Example:443") == "plex.example"
    assert host_name("[::1]:80") == "::1"
    assert host_name("x" * 256) is None


def test_allowed_hosts_setting_is_parsed_and_checked():
    assert parse_allowed_hosts(None) == ()
    assert parse_allowed_hosts("Plex.Example, .tail.example.") == ("plex.example", ".tail.example")
    assert parse_allowed_hosts("*") == ("*",)
    for bad in ("a.example:80", "*,a.example", "a b", "http://a.example"):
        with pytest.raises(ValueError, match="PLEXIAC_ALLOWED_HOSTS"):
            parse_allowed_hosts(bad)


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(tmp_path, tmp_path / "media", "127.0.0.1", 0, None, None)


def cfg_with(cfg, **kw) -> Config:
    return Config(cfg.data_dir, cfg.media_root, "127.0.0.1", 0, None, None, **kw)


async def test_rebinding_reproduction_is_refused_for_reads_and_writes(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        evil = {"Host": "attacker.example:7539", "Origin": "http://attacker.example:7539"}
        for method, path in (("POST", "/api/crawler/pause"), ("DELETE", "/api/plex/server"), ("GET", "/api/plex/state"),
                             ("GET", "/healthz"), ("GET", "/static/css/app.css"), ("GET", "/")):
            r = await request_as(app, "192.0.2.50", method, path, **evil)
            assert r.status_code == 421, (method, path, r.status_code)
            assert r.headers["cross-origin-resource-policy"] == "same-origin"
            assert "content-security-policy" in r.headers
        body = (await request_as(app, "192.0.2.50", "GET", "/api/plex/state", **evil)).json()
        assert body["field"] == "host" and "PLEXIAC_ALLOWED_HOSTS=attacker.example" in body["error"]
        page = await request_as(app, "192.0.2.50", "GET", "/", **{"Host": "<b>x</b>.example"})
        assert page.status_code == 421 and "<b>x</b>" not in page.text      # escaped, never raw
        page = await request_as(app, "192.0.2.50", "GET", "/", **evil)
        assert "PLEXIAC_ALLOWED_HOSTS=attacker.example" in page.text and "<style" not in page.text


async def test_listed_names_and_ip_hosts_pass(cfg):
    app, *_ = await build(cfg_with(cfg, allowed_hosts=LISTED))
    async with app.router.lifespan_context(app):
        for host in ("plex.example", "box.tail.example:8443", "127.0.0.1:7539", "[::1]:7539", "nas.lan"):
            assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host=host)).status_code == 200, host
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="other.example")).status_code == 421
        ok = await request_as(app, "192.0.2.50", "POST", "/api/crawler/pause", Host="plex.example",
                              Origin="https://plex.example")
        assert ok.status_code == 200


async def test_star_turns_the_check_off(cfg):
    app, *_ = await build(cfg_with(cfg, allowed_hosts=("*",)))
    async with app.router.lifespan_context(app):
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="anything.example")).status_code == 200


async def test_forwarded_host_is_checked_only_from_a_trusted_peer(cfg):
    app, *_ = await build(cfg_with(cfg, trusted_proxies=("10.0.0.0/8",), allowed_hosts=("plex.example",)))
    async with app.router.lifespan_context(app):
        for forwarded, peer, status in (("plex.example", "10.1.1.1", 200),      # trusted proxy: the forwarded name counts
                                        ("evil.example", "10.1.1.1", 421),
                                        ("evil.example", "192.0.2.50", 200)):   # untrusted: Host ("test") is checked
            r = await request_as(app, peer, "GET", "/healthz", **{"X-Forwarded-Host": forwarded})
            assert r.status_code == status, (forwarded, peer)
        r = await request_as(app, "192.0.2.50", "GET", "/healthz", **{"Host": "evil.example",
                                                                        "X-Forwarded-Host": "plex.example"})
        assert r.status_code == 421                                              # a forwarded name cannot launder a bad Host


async def test_cross_site_fetch_is_refused_whatever_origin_says(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        r = await request_as(app, "192.0.2.50", "POST", "/api/crawler/pause", Host="test",
                             Origin="http://test", **{"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403


async def test_every_kind_of_response_carries_corp_and_the_other_headers(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            for method, path, kw in (("GET", "/", {}), ("GET", "/api/status", {}), ("GET", "/static/css/app.css", {}),
                                     ("GET", "/nothing-here", {"headers": {"Accept": "text/html"}}),
                                     ("GET", "/api/nothing", {}),
                                     ("POST", "/api/crawler/pause", {"headers": {"Origin": "http://evil.example"}})):
                r = await c.request(method, path, **kw)
                assert r.headers.get("cross-origin-resource-policy") == "same-origin", (path, r.status_code)
                assert r.headers.get("x-content-type-options") == "nosniff"


async def test_no_route_is_registered_twice(cfg):
    app, *_ = await build(cfg)
    seen: dict[tuple[str, str], int] = {}

    def walk(routes, prefix: str) -> None:
        for route in routes:
            inner = getattr(route, "original_router", None)          # an included router (this FastAPI nests them)
            if inner is not None:
                walk(inner.routes, prefix + route.include_context.prefix)
                continue
            for method in getattr(route, "methods", None) or ():
                if method != "HEAD":
                    key = (method, prefix + getattr(route, "path", ""))
                    seen[key] = seen.get(key, 0) + 1
    walk(app.routes, "")
    assert ("GET", "/saved") in seen and ("POST", "/api/crawler/pause") in seen
    assert [key for key, n in seen.items() if n > 1] == []
