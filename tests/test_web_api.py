from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from plexiac import db, version
from plexiac.config import Config
from plexiac.models import Hit, Occurrence, SearchResult
from plexiac.web.app import create_app
from test_crawler_support import FakeClient, add_item, add_library


class FakeSearcher:
    def __init__(self, item_ids: list[int]):
        self.item_ids = item_ids
        self.calls: list[tuple] = []

    def search(self, text, filters, *, prefix=False, page=1, page_size=20, more_per_item=10, exact=False,
               stop=None):
        self.calls.append((text, filters, prefix, page, page_size))
        occ = Occurrence(3, 3, 1000, 2000, "hello there")
        hits = [Hit(i, 2, occ, [occ]) for i in self.item_ids]
        return SearchResult("exact", text, len(hits), 2 * len(hits), hits, {"genre": [("Comedy", 1)]},
                            {"total": 1.0})


class FakeCrawler:
    def __init__(self):
        self.paused = False
        self.stopped = False

    async def run(self):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            self.stopped = True
            raise

    def pause(self, reason=None):
        self.paused = True

    def resume(self):
        self.paused = False

    def status(self):
        return {"state": "paused" if self.paused else "running"}


class Stats:
    def __init__(self, **kw):
        self.__dict__.update(kw)


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(tmp_path, tmp_path, "127.0.0.1", 0)


@pytest.fixture
async def env(cfg):
    """(client, app, searcher, crawler) with the lifespan running."""
    searcher, crawler = FakeSearcher([]), FakeCrawler()
    synced: list[int] = []

    async def sync_library(con, client, library_id):
        synced.append(library_id)
        return {"added": 1, "changed": 0, "gone": 0, "unchanged": 0}

    app = create_app(cfg, crawler=crawler, searcher_factory=lambda con: searcher,
                     client_factory=lambda: FakeClient(), sync_library=sync_library)
    app.state.test_synced = synced
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, app, searcher, crawler


async def test_healthz(env):
    client, *_ = env
    r = await client.get("/healthz")
    assert r.json() == {"status": "ok", "version": version()}


async def test_lifespan_starts_and_stops_the_crawler(cfg):
    crawler = FakeCrawler()
    app = create_app(cfg, crawler=crawler, searcher_factory=lambda con: FakeSearcher([]))
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.01)
        assert not crawler.stopped
    assert crawler.stopped


async def test_search_parses_repeated_filters_and_adds_item_summaries(env):
    client, app, searcher, _ = env
    lib = add_library(app.state.con)
    a = add_item(app.state.con, lib, "A Film", lane=None)
    searcher.item_ids = [a]
    r = await client.get("/api/search", params=[("q", "hello"), ("f.show", "A"), ("f.show", "B"),
                                                ("f.genre", "Comedy"), ("prefix", "true"), ("page", "2")])
    assert r.status_code == 200
    assert searcher.calls == [("hello", {"show": ["A", "B"], "genre": ["Comedy"]}, True, 2, 20)]
    body = r.json()
    assert body["mode"] == "exact" and body["facets"] == {"genre": [["Comedy", 1]]}
    hit = body["hits"][0]
    assert hit["item"]["title"] == "A Film"
    assert hit["best"]["text"] == "hello there" and hit["occurrences"] == 2


@pytest.mark.parametrize(("params", "fragment"), [
    ({"f.colour": "red"}, "'colour'"),
    ({"page": "0"}, "page must be"),
    ({"page_size": "500"}, "page_size"),
    ({"page": "x"}, "'page'"),
])
async def test_search_errors_are_json_with_a_message(env, params, fragment):
    client, *_ = env
    r = await client.get("/api/search", params=params)
    assert r.status_code in (400, 422)
    assert fragment in r.json()["error"]


async def test_unknown_address_is_json(env):
    client, *_ = env
    r = await client.get("/api/nope")
    assert r.status_code == 404 and "error" in r.json()


async def test_item_and_cues(env):
    client, app, *_ = env
    con = app.state.con
    item = add_item(con, add_library(con), "A Film", lane=None, state="indexed", source="plex")
    con.execute("UPDATE item SET sub_offset_ms = 500 WHERE id = ?", (item,))
    for seq in range(10):
        con.execute("INSERT INTO cue VALUES (?, ?, ?, ?, ?)", (item, seq, seq * 1000, seq * 1000 + 900, f"line {seq}"))
    body = (await client.get(f"/api/items/{item}")).json()
    assert body["title"] == "A Film" and body["sub_state"] == "indexed" and "media" not in body
    cues = (await client.get(f"/api/items/{item}/cues", params={"around": 5, "radius": 1})).json()["cues"]
    assert [c["seq"] for c in cues] == [4, 5, 6]
    assert cues[1]["start_ms"] == 5500
    assert (await client.get("/api/items/9999")).status_code == 404
    assert (await client.get(f"/api/items/{item}/cues", params={"radius": 500})).status_code == 400


