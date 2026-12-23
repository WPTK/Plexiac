"""The app keeps no read connection for a thread that has ended.

The server retires a pool thread after it has been idle for a while and starts another when it needs one. With the
idle time at 0 every round of requests below runs on new threads, so a connection kept for each thread that ever
existed shows up as a count that grows with the rounds."""
from __future__ import annotations

import asyncio
import gc
import sqlite3

import httpx
import pytest
from anyio._backends import _asyncio

from plexiac import demo
from plexiac.index.engine import Stop
from plexiac.web.threads import ThreadConnections

ROUNDS = 25
WIDTH = 3
ROUTES = ["/api/search?q=ships", "/status/title?q=a", "/search?q=a"]    # JSON route, admin page, search page


def live_connections() -> int:
    gc.collect()
    return sum(1 for o in gc.get_objects() if isinstance(o, sqlite3.Connection))


@pytest.fixture
async def demo_site(tmp_path, monkeypatch):
    demo.build(tmp_path / "demo", episodes=2)
    app = demo.demo_app(tmp_path / "demo")
    async with app.router.lifespan_context(app):
        app.state.search_ready.wait(30)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            monkeypatch.setattr(_asyncio.WorkerThread, "MAX_IDLE_TIME", 0)    # this test only: retire threads at once
            yield client


@pytest.mark.parametrize("route", ROUTES)
async def test_retired_threads_leave_no_read_connection_behind(demo_site, route):
    for _ in range(3):                                          # warm-up: first connections, caches, background threads
        assert (await demo_site.get(route)).status_code == 200
    await asyncio.sleep(0.3)
    before = live_connections()
    for _ in range(ROUNDS):
        replies = await asyncio.gather(*(demo_site.get(route) for _ in range(WIDTH)))
        assert all(r.status_code == 200 for r in replies)
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.3)
    after = live_connections()
    # A leak adds one or more per round (about ROUNDS * WIDTH); a bounded set stays within the threads alive right now.
    assert after <= before + WIDTH + 1, (before, after)


def test_a_connection_is_closed_when_its_thread_ends(tmp_path):
    import threading
    path = tmp_path / "x.db"
    sqlite3.connect(path).close()
    readers = ThreadConnections(lambda: sqlite3.connect(path, check_same_thread=False))
    seen: list[sqlite3.Connection] = []
    t = threading.Thread(target=lambda: seen.append(readers.get()))
    t.start()
    t.join()
    gc.collect()
    with pytest.raises(sqlite3.ProgrammingError):
        seen[0].execute("SELECT 1")                             # closed, not merely unreferenced
    readers.close_all()


def test_the_next_request_on_a_thread_gets_a_clean_connection_after_a_cancelled_one(con, tmp_path):
    from plexiac import db
    from plexiac.index.search import Searcher
    from plexiac.index.sqlite_engine import SqliteTextIndex
    from test_index_near_budget import add_item, add_library, index, say
    engine = SqliteTextIndex(con)
    lib = add_library(con)
    for i in range(30):
        index(con, engine, add_item(con, lib, f"Item {i}"), say("the dog sat", "and you went home"))
    con.commit()
    readers = ThreadConnections(lambda: db.connect(tmp_path / "plexiac.db", readonly=True))
    searcher = Searcher(con, engine, connections=readers.get, engine_factory=SqliteTextIndex)
    cut = searcher.search("the you", {}, stop=Stop(deadline_s=0))            # abandoned by its progress handler
    assert cut.incomplete is True
    mine = readers.get()
    assert mine is readers.get()                                # the thread keeps its one connection
    assert not mine.in_transaction
    full = searcher.search("the you", {})                       # the next request: nothing of the last one is left
    assert full.incomplete is False and full.total_items == 30
    readers.close_all()
