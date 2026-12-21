"""The Host check (DNS rebinding), the cross-site rule, and the headers every response carries."""
from __future__ import annotations

import json

import httpx
import pytest

from plexiac import settings
from plexiac.config import Config, parse_allowed_hosts
from plexiac.web.security import host_allowed, host_name
from test_web_server import build, request_as, set_network

LISTED = ("plex.example", ".tail.example")


@pytest.mark.parametrize(("host", "allowed", "expected"), [
    ("127.0.0.1", (), True), ("127.0.0.1:7539", (), True), ("192.0.2.5", (), True), ("10.1.2.3:80", (), True),
    ("[::1]", (), True), ("[::1]:7539", (), True), ("[2001:db8::5]:7539", (), True),
    ("localhost", (), True), ("localhost:7539", (), True), ("LOCALHOST", (), True),
    ("plexiac", (), True), ("my-nas:7539", (), True),
    ("nas.local", (), True), ("nas.lan", (), True), ("nas.home.arpa", (), True), ("nas.internal:8080", (), True),
    ("attacker.example", (), False), ("attacker.example:7539", (), False), ("nas.local.attacker.example", (), False),
    ("evil.lan.example", (), False),
    ("box.tail1234.ts.net", (), True), ("box.tail1234.ts.net:8443", (), True), ("ts.net.attacker.example", (), False),
    ("evil.ts.net.example", (), False),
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
        with pytest.raises(ValueError) as e:
            parse_allowed_hosts(bad)
        assert "PLEXIAC" not in str(e.value) and "environment" not in str(e.value)


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(tmp_path, tmp_path / "media", "127.0.0.1", 0)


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
        assert body["field"] == "host" and "Web address" in body["error"] and "PLEXIAC" not in body["error"]
        page = await request_as(app, "192.0.2.50", "GET", "/", **{"Host": "<b>x</b>.example"})
        assert page.status_code == 421 and "<b>x</b>" not in page.text      # escaped, never raw
        page = await request_as(app, "192.0.2.50", "GET", "/", **evil)
        assert "attacker.example" in page.text and "Web address" in page.text
        assert "<style" not in page.text and "PLEXIAC" not in page.text and "restart" not in page.text


async def test_listed_names_and_ip_hosts_pass(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        set_network(app, allowed_hosts=list(LISTED))
        for host in ("plex.example", "box.tail.example:8443", "127.0.0.1:7539", "[::1]:7539", "nas.lan"):
            assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host=host)).status_code == 200, host
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="other.example")).status_code == 421
        ok = await request_as(app, "192.0.2.50", "POST", "/api/crawler/pause", Host="plex.example",
                              Origin="https://plex.example")
        assert ok.status_code == 200


async def test_a_star_stored_by_an_earlier_release_still_turns_the_check_off(cfg):
    """Saving a star is refused now; a value already stored is still read as it always was."""
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        con = app.state.con
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('setting:allowed_hosts', ?)", (json.dumps(["*"]),))
        con.commit()
        app.state.network.load(con)
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="anything.example")).status_code == 200


async def test_forwarded_host_is_checked_only_from_a_trusted_peer(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        set_network(app, trusted_proxies=["10.0.0.0/8"], allowed_hosts=["plex.example"])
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


async def test_a_change_applies_to_the_next_request_without_a_restart(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="plex.example")).status_code == 421
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as c:
            r = await c.put("/api/settings", json={"allowed_hosts": ["Plex.Example"]})
            assert r.status_code == 200 and r.json()["allowed_hosts"] == ["plex.example"]
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="plex.example")).status_code == 200
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as c:
            await c.put("/api/settings", json={"allowed_hosts": []})
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="plex.example")).status_code == 421


