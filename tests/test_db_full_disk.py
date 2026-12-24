"""A full data folder: the error stays the real one, nothing half-written is kept, and the server answers 507 plainly.
`PRAGMA max_page_count` stands in for the full volume: SQLite raises the same SQLITE_FULL."""
from __future__ import annotations

import errno
import shutil
import sqlite3
from pathlib import Path

import httpx
import pytest

from plexiac import cli, db, startup
from plexiac.config import Config
from plexiac.crawler.worker import Crawler, Deps
from plexiac.index import store
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.media import history
from plexiac.models import Cue
from plexiac.web.app import create_app
from test_crawler_support import FakeClient, FakeDeps, add_item, add_library
from test_crawler_worker import running, states, until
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


def _limit_in_pages(path, extra: int = 3) -> int:
    c = db.connect(path)
    try:
        return c.execute("PRAGMA page_count").fetchone()[0] + extra
    finally:
        c.close()


async def test_the_crawler_survives_a_full_database_and_finishes_after_space_returns(tmp_path, con):
    """The first write of an item finds no room; the job goes back to pending with the real reason, the loop stays
    up, and the retry after space returns indexes the item."""
    path = tmp_path / "plexiac.db"
    item = add_item(con, add_library(con), "A")
    limit = _limit_in_pages(path)
    room = {"left": False}

    def factory() -> sqlite3.Connection:
        c = db.connect(path)
        if not room["left"]:
            c.execute(f"PRAGMA max_page_count={limit}")
        return c

    big = [Cue(seq=i, start_ms=i * 2000, end_ms=i * 2000 + 1500, text="a long line of dialogue " * 6) for i in range(300)]
    seen: dict = {}

    def index_item(c, engine, item_id, cues, *, gap_ms):
        if "first" not in seen:
            seen["first"] = True
            room["left"] = True            # the next connection has room again
            try:
                store.index_item(c, engine, item_id, cues, gap_ms=gap_ms)
            except sqlite3.OperationalError as e:
                seen["error"] = e
                raise
            raise AssertionError("the first write was expected to run out of room")
        seen["reason"] = c.execute("SELECT last_error FROM job WHERE item_id = ?", (item_id,)).fetchone()[0]
        store.index_item(c, engine, item_id, cues, gap_ms=gap_ms)

    fake = FakeDeps(cues=big)
    deps = Deps(fake.parse, fake.extract_embedded, index_item, fake.refresh_vocab, SqliteTextIndex, fake.local_path, fake.file_streams)
    crawler = Crawler(None, factory, lambda: FakeClient(), deps=deps, tick_s=0.01, backoff=(0.0, 0.0))
    async with running(crawler):
        await until(lambda: states(path)[item] == "done", timeout=10)
        assert seen["error"].sqlite_errorcode == sqlite3.SQLITE_FULL
        assert "full" in seen["reason"]        # what the job recorded is the real reason, not a rollback error
    c = db.connect(path)
    try:
        row = c.execute("SELECT sub_state, n_cues FROM item WHERE id = ?", (item,)).fetchone()
        assert (row[0], row[1]) == ("indexed", 300)
        assert c.execute("SELECT attempts FROM job WHERE item_id = ?", (item,)).fetchone()[0] == 1
    finally:
        c.close()


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(data_dir=tmp_path / "data", media_root=tmp_path / "media", host="127.0.0.1", port=1)


def _no_pending_files(cfg: Config) -> list[str]:
    return sorted(p.name for p in cfg.saved_dir.glob(".pending-*")) if cfg.saved_dir.exists() else []


def _save(con, cfg, **params):
    return history.save(con, cfg, kind="meme", title="t", item_id=None, params=params, data=b"x" * 40, mime="image/png")


def test_a_save_with_no_room_for_the_file_leaves_no_pending_file_and_no_row(con, cfg, monkeypatch, tmp_path):
    source = tmp_path / "result.png"
    source.write_bytes(b"x" * 40)

    def no_room(src, dst, *a, **kw):
        Path(dst).write_bytes(b"half")      # the partial copy a full disk leaves
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copyfile", no_room)
    with pytest.raises(OSError):
        history.save(con, cfg, kind="meme", title="t", item_id=None, params={}, data=source, mime="image/png")
    assert _no_pending_files(cfg) == [] and history.listing(con) == []
    monkeypatch.undo()
    assert history.listing(con) == [] and isinstance(_save(con, cfg), int)


def test_a_save_with_no_room_in_the_database_leaves_no_file_and_no_row(con, cfg, tmp_path):
    _fill_to_the_limit(con)
    with pytest.raises(sqlite3.OperationalError) as caught:
        _save(con, cfg, big="p" * 200_000)       # the row needs pages the database may not have
    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert _no_pending_files(cfg) == [] and not [p for p in cfg.saved_dir.iterdir() if p.is_file()]
    assert history.listing(con) == []
    con.execute("PRAGMA max_page_count=1000000")
    saved_id = _save(con, cfg)
    assert [e["id"] for e in history.listing(con)] == [saved_id]


def test_start_up_refuses_a_nearly_full_folder(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "data"
    monkeypatch.setenv("PLEXIAC_DATA_DIR", str(folder))
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(100 << 20, 90 << 20, 10 << 20))
    assert startup.check_folder(tmp_path, "data folder") is not None
    assert cli.main(["serve"]) == startup.EX_CONFIG
    err = capsys.readouterr().err
    assert "only 10 MB is free" in err and "Free some space" in err and "Traceback" not in err
