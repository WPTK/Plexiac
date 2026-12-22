"""A full data folder: the error stays the real one, nothing half-written is kept, and the server answers 507 plainly.
`PRAGMA max_page_count` stands in for the full volume: SQLite raises the same SQLITE_FULL."""
from __future__ import annotations

import sqlite3

import httpx
import pytest

from plexiac import db
from plexiac.config import Config
from plexiac.web.app import create_app
from test_web_api import FakeCrawler, FakeSearcher

SENTENCE = "The data folder is full. Free some space and try again; Plexiac keeps running."


def _fill_to_the_limit(con: sqlite3.Connection) -> None:
    """Allow no more pages than the file has now, then use up what is free."""
    con.execute("CREATE TABLE IF NOT EXISTS filler(id INTEGER PRIMARY KEY, x BLOB)")
    limit = con.execute("PRAGMA page_count").fetchone()[0] + 4
    con.execute(f"PRAGMA max_page_count={limit}")
    with pytest.raises(sqlite3.OperationalError):
        while True:
            con.execute("INSERT INTO filler(x) VALUES (zeroblob(3000))")


def test_a_full_database_reports_full_and_rolls_back(con):
    con.execute("CREATE TABLE filler(id INTEGER PRIMARY KEY, x BLOB)")
    limit = con.execute("PRAGMA page_count").fetchone()[0] + 4
    con.execute(f"PRAGMA max_page_count={limit}")
    with pytest.raises(sqlite3.OperationalError) as caught, db.transaction(con):
        con.execute("INSERT INTO meta VALUES ('kept', '1')")
        while True:
            con.execute("INSERT INTO filler(x) VALUES (zeroblob(3000))")
    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert not con.in_transaction
    assert con.execute("SELECT count(*) FROM meta WHERE key = 'kept'").fetchone()[0] == 0
    con.execute("PRAGMA max_page_count=1000000")
    with db.transaction(con):
        con.execute("INSERT INTO meta VALUES ('kept', '1')")
    assert con.execute("SELECT count(*) FROM meta WHERE key = 'kept'").fetchone()[0] == 1


@pytest.fixture
async def env(tmp_path):
    cfg = Config(tmp_path / "data", tmp_path, "127.0.0.1", 0)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, app


async def test_the_server_answers_507_plainly_when_the_database_is_full(env):
    client, app = env
    _fill_to_the_limit(app.state.con)
    big = {"path_mappings": [[f"/plex/{i:04d}/" + "p" * 20, f"/here/{i:04d}/" + "q" * 20] for i in range(400)]}   # needs new pages
    r = await client.put("/api/settings", json=big)
    assert r.status_code == 507, r.text
    assert r.json() == {"error": SENTENCE, "code": "disk_full"}
    assert "Traceback" not in r.text and r.headers["x-content-type-options"] == "nosniff"
    app.state.con.execute("PRAGMA max_page_count=1000000")
    again = await client.put("/api/settings", json=big)
    assert again.status_code == 200