async def test_offset_is_written_and_checked(env):
    client, app, *_ = env
    con = app.state.con
    item = add_item(con, add_library(con), "A Film", lane=None, state="indexed", source="plex")
    r = await client.put(f"/api/items/{item}/offset", json={"sub_offset_ms": -1200})
    assert r.status_code == 200 and r.json() == {"id": item, "sub_offset_ms": -1200}
    assert (await client.get(f"/api/items/{item}")).json()["sub_offset_ms"] == -1200
    for bad in ({"sub_offset_ms": "5"}, {"sub_offset_ms": 1.5}, {"sub_offset_ms": True}, {"sub_offset_ms": 10**7}, {}):
        r = await client.put(f"/api/items/{item}/offset", json=bad)
        assert r.status_code == 422 and r.json()["field"] == "sub_offset_ms"
    assert (await client.put("/api/items/9999/offset", json={"sub_offset_ms": 1})).status_code == 404


async def test_status_pause_resume(env):
    client, _, _, crawler = env
    assert (await client.get("/api/status")).json()["crawler"] == {"state": "paused"}     # a fresh install waits for the first Resume
    assert (await client.post("/api/crawler/resume")).json() == {"state": "running"}
    assert (await client.post("/api/crawler/pause")).json() == {"state": "paused"}
    assert crawler.paused
    assert (await client.post("/api/crawler/resume")).json() == {"state": "running"}


async def test_coverage_counts_and_bucket(env):
    client, app, *_ = env
    con = app.state.con
    lib = add_library(con)
    add_item(con, lib, "A", lane=None, state="indexed", source="plex")
    add_item(con, lib, "B", lane=None, state="none")
    body = (await client.get("/api/coverage")).json()
    assert body["libraries"][0]["total"] == 2
    items = (await client.get("/api/coverage", params={"library": lib, "state": "none", "source": "none"})).json()
    assert [i["title"] for i in items["items"]] == ["B"]


async def test_settings_get_and_put(env):
    client, *_ = env
    assert (await client.get("/api/settings")).json()["reading_pace"] == "normal"
    r = await client.put("/api/settings", json={"reading_pace": "gentle", "max_cue_span": 4})
    assert r.status_code == 200 and r.json()["reading_pace"] == "gentle"
    assert (await client.get("/api/settings")).json()["max_cue_span"] == 4


@pytest.mark.parametrize(("body", "fragment"), [
    ({"nonsense": 1}, "not a setting"),
    ({"max_cue_span": "many"}, "expects int"),
    ({"reading_pace": "late"}, "Gentle, Normal or Fast"),
    ({"reading_pace": 3}, "expects str"),
    ([1], "JSON object"),
])
async def test_settings_put_rejects_bad_input_and_changes_nothing(env, body, fragment):
    client, *_ = env
    r = await client.put("/api/settings", json=body)
    assert r.status_code in (400, 422) and fragment in r.json()["error"]
    assert (await client.get("/api/settings")).json()["reading_pace"] == "normal"


async def test_settings_put_not_json(env):
    client, *_ = env
    r = await client.put("/api/settings", content=b"{")
    assert r.status_code == 400


async def test_presets_roundtrip(env):
    client, *_ = env
    r = await client.post("/api/presets", json={"name": "Funny", "query": "hello", "filters": {"genre": ["Comedy"]}})
    assert r.status_code == 201
    preset = r.json()
    assert preset["filters"] == {"genre": ["Comedy"]}
    assert (await client.get("/api/presets")).json() == [preset]
    assert (await client.post("/api/presets", json={"name": "Funny"})).status_code == 409
    assert (await client.post("/api/presets", json={"name": " "})).status_code == 400
    assert (await client.delete(f"/api/presets/{preset['id']}")).status_code == 204
    assert (await client.delete(f"/api/presets/{preset['id']}")).status_code == 404
    assert (await client.get("/api/presets")).json() == []


async def test_sync_runs_in_background_and_reports(env):
    client, app, *_ = env
    r = await client.post("/api/sync")
    assert r.status_code == 202
    await app.state.sync_task
    sync = (await client.get("/api/status")).json()["sync"]
    assert sync["running"] is False and sync["error"] is None
    assert sync["stats"] == {"Example Films": {"added": 1, "changed": 0, "gone": 0, "unchanged": 0}}
    assert app.state.test_synced
    libs = json.loads(json.dumps((await client.get("/api/coverage")).json()["libraries"]))
    assert libs[0]["title"] == "Example Films"


async def test_second_sync_while_running_is_refused(env):
    client, app, *_ = env
    app.state.sync = {"running": True, "error": None, "stats": None}
    r = await client.post("/api/sync")
    assert r.status_code == 409 and "already running" in r.json()["error"]


async def test_sync_failure_is_reported(env):
    client, app, *_ = env

    async def boom(con, c, library_id):
        raise RuntimeError("Plex said no")

    app.state.sync_library = boom
    await client.post("/api/sync")
    await app.state.sync_task
    assert "Plex said no" in app.state.sync["error"]


async def test_sync_without_plex_is_a_plain_400(cfg):
    def no_client():
        raise RuntimeError("Plex is not set up yet.")

    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]), client_factory=no_client)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post("/api/sync")
    assert r.status_code == 400 and r.json()["error"] == "Plex is not set up yet."


def test_database_is_created_by_the_lifespan(cfg):
    from fastapi.testclient import TestClient
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    with TestClient(app) as c:
        assert c.get("/healthz").status_code == 200
    con = db.connect(cfg.db_path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    con.close()