async def test_a_wrong_stored_value_cannot_lock_the_owner_out(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        con = app.state.con
        for key, junk in (("allowed_hosts", ["not a name!!", 5]), ("trusted_proxies", ["nonsense", None]),
                          ("root_path", "../../x y")):
            con.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        ("setting:" + key, json.dumps(junk)))
        con.commit()
        app.state.network.load(con)
        for host in ("127.0.0.1:7539", "192.0.2.5", "[2001:db8::5]:7539", "localhost", "nas", "nas.local", "nas.lan",
                     "nas.home.arpa", "nas.internal", "box.tail1234.ts.net"):
            assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host=host)).status_code == 200, host
        # a star stored with other entries is just as wrong; the numbers still work and the names stay refused
        con.execute("UPDATE meta SET value = ? WHERE key = 'setting:allowed_hosts'", (json.dumps(["*", "a.example"]),))
        con.commit()
        app.state.network.load(con)
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="192.0.2.5")).status_code == 200
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="attacker.example")).status_code == 421


async def test_a_tailscale_style_request_is_answered_and_a_foreign_post_is_not(cfg):
    """Nothing is set: an https name under .ts.net and a peer that is not loopback."""
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        name = "box.tail1234.ts.net"
        base = {"Host": name}
        peer = "100.64.0.9"
        assert (await request_as(app, peer, "GET", "/healthz", **base)).status_code == 200
        same = await request_as(app, peer, "POST", "/api/crawler/pause", Origin=f"https://{name}", **base)
        assert same.status_code == 200, same.text
        other = await request_as(app, peer, "POST", "/api/crawler/pause", Origin="https://attacker.example", **base)
        assert other.status_code == 403
        # a name merely containing the suffix is not a tailnet name
        fake = await request_as(app, peer, "GET", "/healthz", Host="box.ts.net.attacker.example")
        assert fake.status_code == 421


async def test_requests_never_read_the_settings_and_a_save_reloads_them_once(cfg, monkeypatch):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        loads = []
        original = type(app.state.network).load
        monkeypatch.setattr(type(app.state.network), "load", lambda self, con: (loads.append(1), original(self, con))[1])
        reads = []
        real_all = settings.all
        monkeypatch.setattr(settings, "all", lambda con: (reads.append(1), real_all(con))[1])
        for _ in range(5):
            assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="nas.local")).status_code == 200
            assert (await request_as(app, "127.0.0.1", "GET", "/healthz", Host="127.0.0.1")).status_code == 200
        assert reads == [] and loads == []
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as c:
            assert (await c.put("/api/settings", json={"root_path": "/x"})).status_code == 200
        assert loads == [1]


async def test_a_stored_row_that_is_not_json_cannot_stop_the_app(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        con = app.state.con
        con.execute("INSERT INTO meta(key, value) VALUES ('setting:allowed_hosts', '{not json') "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value")
        con.commit()
        app.state.network.load(con)
        assert app.state.network.snapshot.allowed_hosts == ()
        assert (await request_as(app, "192.0.2.50", "GET", "/healthz", Host="nas.local")).status_code == 200


async def test_a_forged_forwarded_host_cannot_stand_in_for_a_foreign_raw_host(cfg):
    """A trusted range that covers ordinary browsers (a container gateway range) must not let a page on another
    site pass the host check by sending its own X-Forwarded-Host."""
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        set_network(app, trusted_proxies=["10.0.0.0/8"], allowed_hosts=["plex.example"])
        forged = {"Host": "evil.example", "X-Forwarded-Host": "192.0.2.10"}
        for peer in ("10.1.1.1", "192.0.2.50"):
            r = await request_as(app, peer, "GET", "/healthz", **forged)
            assert r.status_code == 421, ("GET", peer)
            r = await request_as(app, peer, "POST", "/settings/web", Origin="null", **{"Sec-Fetch-Site": "same-origin"},
                                 **forged)
            assert r.status_code == 421, ("POST", peer)
        # a real proxy: the raw Host is an allowed name or an address, the forwarded name is allowed
        for raw in ("192.0.2.10:7539", "plex.example", "proxy"):
            r = await request_as(app, "10.1.1.1", "GET", "/healthz", Host=raw, **{"X-Forwarded-Host": "plex.example"})
            assert r.status_code == 200, raw
        # an untrusted client is unchanged: its own Host is checked, a forwarded header is ignored
        r = await request_as(app, "192.0.2.50", "GET", "/healthz", Host="plex.example",
                             **{"X-Forwarded-Host": "evil.example"})
        assert r.status_code == 200
