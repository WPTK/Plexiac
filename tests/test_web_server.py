"""The M3 server additions: Plex connection, libraries and paths, housekeeping, setup, headers and the origin guard.

plex.tv and the Plex server are faked with httpx.MockTransport. Every Plex test also asserts that no token string
shows up in a response, a log record or an error message.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time

import httpx
import pytest
from fastapi import Request

from plexiac import db, settings, version
from plexiac.config import Config, parse_trusted_proxies
from plexiac.crawler.worker import Crawler, default_client_factory
from plexiac.db import transaction
from plexiac.index import store
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.plex import connection
from plexiac.web.app import create_app
from plexiac.web.security import cross_site_reason, is_trusted, parse_networks
from test_crawler_support import add_item as add_job_item
from test_crawler_support import add_library
from test_index_support import add_item, say
from test_web_api import FakeCrawler, FakeSearcher

ACCOUNT, SERVER, TYPED = "acct-secret-111", "srv-secret-222", "typed-secret-333"
SECRETS = (ACCOUNT, SERVER, TYPED)
LOCAL, REMOTE, RELAY = "http://192.0.2.10:32400", "https://remote.example:32400", "https://relay.example:443"


class FakePlexTv:
    def __init__(self) -> None:
        self.polls = 0
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/api/v2/pins":
            return httpx.Response(201, json={"id": 5, "code": "ABCD"})
        if path == "/api/v2/pins/5":
            self.polls += 1
            return httpx.Response(200, json={"id": 5, "authToken": ACCOUNT if self.polls > 1 else None})
        if path == "/api/v2/resources":
            if request.headers.get("x-plex-token") != ACCOUNT:
                return httpx.Response(401)
            return httpx.Response(200, json=[
                {"name": "Shared Box", "provides": "server", "owned": False, "clientIdentifier": "m2",
                 "accessToken": "other-token", "connections": [{"uri": "http://192.0.2.99:32400", "local": True}]},
                {"name": "My Server", "provides": "server", "owned": True, "clientIdentifier": "m1",
                 "accessToken": SERVER, "connections": [
                     {"uri": RELAY, "local": False, "relay": True}, {"uri": REMOTE, "local": False},
                     {"uri": LOCAL, "local": True}]},
                {"name": "A Phone", "provides": "client", "connections": []}])
        return httpx.Response(404)


class FakePlexServer:
    def __init__(self, token: str, machine_id: str | None = "m1") -> None:
        self.token, self.machine_id = token, machine_id

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("x-plex-token") != self.token:
            return httpx.Response(401)
        box = {"friendlyName": "My Server", "version": "1.2.3"}
        if self.machine_id:
            box["machineIdentifier"] = self.machine_id
        return httpx.Response(200, json={"MediaContainer": box})


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused to " + str(request.url), request=request)


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(tmp_path, tmp_path / "media", "127.0.0.1", 0)


class Env:
    def __init__(self, app, client, plextv, searcher):
        self.app, self.client, self.plextv, self.searcher = app, client, plextv, searcher
        self.con = app.state.con

    def assert_no_secret(self, *texts: str) -> None:
        for text in texts:
            for secret in SECRETS:
                assert secret not in text


async def build(cfg, *, plex_server=None, searcher=None, **kw):
    plextv = FakePlexTv()
    searcher = searcher or FakeSearcher([])
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=(lambda con: searcher) if searcher != "real" else None,
                     plextv_transport=httpx.MockTransport(plextv),
                     plex_transport=httpx.MockTransport(plex_server or FakePlexServer(SERVER)), **kw)
    return app, plextv, searcher


@pytest.fixture
async def env(cfg, caplog):
    caplog.set_level(logging.DEBUG)
    app, plextv, searcher = await build(cfg)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Env(app, client, plextv, searcher)
    for record in caplog.records:
        for secret in SECRETS:
            assert secret not in record.getMessage()
            assert secret not in str(record.__dict__.get("exc_info", ""))


# ---- Plex connection ---------------------------------------------------------------------------------------------

async def sign_in(env: Env) -> None:
    r = await env.client.post("/api/plex/pin")
    assert r.status_code == 200
    assert (await env.client.get("/api/plex/pin/5")).json() == {"done": False}
    r = await env.client.get("/api/plex/pin/5")
    assert r.json() == {"done": True}


async def test_pin_flow_picks_a_server_and_saves_its_own_token(env):
    c = env.client
    r = await c.post("/api/plex/pin")
    body = r.json()
    assert set(body) == {"id", "code", "link"} and body["id"] == 5 and body["code"] == "ABCD"
    assert body["link"].startswith("https://app.plex.tv/auth#?clientID=")
    assert (await c.get("/api/plex/pin/5")).json() == {"done": False}
    done = await c.get("/api/plex/pin/5")
    assert done.json() == {"done": True}
    env.assert_no_secret(r.text, done.text)

    servers = await c.get("/api/plex/servers")
    env.assert_no_secret(servers.text)
    listed = servers.json()["servers"]
    assert [s["name"] for s in listed] == ["My Server", "Shared Box"]        # owned first
    assert [x["uri"] for x in listed[0]["connections"]] == [LOCAL, REMOTE, RELAY]    # local first, relay last
    assert set(listed[0]) == {"name", "owned", "connections"}
    assert set(listed[0]["connections"][0]) == {"uri", "local", "relay"}

    chosen = await c.post("/api/plex/server", json={"uri": LOCAL})
    assert chosen.status_code == 200, chosen.text
    env.assert_no_secret(chosen.text)
    assert chosen.json() == {"configured": True, "url": LOCAL, "server_name": "My Server",
                             "version": "1.2.3", "plex_token_set": True}
    assert (await c.get("/api/plex/state")).json() == chosen.json()
    env.assert_no_secret((await c.get("/api/settings")).text)
    # the server's own token went to the server, and no server token ever went to plex.tv
    assert all(r.headers.get("x-plex-token") in (None, ACCOUNT) for r in env.plextv.seen)
    # the sign-in state is gone once a server is chosen
    assert (await c.get("/api/plex/servers")).status_code == 409
    # the stored connection is what the default client factory builds from
    client = default_client_factory(env.app.state.cfg, env.app.state.con_factory)()
    assert client._http.headers["x-plex-token"] == SERVER and str(client._http.base_url).rstrip("/") == LOCAL
    await client.aclose()


async def test_typed_in_address_is_validated_then_saved(env):
    env.app.state.plex_transport = httpx.MockTransport(FakePlexServer(TYPED))
    r = await env.client.post("/api/plex/server", json={"url": "http://192.0.2.10:32400/", "token": TYPED})
    assert r.status_code == 200 and r.json()["url"] == "http://192.0.2.10:32400"
    env.assert_no_secret(r.text)
    assert (await env.client.get("/api/setup")).json() == {"step": "libraries"}


async def test_client_identifier_is_stable(env):
    first = (await env.client.post("/api/plex/pin")).json()
    await env.client.post("/api/plex/pin")
    ids = {r.headers["x-plex-client-identifier"] for r in env.plextv.seen}
    assert len(ids) == 1 and first["link"].count(next(iter(ids))) == 1


async def test_disconnect_forgets_the_server_and_keeps_the_index(env):
    env.app.state.plex_transport = httpx.MockTransport(FakePlexServer(TYPED))
    lib = add_library(env.con)
    add_job_item(env.con, lib, "A Film", lane=None)
    await env.client.post("/api/plex/server", json={"url": "http://192.0.2.10:32400", "token": TYPED})
    r = await env.client.delete("/api/plex/server")
    assert r.status_code == 200 and r.json()["configured"] is False and r.json()["plex_token_set"] is False
    assert env.con.execute("SELECT COUNT(*) FROM item").fetchone()[0] == 1
    assert env.con.execute("SELECT COUNT(*) FROM meta WHERE key LIKE 'plex:%'").fetchone()[0] == 0


@pytest.mark.parametrize(("body", "field"), [
    ({}, "url"),
    ({"url": ""}, "url"),
    ({"url": "plex.local"}, "url"),
    ({"url": "ftp://x"}, "url"),
    ({"url": "http://user:pw@host:32400", "token": TYPED}, "url"),
    ({"url": "http://host:99999", "token": TYPED}, "url"),
    ({"url": "http://host:32400"}, "token"),
    ({"url": "http://host:32400", "token": "  "}, "token"),
    ({"uri": "http://not.in/the/list"}, "uri"),
    ({"uri": 5}, "uri"),
])
async def test_choose_server_validation(env, body, field):
    r = await env.client.post("/api/plex/server", json=body)
    assert r.status_code == 422, r.text
    assert r.json()["field"] == field and r.json()["error"]
    env.assert_no_secret(r.text)
    assert (await env.client.get("/api/plex/state")).json()["configured"] is False


async def test_choose_server_needs_json_object(env):
    assert (await env.client.post("/api/plex/server", content=b"{")).status_code == 400
    assert (await env.client.post("/api/plex/server", json=[1])).status_code == 400


async def test_unreachable_server_is_a_plain_error_without_secrets(env):
    env.app.state.plex_transport = httpx.MockTransport(unreachable)
    r = await env.client.post("/api/plex/server", json={"url": "http://192.0.2.10:32400", "token": TYPED})
    assert r.status_code == 422 and r.json()["field"] == "url"
    assert "Could not reach a Plex server" in r.json()["error"]
    env.assert_no_secret(r.text)
    assert (await env.client.get("/api/plex/state")).json()["configured"] is False


async def test_refused_token_and_a_server_that_is_not_plex(env):
    r = await env.client.post("/api/plex/server", json={"url": "http://192.0.2.10:32400", "token": "wrong-token"})
    assert r.status_code == 422 and r.json()["field"] == "token"
    env.app.state.plex_transport = httpx.MockTransport(FakePlexServer(TYPED, machine_id=None))
    r = await env.client.post("/api/plex/server", json={"url": "http://192.0.2.10:32400", "token": TYPED})
    assert r.status_code == 422 and "does not look like a Plex server" in r.json()["error"]


async def test_pin_errors(env):
    assert (await env.client.get("/api/plex/pin/99")).status_code == 404
    assert (await env.client.get("/api/plex/servers")).status_code == 409
    env.app.state.plextv_transport = httpx.MockTransport(unreachable)
    r = await env.client.post("/api/plex/pin")
    assert r.status_code == 502 and "plex.tv" in r.json()["error"]


async def test_pending_sign_in_expires(cfg):
    now = [1000.0]
    app, *_ = await build(cfg, clock=lambda: now[0])
    async with app.router.lifespan_context(app):  # noqa: SIM117
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            await c.post("/api/plex/pin")
            await c.get("/api/plex/pin/5")
            assert (await c.get("/api/plex/pin/5")).json() == {"done": True}
            now[0] += 601
            r = await c.get("/api/plex/servers")
            assert r.status_code == 409 and "Sign in" in r.json()["error"]


async def test_expired_account_token_asks_to_sign_in_again(env):
    await sign_in(env)
    env.app.state.plex_pending["token"] = "stale"
    r = await env.client.get("/api/plex/servers")
    assert r.status_code == 409 and "expired" in r.json()["error"]
    assert env.app.state.plex_pending["token"] is None


# ---- libraries, paths, setup -------------------------------------------------------------------------------------

async def test_libraries_list_toggle_and_validation(env):
    lib = add_library(env.con, "Example Films")
    add_job_item(env.con, lib, "A Film", lane=None)
    gone = add_job_item(env.con, lib, "Gone Film", lane=None, gone=1)
    assert gone
    r = await env.client.get("/api/libraries")
    assert r.json() == {"libraries": [{"id": lib, "title": "Example Films", "kind": "movie", "enabled": True,
                                       "items": 1, "indexed": 0, "path_ok": None, "synced_at": None}]}
    r = await env.client.put(f"/api/libraries/{lib}", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    for body, field in (({"enabled": "no"}, "enabled"), ({}, "enabled"), ({"title": "x"}, "title")):
        r = await env.client.put(f"/api/libraries/{lib}", json=body)
        assert r.status_code in (400, 422) and r.json()["field"] == field
    assert (await env.client.put("/api/libraries/999", json={"enabled": True})).status_code == 404
    assert (await env.client.get("/api/libraries")).json()["libraries"][0]["enabled"] is False


async def test_paths_check_reports_one_sample_per_library(env, tmp_path):
    media = tmp_path / "media" / "films"
    media.mkdir(parents=True)
    (media / "a.mkv").write_bytes(b"x")
    lib = add_library(env.con, "Example Films")
    add_job_item(env.con, lib, "A Film", lane=None, file="/plex/films/a.mkv")
    other = add_library(env.con, "Example Shows", "show")
    add_job_item(env.con, other, "An Episode", lane=None, file="/plex/shows/missing.mkv")
    settings.set(env.con, "path_mappings", [["/plex/films", str(media)], ["/plex/shows", str(tmp_path / "nowhere")]])
    r = await env.client.post("/api/paths/check")
    assert r.status_code == 200, r.text
    by_title = {x["title"]: x for x in r.json()["libraries"]}
    assert by_title["Example Films"] == {"library_id": lib, "title": "Example Films", "plex_path": "/plex/films/a.mkv",
                                         "mapped_path": str(media / "a.mkv"), "readable": True}
    assert by_title["Example Shows"]["readable"] is False
    assert by_title["Example Shows"]["plex_path"] == "/plex/shows/missing.mkv"
    libs = {x["title"]: x["path_ok"] for x in (await env.client.get("/api/libraries")).json()["libraries"]}
    assert libs == {"Example Films": True, "Example Shows": False}


async def test_paths_check_ignores_anything_the_client_sends(env):
    lib = add_library(env.con)
    add_job_item(env.con, lib, "A Film", lane=None, file="/plex/films/a.mkv")
    r = await env.client.post("/api/paths/check", json={"path": "C:/Windows", "plex_path": "/etc"})
    assert r.status_code == 200
    assert "Windows" not in r.text and "/etc" not in r.text


async def test_setup_steps(env):
    async def step() -> str:
        return (await env.client.get("/api/setup")).json()["step"]
    assert await step() == "connect"
    env.app.state.plex_transport = httpx.MockTransport(FakePlexServer(TYPED))
    await env.client.post("/api/plex/server", json={"url": "http://192.0.2.10:32400", "token": TYPED})
    assert await step() == "libraries"
    lib = add_library(env.con)
    add_job_item(env.con, lib, "A Film", lane=None)
    env.con.execute("UPDATE library SET synced_at = 1")
    assert await step() == "files"                     # never checked
    env.con.execute("UPDATE library SET path_ok = 0")
    assert await step() == "files"
    env.con.execute("UPDATE library SET path_ok = 1")
    assert await step() == "done"
    env.con.execute("UPDATE library SET path_ok = 0, enabled = 0")
    assert await step() == "done"                      # a library that is switched off is not checked


async def test_setup_step_with_a_saved_connection(cfg):
    app, *_ = await build(cfg)
    async with app.router.lifespan_context(app):
        connection.save(app.state.con, "http://plex.test:32400", TYPED, {"name": "Saved"})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            assert (await c.get("/api/setup")).json() == {"step": "libraries"}


# ---- housekeeping ------------------------------------------------------------------------------------------------

async def test_version_reports_tools_and_a_missing_ffmpeg_is_not_an_error(env):
    r = await env.client.get("/api/version")
    body = r.json()
    assert r.status_code == 200 and body["app"] == version()
    assert body["python"].count(".") == 2 and body["sqlite"].count(".") >= 1
    assert set(body["ffmpeg"]) == {"available", "version"}
    env.app.state.ffmpeg = {"available": False, "version": None}
    assert (await env.client.get("/api/version")).json()["ffmpeg"] == {"available": False, "version": None}


def test_ffmpeg_lookup_failure_is_reported(monkeypatch):
    from plexiac import sysinfo
    sysinfo.ffmpeg_info.cache_clear()
    monkeypatch.setattr(sysinfo.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    assert sysinfo.ffmpeg_info() == {"available": False, "version": None}
    sysinfo.ffmpeg_info.cache_clear()


async def test_status_reports_search_ready(env):
    async with asyncio.timeout(5):
        while not (await env.client.get("/api/status")).json()["search_ready"]:
            await asyncio.sleep(0.01)


# ---- headers and the origin guard --------------------------------------------------------------------------------

async def test_security_headers_and_nonce(env):
    seen = {}

    @env.app.get("/_nonce")
    async def nonce(request: Request) -> dict:
        seen["nonce"] = request.state.csp_nonce
        return {}
    env.app.router.routes.insert(0, env.app.router.routes.pop())
    r = await env.client.get("/_nonce")
    csp = r.headers["content-security-policy"]
    assert f"script-src 'self' 'nonce-{seen['nonce']}'" in csp
    for part in ("default-src 'self'", "img-src 'self' blob: data:", "media-src 'self' blob:", "style-src 'self'",
                 "frame-ancestors 'none'", "base-uri 'none'", "form-action 'self'"):
        assert part in csp
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["referrer-policy"] == "no-referrer"
    other = await env.client.get("/healthz")
    assert other.headers["content-security-policy"] != csp          # a fresh nonce per request
    refused = await env.client.post("/api/crawler/pause", headers={"Origin": "http://evil.example"})
    assert refused.status_code == 403 and "content-security-policy" in refused.headers


@pytest.mark.parametrize(("method", "origin", "fetch_site", "host", "refused"), [
    ("GET", "http://evil.example", None, "app.lan", False),           # reads are never guarded
    ("POST", None, None, "app.lan", False),                          # curl and scripts
    ("POST", "http://app.lan", None, "app.lan", False),
    ("PUT", "http://app.lan:7539", None, "app.lan:7539", False),
    ("DELETE", "https://app.lan", None, "app.lan", False),            # the proxy may speak TLS; the host is the test
    ("POST", "http://evil.example", None, "app.lan", True),
    ("POST", "http://app.lan:8000", None, "app.lan", True),           # another port is another origin
    ("PATCH", "null", None, "app.lan", True),
    ("POST", "null", "same-origin", "app.lan", False),                # a plain form POST under no-referrer
    ("POST", "null", "cross-site", "app.lan", True),
    ("POST", "not a url", None, "app.lan", True),
    ("POST", "http://app.lan", None, None, True),
    ("POST", None, "cross-site", "app.lan", True),
    ("POST", None, "same-site", "app.lan", True),
    ("POST", None, "same-origin", "app.lan", False),
    ("POST", None, "none", "app.lan", False),
    ("POST", "http://app.lan", "cross-site", "app.lan", True),        # a cross-site fetch is refused whatever Origin says
    ("post", "http://evil.example", None, "app.lan", True),
])
def test_origin_guard_table(method, origin, fetch_site, host, refused):
    assert (cross_site_reason(method, origin, fetch_site, host) is not None) is refused


@pytest.mark.parametrize(("peer", "trusted", "expected"), [
    ("127.0.0.1", ["127.0.0.1", "::1"], True),
    ("::1", ["127.0.0.1", "::1"], True),
    ("192.0.2.7", ["127.0.0.1", "::1"], False),
    ("10.1.2.3", ["10.0.0.0/8"], True),
    ("11.1.2.3", ["10.0.0.0/8"], False),
    ("::ffff:10.1.2.3", ["10.0.0.0/8"], True),
    ("2001:db8::5", ["2001:db8::/32"], True),
    ("2001:db8::5", ["10.0.0.0/8"], False),
    (None, ["127.0.0.1"], False),
    ("not-an-address", ["127.0.0.1"], False),
    ("127.0.0.1", [], False),
])
def test_proxy_trust_table(peer, trusted, expected):
    assert is_trusted(peer, parse_networks(trusted)) is expected


def test_trusted_proxies_setting_is_parsed_and_checked():
    assert parse_trusted_proxies(None) == ()
    assert parse_trusted_proxies("10.0.0.0/8, 192.0.2.7") == ("10.0.0.0/8", "192.0.2.7")
    with pytest.raises(ValueError, match="'nonsense' is not an address or a range") as e:
        parse_trusted_proxies("10.0.0.0/8, nonsense")
    assert "PLEXIAC" not in str(e.value)


def set_network(app, **values) -> None:
    """Store the three web address settings the way the Web address page does, and let the rules pick them up."""
    con = app.state.con
    for name, value in values.items():
        settings.set(con, name, value)
    con.commit()
    app.state.network.load(con)


async def request_as(app, peer: str, method: str, path: str, **headers) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, client=(peer, 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.request(method, path, headers=headers)


async def test_forwarded_host_counts_only_from_a_trusted_proxy(cfg):
    app, *_ = await build(cfg)

    @app.get("/_where")
    async def where(request: Request) -> dict:
        return {"host": request.headers["host"], "scheme": request.url.scheme, "root": request.scope["root_path"]}
    app.router.routes.insert(0, app.router.routes.pop())
    async with app.router.lifespan_context(app):
        set_network(app, trusted_proxies=["10.0.0.0/8"], root_path="/plexiac", allowed_hosts=["plex.example"])
        forwarded = {"Origin": "https://plex.example", "X-Forwarded-Host": "plex.example",
                     "X-Forwarded-Proto": "https"}
        ok = await request_as(app, "10.1.1.1", "POST", "/api/crawler/pause", **forwarded)
        assert ok.status_code == 200, ok.text                                  # trusted peer: the forwarded host is real
        refused = await request_as(app, "192.0.2.50", "POST", "/api/crawler/pause", **forwarded)
        assert refused.status_code == 403                                      # anyone else: the Host header is "test"
        loopback = await request_as(app, "127.0.0.1", "POST", "/api/crawler/pause", **forwarded)
        assert loopback.status_code == 403                                     # loopback was not configured here
        trusted = (await request_as(app, "10.1.1.1", "GET", "/_where", **forwarded)).json()
        assert trusted == {"host": "plex.example", "scheme": "https", "root": "/plexiac"}
        untrusted = (await request_as(app, "192.0.2.50", "GET", "/_where", **forwarded)).json()
        assert untrusted == {"host": "test", "scheme": "http", "root": ""}
        junk = await request_as(app, "10.1.1.1", "GET", "/_where", **{"X-Forwarded-Host": "a b<script>"})
        assert junk.json()["host"] == "test"


# ---- search off the event loop -----------------------------------------------------------------------------------

async def test_twenty_concurrent_searches_while_an_indexer_writes(cfg):
    app, *_ = await build(cfg, searcher="real")
    async with app.router.lifespan_context(app):
        con = app.state.con
        settings.set(con, "index_refresh_s", 0)     # every search re-reads the generation: maximum contention
        lib = add_library(con)
        engine = SqliteTextIndex(con)
        for n in range(5):
            item = add_item(con, lib, f"Harbor {n}")
            store.index_item(con, engine, item, say("the harbor is closed", "we sail at dawn"), gap_ms=6000)
        stop, errors = threading.Event(), []

        def writer() -> None:
            wcon = db.connect(cfg.db_path)
            wengine = SqliteTextIndex(wcon)
            try:
                for n in range(60):
                    if stop.is_set():
                        return
                    with transaction(wcon):
                        item = add_item(wcon, lib, f"Other {n}")
                        store.index_item(wcon, wengine, item, say(f"unrelated line number {n}"), gap_ms=6000)
            except Exception as e:
                errors.append(e)
            finally:
                wcon.close()
        thread = threading.Thread(target=writer)
        thread.start()
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
                replies = await asyncio.gather(*[c.get("/api/search", params={"q": "harbor is closed"})
                                                 for _ in range(20)])
        finally:
            stop.set()
            await asyncio.to_thread(thread.join)
        assert not errors
        for r in replies:
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["total_items"] == 5 and body["total_occurrences"] == 5 and len(body["hits"]) == 5


# ---- the crawler waits for the first Start reading or Resume -----------------------------------------------------------

def hold_site(cfg, seed):
    """A server with the real crawler, a fake Plex and the jobs `seed` puts in a database made by the current schema."""
    from test_crawler_support import FakeClient, FakeDeps
    con = db.open_database(cfg.db_path)
    seed(con)
    con.close()
    plex, fake = FakeClient(), FakeDeps()
    crawler = Crawler(cfg, lambda: db.connect(cfg.db_path), lambda: plex, deps=fake.deps(), tick_s=0.01)
    return create_app(cfg, crawler=crawler, searcher_factory=lambda con: FakeSearcher([])), plex


def job_states(cfg) -> list[str]:
    con = db.connect(cfg.db_path)
    try:
        return [r[0] for r in con.execute("SELECT state FROM job ORDER BY item_id")]
    finally:
        con.close()


async def until_true(predicate, timeout=3.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_a_fresh_server_holds_the_crawler_until_started(cfg):
    app, plex = hold_site(cfg, lambda con: add_job_item(con, add_library(con), "A"))
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client):
        await asyncio.sleep(0.3)
        status = (await client.get("/api/status")).json()["crawler"]
        assert status["state"] == "paused" and status["reason"] == "Waiting for you to press Start reading in setup."
        assert job_states(cfg) == ["pending"] and plex.fetched == []
        assert (await client.post("/api/crawler/resume")).status_code == 200
        await until_true(lambda: job_states(cfg) == ["done"])
    con = db.connect(cfg.db_path)
    assert settings.reading_started(con)
    con.close()


async def test_an_install_that_has_already_read_is_not_held(cfg):
    """A database from the current schema with finished jobs and no flag row: upgrading must not stop the reading."""
    def seed(con):
        lib = add_library(con)
        add_job_item(con, lib, "Done", state="indexed")
        con.execute("UPDATE job SET state = 'done'")
        add_job_item(con, lib, "Waiting")
    app, _ = hold_site(cfg, seed)
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client):
        await until_true(lambda: job_states(cfg) == ["done", "done"])
        assert (await client.get("/api/status")).json()["crawler"]["state"] != "paused"
    con = db.connect(cfg.db_path)
    assert con.execute("SELECT 1 FROM meta WHERE key = ?", (settings.READING_STARTED_KEY,)).fetchone()
    con.close()


async def test_shutdown_stops_the_crawler_before_waiting_for_the_word_update(cfg, monkeypatch):
    """The update of stored words can be long; the crawler, syncs and renders must not wait for it to end."""
    from plexiac.index import maintenance
    cancelled = threading.Event()
    seen: list[bool] = []

    def slow_update(con, *, stop):
        while not stop():
            time.sleep(0.01)
        seen.append(cancelled.wait(timeout=3))

    class Reads:
        def pause(self, reason=None):
            pass

        async def run(self):
            try:
                await asyncio.sleep(60)
            finally:
                cancelled.set()

    monkeypatch.setattr(maintenance, "renormalise", slow_update)
    app = create_app(cfg, crawler=Reads())
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.05)
    assert seen == [True]


async def test_a_finished_install_with_no_job_rows_is_not_held(cfg):
    """Titles were synced and read and no job is left: upgrading must not ask for Start reading."""
    def seed(con):
        add_item(con, add_library(con), "Read", sub_state="indexed", indexed_at=1)
    app, _ = hold_site(cfg, seed)
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client):
        assert (await client.get("/api/status")).json()["crawler"]["state"] != "paused"
