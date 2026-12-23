"""Milestone 1 end to end, with no network: a fake Plex server, the sync, the real crawler and the HTTP API."""
from __future__ import annotations

import asyncio
import contextlib

import httpx
import pytest

from plex_fixtures import container, episode, media, movie, show, sub
from plexiac import db, settings
from plexiac.config import Config
from plexiac.crawler.sync_all import sync_libraries
from plexiac.crawler.worker import Crawler, Deps, open_connection
from plexiac.plex.client import PlexClient
from plexiac.plex.sync import sync_library
from plexiac.web.app import create_app


def srt(*cues: tuple[float, float, str]) -> bytes:
    def stamp(s: float) -> str:
        ms = round(s * 1000)
        return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"
    return "".join(f"{i}\n{stamp(a)} --> {stamp(b)}\n{text}\n\n" for i, (a, b, text) in enumerate(cues, 1)).encode()


SUBTITLES = {
    # a phrase across two cues, then a long silence, then the scene continues
    "1": srt((1, 3, "We should go to the harbor"), (3.2, 5, "and look at the ships."),
             (40, 42, "Ships are boring."), (50, 52, "Never trust a robot.")),
    # the same line in three scenes
    "2": srt((5, 7, "Never trust a robot."), (70, 72, "Never trust a robot, I said."),
             (140, 142, "Honestly, never trust a robot."), (150, 152, "The harbor is closed.")),
    # a rare word that only this episode uses
    "3": srt((2, 4, "The zeppelin is late."), (4.5, 6, "Count the ships anyway.")),
    # a film
    "6": srt((10, 12, "Where did the ships go?"), (12.5, 14, "Nobody knows.")),
}


class FakeServer:
    """Libraries, one show with episodes, and films. `remove` takes an item off the server."""

    def __init__(self) -> None:
        self.episodes = {
            101: episode(101, 10, title="Pilot Voyage", parentIndex=1, index=1,
                         Media=[media(file="/lib/shows/one.mkv", subs=(sub(1, key="/library/streams/1"),))]),
            102: episode(102, 10, title="Rust Never Sleeps", parentIndex=1, index=2,
                         Media=[media(file="/lib/shows/two.mkv", subs=(sub(2, key="/library/streams/2"),))]),
            103: episode(103, 10, title="Slow Airship", parentIndex=1, index=3,
                         Media=[media(file="/lib/shows/three.mkv", subs=(sub(3, key="/library/streams/3"),))]),
        }
        self.films = {
            201: movie(201, "Lost Ships", [media(file="/lib/films/lost.mkv", subs=(sub(6, key="/library/streams/6"),))]),
            202: movie(202, "Image Only", [media(file="/lib/films/image.mkv",
                                                  subs=(sub(7, key="/library/streams/7", codec="pgs"),))]),
            203: movie(203, "Silent Reel", [media(file="/lib/films/silent.mkv")]),
        }
        self.requests = 0

    def remove(self, key: int) -> None:
        self.episodes.pop(key, None)
        self.films.pop(key, None)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        path, params = request.url.path, request.url.params
        if path == "/library/sections":
            return httpx.Response(200, json={"MediaContainer": {"Directory": [
                {"key": "1", "type": "show", "title": "Example Shows", "Location": [{"path": "/lib/shows"}]},
                {"key": "2", "type": "movie", "title": "Example Films", "Location": [{"path": "/lib/films"}]}]}})
        if path in ("/library/sections/1/all", "/library/sections/2/all"):
            plex_type = int(params["type"])
            rows = ([show(10, "Example Show")] if plex_type == 2 else
                    list(self.episodes.values()) if path.endswith("1/all") else list(self.films.values()))
            start, size = int(params["X-Plex-Container-Start"]), int(params["X-Plex-Container-Size"])
            return httpx.Response(200, json=container(rows[start:start + size], total=len(rows)))
        if path == "/status/sessions":
            return httpx.Response(200, json={"MediaContainer": {"size": 0}})
        if path.startswith("/library/streams/"):
            return httpx.Response(200, content=SUBTITLES[path.rsplit("/", 1)[1]])
        return httpx.Response(404)


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(tmp_path, tmp_path, "127.0.0.1", 0)


async def until_idle(crawler: Crawler) -> None:
    crawler.resume()                  # a fresh server waits for Start reading; the person has pressed it
    async with asyncio.timeout(20):
        while crawler.status()["state"] != "idle":
            await asyncio.sleep(0.02)


async def settle_search(app) -> None:
    """Make the searcher current with what the crawl indexed. The warm-up runs beside the crawl and may have loaded part
    of it, and a search after a change answers from the loaded table while the new one is built in the background."""
    assert await asyncio.to_thread(app.state.search_ready.wait, 10)
    searcher = app.state.searcher
    await asyncio.to_thread(searcher.warm)          # sees the finished index and starts whatever reload it needs
    assert await asyncio.to_thread(searcher.wait_reload, 10)
    assert await asyncio.to_thread(searcher.wait_speller, 10)


