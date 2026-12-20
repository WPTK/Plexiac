"""A track that changes to something unreadable must take the old text out of search in the same transaction."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from plex_fixtures import media, sub
from plexiac import db, settings
from plexiac.config import Config
from plexiac.crawler.sync_all import sync_libraries
from plexiac.crawler.worker import Crawler, Deps, open_connection
from plexiac.index.search import Searcher
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.plex.client import PlexClient
from plexiac.plex.sync import sync_library
from test_integration_m1 import FakeServer, until_idle


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(tmp_path, tmp_path, "127.0.0.1", 0, None, None)


def count(con, table: str, item_id: int) -> int:
    return con.execute(f"SELECT COUNT(*) FROM {table} WHERE item_id = ?", (item_id,)).fetchone()[0]


@pytest.mark.parametrize("change", ["bitmap", "none", "other-track"])
async def test_changed_track_removes_the_old_text(cfg, change):
    server = FakeServer()
    make_client = lambda: PlexClient("http://plex.test", "t", "c", transport=httpx.MockTransport(server))  # noqa: E731
    con = db.open_database(cfg.db_path)
    settings.set(con, "index_refresh_s", 0)
    await sync_libraries(con, make_client(), sync_library)
    crawler = Crawler(cfg, lambda: open_connection(cfg), make_client, deps=Deps.default(), tick_s=0.02)
    task = asyncio.create_task(crawler.run())
    try:
        await until_idle(crawler)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    searcher = Searcher(con, SqliteTextIndex(con))
    assert searcher.search("zeppelin", {}).total_items == 1
    item = con.execute("SELECT id FROM item WHERE title = 'Slow Airship'").fetchone()[0]
    assert count(con, "cue", item) > 0

    subs = {"bitmap": (sub(3, key="/library/streams/3", codec="pgs"),), "none": (),
            "other-track": (sub(33, key="/library/streams/3"),)}[change]
    server.episodes[103]["Media"] = [media(file="/lib/shows/three.mkv", subs=subs)]
    await sync_libraries(con, make_client(), sync_library)

    assert searcher.search("zeppelin", {}).total_items == 0
    assert count(con, "cue", item) == 0 and count(con, "transcript", item) == 0
    row = con.execute("SELECT n_cues, indexed_at, gone FROM item WHERE id = ?", (item,)).fetchone()
    assert (row["n_cues"], row["indexed_at"], row["gone"]) == (0, None, 0)    # the item itself stays
    con.close()


class IndexesMidSync:
    """A client whose item stream first lets the crawler index the item, as happens during a long sync."""

    def __init__(self, inner, con, engine, item_id):
        self.inner, self.con, self.engine, self.item_id = inner, con, engine, item_id
        self.done = False

    async def items(self, *args, **kwargs):
        from plexiac.index import store
        from plexiac.models import Cue
        library = self.con.execute("SELECT library_id FROM item WHERE id = ?", (self.item_id,)).fetchone()[0]
        key = self.con.execute("SELECT plex_key FROM library WHERE id = ?", (library,)).fetchone()[0]
        if args[0] != key:
            async for item in self.inner.items(*args, **kwargs):
                yield item
            return
        with db.transaction(self.con):
            store.index_item(self.con, self.engine, self.item_id,
                             [Cue(seq=0, start_ms=0, end_ms=1000, text="a zeppelin appears")], gap_ms=6000)
        async for item in self.inner.items(*args, **kwargs):
            yield item


async def test_text_the_crawler_indexed_during_the_sync_is_removed_when_the_track_goes(cfg):
    server = FakeServer()
    make_client = lambda: PlexClient("http://plex.test", "t", "c", transport=httpx.MockTransport(server))  # noqa: E731
    con = db.open_database(cfg.db_path)
    settings.set(con, "index_refresh_s", 0)
    await sync_libraries(con, make_client(), sync_library)       # items known, nothing indexed yet
    item = con.execute("SELECT id FROM item WHERE title = 'Slow Airship'").fetchone()[0]
    assert con.execute("SELECT indexed_at FROM item WHERE id = ?", (item,)).fetchone()[0] is None
    engine = SqliteTextIndex(con)
    server.episodes[103]["Media"] = [media(file="/lib/shows/three.mkv", subs=())]
    for lib in con.execute("SELECT id FROM library WHERE enabled = 1").fetchall():
        await sync_library(con, IndexesMidSync(make_client(), con, engine, item), lib["id"])
    assert count(con, "cue", item) == 0 and count(con, "transcript", item) == 0
    assert Searcher(con, engine).search("zeppelin", {}).total_items == 0
    con.close()