async def test_sync_crawl_search(cfg):
    server = FakeServer()
    make_client = lambda: PlexClient("http://plex.test", "token", "client", transport=httpx.MockTransport(server))  # noqa: E731
    con = db.open_database(cfg.db_path)
    settings.set(con, "index_refresh_s", 0)          # every search sees the newest index

    client = make_client()
    stats = await sync_libraries(con, client, sync_library)
    assert stats["Example Shows"]["added"] == 3 and stats["Example Films"]["added"] == 3
    assert {r["kind"] for r in con.execute("SELECT kind FROM library")} == {"movie", "show"}
    # no track to read: decided by the sync alone, no job
    states = {r["title"]: r["sub_state"] for r in con.execute("SELECT title, sub_state FROM item")}
    assert states["Image Only"] == "bitmap" and states["Silent Reel"] == "none"
    # the title with no subtitle track at all waits for the speech reader, which is off: one more job, never claimed
    assert con.execute("SELECT COUNT(*) FROM job WHERE lane IN ('api', 'embedded')").fetchone()[0] == 4
    assert [r[0] for r in con.execute("SELECT lane FROM job WHERE lane NOT IN ('api', 'embedded')")] == ["speech"]

    crawler = Crawler(cfg, lambda: open_connection(cfg), make_client, deps=Deps.default(), tick_s=0.02)
    app = create_app(cfg, crawler=crawler, client_factory=make_client)
    async with app.router.lifespan_context(app):
        await until_idle(crawler)
        await settle_search(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            async def search(q: str, *filters: tuple[str, str], **params) -> dict:
                r = await api.get("/api/search", params=[("q", q), *[(f"f.{k}", v) for k, v in filters],
                                                         *params.items()])
                assert r.status_code == 200, r.text
                return r.json()

            # a phrase across two cues, found at the first cue's start
            r = await search("harbor and look at")
            assert r["mode"] == "exact" and r["total_items"] == 1
            hit = r["hits"][0]
            assert hit["item"]["title"] == "Pilot Voyage"
            assert (hit["best"]["seq"], hit["best"]["seq_end"], hit["best"]["start_ms"]) == (0, 1, 1000)

            # neither a phrase nor the near fallback matches across a scene gap
            r = await search("look at the ships are boring")
            assert r["mode"] == "none"
            assert (await search("ships are boring"))["mode"] == "exact"

            # several occurrences: the best one and the others
            r = await search("never trust a robot")
            assert r["total_items"] == 2 and r["total_occurrences"] == 4
            top = r["hits"][0]
            assert top["item"]["title"] == "Rust Never Sleeps"
            assert top["occurrences"] == 3 and len(top["more"]) == 2
            assert top["best"]["start_ms"] == 5000 and [m["start_ms"] for m in top["more"]] == [70000, 140000]

            # a typo is corrected; a rare real word is left alone
            r = await search("harbr")
            assert r["mode"] == "corrected" and r["used_text"] == "harbor" and r["total_items"] == 2
            r = await search("zeppelin ships")
            assert r["used_text"] == "zeppelin ships" and r["mode"] != "corrected"
            assert [h["item"]["title"] for h in r["hits"]] == ["Slow Airship"]

            # facet counts, with a filter applied
            r = await search("ships")
            assert r["total_items"] == 3
            r = await search("ships", ("library", "Example Films"))
            assert [h["item"]["title"] for h in r["hits"]] == ["Lost Ships"]
            libs = dict(map(tuple, r["facets"]["library"]))
            assert libs == {"Example Films": 1, "Example Shows": 2}      # a facet ignores its own filter
            assert dict(map(tuple, r["facets"]["kind"])) == {"movie": 1}  # the others obey it

            # the coverage report
            libs = {c["title"]: c for c in (await api.get("/api/coverage")).json()["libraries"]}
            films = libs["Example Films"]["states"]
            assert films["bitmap"]["total"] == 1 and films["none"]["total"] == 1 and films["indexed"]["total"] == 1
            assert libs["Example Shows"]["states"]["indexed"]["total"] == 3
            lib_id = libs["Example Films"]["library_id"]
            listed = (await api.get("/api/coverage", params={"library": lib_id, "state": "bitmap"})).json()["items"]
            assert [i["title"] for i in listed] == ["Image Only"] and "images" in listed[0]["reason"]

            # a second sync writes nothing
            generation = settings.generation(con)
            again = await sync_libraries(con, make_client(), sync_library)
            assert all(s == {"added": 0, "changed": 0, "gone": 0, "unchanged": s["unchanged"]} for s in again.values())
            assert settings.generation(con) == generation

            # an item removed from Plex leaves the search, and its jobs and index with it
            server.remove(103)
            gone = await sync_libraries(con, make_client(), sync_library)
            assert gone["Example Shows"]["gone"] == 1
            assert (await search("zeppelin"))["total_items"] == 0
            assert (await search("ships"))["total_items"] == 2
            await until_idle(crawler)
    con.close()
    assert crawler.status()["state"] == "stopped"


async def test_status_goes_idle_when_a_gone_item_still_had_a_job(cfg):
    server = FakeServer()
    make_client = lambda: PlexClient("http://plex.test", "token", "client", transport=httpx.MockTransport(server))  # noqa: E731
    con = db.open_database(cfg.db_path)
    await sync_libraries(con, make_client(), sync_library)
    server.remove(101)
    server.remove(102)
    await sync_libraries(con, make_client(), sync_library)
    assert con.execute("SELECT COUNT(*) FROM job WHERE lane IN ('api', 'embedded')").fetchone()[0] == 2   # one episode and one film remain
    crawler = Crawler(cfg, lambda: open_connection(cfg), make_client, deps=Deps.default(), tick_s=0.02)
    task = asyncio.create_task(crawler.run())
    try:
        await until_idle(crawler)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    con.close()
