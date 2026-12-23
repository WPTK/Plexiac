"""The rebuild: the index is thrown away and read again, and nothing the person owns is written."""
from __future__ import annotations

import io
import json
import sqlite3

import httpx
import pytest
from PIL import Image

from plexiac import cli, config, db, settings
from plexiac.config import Config
from plexiac.crawler.sync_all import sync_libraries
from plexiac.crawler.worker import Crawler, Deps, open_connection
from plexiac.index import maintenance, store
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.media import history
from plexiac.models import READER_STATE
from plexiac.plex.client import PlexClient
from plexiac.plex.sync import sync_library
from plexiac.web.app import create_app
from test_index_support import add_item, add_library, index, say
from test_integration_m1 import FakeServer, settle_search, until_idle

# The states an item can be in (the schema's own list is checked below, so a new one fails this file).
SUB_STATES = ("pending", "indexed", "none", "bitmap", "captions", "foreign", "failed")
SOURCES = ("sidecar", "plex", "embedded", "ocr", "captions", "speech")
LANES = ("api", "embedded", "ocr", "captions", "speech")
JOB_STATES = ("pending", "running", "done", "failed")


def _png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(out, "PNG")
    return out.getvalue()


def _queries() -> dict:
    return {"harbor and look at": 1, "never trust a robot": 2, "ships": 3}


async def _search_all(app) -> dict:
    out = {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        for q in _queries():
            r = (await api.get("/api/search", params={"q": q})).json()
            out[q] = [(h["item"]["title"], h["occurrences"], h["best"]["start_ms"]) for h in r["hits"]]
    return out


def _owner_dump(con: sqlite3.Connection) -> dict:
    """Every owner table, and the owner columns of item, as plain data."""
    dump = {}
    for table in ("library", "preset", "probe", "cache_entry", "saved", "link_deletes"):
        dump[table] = [tuple(r) for r in con.execute(f"SELECT * FROM {table} ORDER BY 1")]
    dump["meta"] = [tuple(r) for r in con.execute(
        "SELECT * FROM meta WHERE key NOT IN (?, ?, ?, ?) ORDER BY key",
        # the two counters change by design; the started flag is only written down when it was already true
        (settings.GENERATION_KEY, settings.INDEX_GENERATION_KEY, store.VOCAB_GENERATION_KEY, settings.READING_STARTED_KEY))]
    owner = ("id", "rating_key", "library_id", "kind", "title", "show_title", "season", "episode", "year", "air_date",
             "duration_ms", "added_at", "plex_updated_at", "last_viewed_at", "watched", "facets", "resolution", "hdr",
             "media", "sub_source", "sub_offset_ms", "gone")
    dump["item"] = [tuple(r) for r in con.execute(f"SELECT {', '.join(owner)} FROM item ORDER BY id")]
    return dump


def test_every_table_is_in_exactly_one_class(con):
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    names = {n for n in names if not n.startswith("sqlite_") and not n.startswith("doc_")}
    assert len(db.OWNER_TABLES + db.INDEX_TABLES) == len(set(db.OWNER_TABLES + db.INDEX_TABLES))
    assert names == set(db.OWNER_TABLES) | set(db.INDEX_TABLES)


def test_the_states_this_file_covers_are_every_state_the_schema_allows(con):
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name = 'item'").fetchone()[0]
    allowed = set(sql.split("sub_state TEXT NOT NULL DEFAULT 'pending'")[1].split("CHECK (sub_state IN (")[1].split(")")[0]
                  .replace("'", "").replace(" ", "").split(","))
    assert allowed == set(SUB_STATES)


def _allowed(con, table: str, column: str) -> set[str]:
    sql = con.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
    return set(sql.split(f"{column} IN (")[1].split(")")[0].replace("'", "").replace(" ", "").split(","))


def test_the_sources_and_lanes_this_file_covers_are_every_one_the_schema_allows(con):
    """A fifth source or a sixth lane makes this fail, so the invariant tests below cannot silently miss one."""
    assert _allowed(con, "item", "sub_source") == set(SOURCES)
    assert _allowed(con, "job", "lane") == set(LANES)


async def test_rebuild_keeps_search_results_and_saved_pictures(tmp_path, monkeypatch):
    cfg = Config(tmp_path, tmp_path, "127.0.0.1", 0)
    server = FakeServer()
    make_client = lambda: PlexClient("http://plex.test", "token", "client", transport=httpx.MockTransport(server))  # noqa: E731
    con = db.open_database(cfg.db_path)
    settings.set(con, "index_refresh_s", 0)
    await sync_libraries(con, make_client(), sync_library)
    item_id = con.execute("SELECT id FROM item WHERE title = 'Lost Ships'").fetchone()[0]
    con.execute("UPDATE item SET sub_offset_ms = 250 WHERE id = ?", (item_id,))       # the person's timing nudge
    crawler = Crawler(cfg, lambda: open_connection(cfg), make_client, deps=Deps.default(), tick_s=0.02)
    app = create_app(cfg, crawler=crawler, client_factory=make_client)
    async with app.router.lifespan_context(app):
        await until_idle(crawler)
        await settle_search(app)          # the order of hits follows the loaded table's lengths
        before = await _search_all(app)
    assert all(before[q] for q in _queries()) and len(before["ships"]) == 3

    saved_id = history.save(con, cfg, kind="meme", title="Kept", item_id=item_id, params={"a": 1}, data=_png(), mime="image/png")
    row = con.execute("SELECT path FROM saved WHERE id = ?", (saved_id,)).fetchone()
    file_bytes = (cfg.saved_dir / row["path"]).read_bytes()
    con.execute("INSERT INTO preset(name, query, created_at) VALUES ('mine', 'robot', 1)")
    settings.set(con, "prefer_sdh", True)
    owner = _owner_dump(con)
    saved_row = tuple(con.execute("SELECT * FROM saved").fetchone())

    monkeypatch.setattr(config, "load", lambda: cfg)
    assert cli.main(["rebuild-index"]) == 2            # asks first
    assert con.execute("SELECT count(*) FROM cue").fetchone()[0] > 0
    assert cli.main(["rebuild-index", "--yes"]) == 0

    assert con.execute("SELECT count(*) FROM cue").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM doc_docsize").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM item WHERE sub_state = 'indexed'").fetchone()[0] == 0
    # four titles are read again; the one with no subtitle track waits for the speech reader, which is switched off
    assert con.execute("SELECT count(*) FROM job WHERE state = 'pending' AND lane IN ('api', 'embedded')").fetchone()[0] == 4
    assert con.execute("SELECT lane FROM job WHERE state = 'pending' AND lane NOT IN ('api', 'embedded')").fetchall()[0][0] == "speech"
    assert _owner_dump(con) == owner
    assert settings.get(con, "prefer_sdh") is True

    crawler2 = Crawler(cfg, lambda: open_connection(cfg), make_client, deps=Deps.default(), tick_s=0.02)
    app2 = create_app(cfg, crawler=crawler2, client_factory=make_client)
    async with app2.router.lifespan_context(app2):
        await until_idle(crawler2)
        await settle_search(app2)
        assert await _search_all(app2) == before
    assert tuple(con.execute("SELECT * FROM saved").fetchone()) == saved_row
    assert (cfg.saved_dir / row["path"]).read_bytes() == file_bytes
    assert con.execute("SELECT id FROM item WHERE id = ?", (item_id,)).fetchone() is not None
    assert con.execute("SELECT sub_offset_ms FROM item WHERE id = ?", (item_id,)).fetchone()[0] == 250
    con.close()


def _library_of_three(con, n=5):
    lib = add_library(con)
    engine = SqliteTextIndex(con)
    ids = []
    for i in range(n):
        item = add_item(con, lib, f"Film {i}", sub_state="indexed", sub_source="plex",
                        sub_detail=json.dumps({"state": "api", "track": {"key": f"/k/{i}"}}))
        con.execute("INSERT INTO job(item_id, lane, state, updated_at) VALUES (?, 'api', 'done', 1)", (item,))
        with db.transaction(con):
            index(con, engine, item, say("never trust a robot", "the harbor is closed"))
        ids.append(item)
    return engine, ids


def test_rebuild_is_resumable(con):
    _, ids = _library_of_three(con)

    class Stop(Exception):
        pass

    def stop_after_two(done, total):
        if done >= 2:
            raise Stop

    with pytest.raises(Stop):
        maintenance.rebuild_index(con, chunk=1, progress=stop_after_two)
    for i in ids:
        cues = con.execute("SELECT count(*) FROM cue WHERE item_id = ?", (i,)).fetchone()[0]
        n = con.execute("SELECT n_cues FROM item WHERE id = ?", (i,)).fetchone()[0]
        has_doc = con.execute("SELECT count(*) FROM doc_docsize WHERE id = ?", (i,)).fetchone()[0]
        assert n == cues and has_doc == (1 if cues else 0)        # fully reset or fully intact
    assert con.execute("SELECT count(*) FROM cue").fetchone()[0] == 6
    done = maintenance.rebuild_index(con, chunk=1)
    assert done == {"items": 5, "queued": 5}
    assert con.execute("SELECT count(*) FROM cue").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM job WHERE state = 'pending'").fetchone()[0] == 5


def test_rebuild_writes_no_owner_table(con):
    _library_of_three(con)
    con.execute("INSERT INTO preset(name, query, created_at) VALUES ('p', 'q', 1)")
    con.execute("UPDATE item SET sub_offset_ms = 120")
    con.execute("UPDATE library SET enabled = 0")
    before = _owner_dump(con)
    maintenance.rebuild_index(con)
    assert _owner_dump(con) == before


def test_orphan_index_rows_are_removed(con):
    engine, ids = _library_of_three(con, 2)
    with db.transaction(con):
        index(con, engine, ids[0], say("orphan words here"))
        con.execute("PRAGMA foreign_keys = OFF")
        con.execute("DELETE FROM item WHERE id = ?", (ids[0],))
    maintenance.rebuild_index(con)
    for table in ("cue", "transcript", "doc_docsize"):
        assert con.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize("state", SUB_STATES)
@pytest.mark.parametrize("track", [True, False])
@pytest.mark.parametrize("source", [None, *SOURCES])
@pytest.mark.parametrize("job", [None, *JOB_STATES])
@pytest.mark.parametrize("gone", [0, 1])
def test_no_item_is_left_read_with_no_text_and_no_job(con, state, track, source, job, gone):
    """After a rebuild an item is never 'indexed' without cues, and never pending with neither a job nor a fresh
    decision coming from the next sync. Covers every state the schema allows, with and without a recorded track."""
    lib = add_library(con)
    detail = json.dumps({"state": "api", "track": {"key": "/k"} if track else None})
    item = add_item(con, lib, "T", sub_state=state, sub_source=source, sub_detail=detail,
                    sub_fingerprint="fp", gone=gone)
    engine = SqliteTextIndex(con)
    if state == "indexed":
        with db.transaction(con):
            index(con, engine, item, say("some words"))
    if job:
        con.execute("INSERT INTO job(item_id, lane, state, updated_at) VALUES (?, 'embedded', ?, 1)", (item, job))
    maintenance.rebuild_index(con)
    row = con.execute("SELECT sub_state, sub_fingerprint, n_cues, gone FROM item WHERE id = ?", (item,)).fetchone()
    pending_job = con.execute("SELECT count(*) FROM job WHERE item_id = ? AND state IN ('pending', 'running')", (item,)).fetchone()[0]
    assert row["n_cues"] == 0
    assert gone or row["sub_state"] != "indexed"        # a gone item is out of search whatever its state says
    if row["sub_state"] == "pending" and not row["gone"]:
        assert pending_job == 1 or row["sub_fingerprint"] is None       # a job reads it, or the next sync decides it
    if track and not gone and state in ("indexed", "none", "failed", "pending"):
        if source in READER_STATE and state == "none":
            return                  # a title the reader found nothing in (or one never decided for it) is not read again
        lane = con.execute("SELECT lane FROM job WHERE item_id = ?", (item,)).fetchone()[0]
        if source in READER_STATE:          # text that a reader made is read by that reader again
            assert (row["sub_state"], lane) == (READER_STATE[source], source) and pending_job == 1
            return
        assert row["sub_state"] == "pending" and pending_job == 1
        assert lane == ("embedded" if job or source == "embedded" else "api")
    if state in ("bitmap", "captions", "foreign"):
        assert row["sub_state"] == state


def test_the_maintenance_page_describes_the_command():
    from pathlib import Path
    text = (Path(__file__).parent.parent / "docs" / "maintenance.md").read_text(encoding="utf-8")
    assert "plexiac rebuild-index" in text


def test_a_rebuild_keeps_an_inferred_reading_started_flag(con):
    """An install counted as started only because a job had run must not fall back to the start hold."""
    lib = add_library(con)
    item = add_item(con, lib, "T", sub_state="indexed", sub_source="plex",
                    sub_detail=json.dumps({"state": "api", "track": {"key": "/k"}}))
    con.execute("INSERT INTO job(item_id, lane, state, updated_at) VALUES (?, 'api', 'done', 1)", (item,))
    maintenance.rebuild_index(con)
    assert settings.reading_started(con) is True


@pytest.mark.parametrize("gone", [0, 1])
@pytest.mark.parametrize("reader", ["ocr", "captions", "speech"])
def test_no_reader_item_is_left_read_with_no_text_and_no_job(con, reader, gone):
    """Every state and every source of an item whose text comes from an optional reader, with every job it can have:
    after a rebuild nothing is marked as read without text, and what was read, failed or was waiting is read again by
    the reader's own lane, in the state the coverage report shows."""
    from plexiac.models import READER_STATE
    lib = add_library(con)
    engine = SqliteTextIndex(con)
    detail = json.dumps({"state": READER_STATE[reader], "reason": "why", "track": {"index": 3, "codec": "pgs"}, "reader": reader})
    made = []
    for state in SUB_STATES:
        for source in (None, *SOURCES):
            for job in (None, *JOB_STATES):
                item = add_item(con, lib, f"{state}-{source}-{job}", sub_state=state, sub_source=source, sub_detail=detail,
                                sub_fingerprint="fp", gone=gone)
                if state == "indexed":
                    with db.transaction(con):
                        index(con, engine, item, say("some words"))
                if job:
                    con.execute("INSERT INTO job(item_id, lane, state, updated_at) VALUES (?, ?, ?, 1)", (item, reader, job))
                made.append((item, state, job))
    before = {i: tuple(con.execute("SELECT lane, state FROM job WHERE item_id = ?", (i,)).fetchone() or ()) for i, _, _ in made}
    maintenance.rebuild_index(con)
    for item, state, job in made:
        row = con.execute("SELECT sub_state, sub_fingerprint, n_cues, sub_detail FROM item WHERE id = ?", (item,)).fetchone()
        now = con.execute("SELECT lane, state FROM job WHERE item_id = ?", (item,)).fetchone()
        label = (state, job, gone)
        assert row["n_cues"] == 0 and (gone or row["sub_state"] != "indexed"), label
        if gone:
            assert tuple(now or ()) == before[item], label          # a title that is gone is left as it was
        elif state in ("indexed", "failed", "pending"):
            assert (row["sub_state"], tuple(now)) == (READER_STATE[reader], (reader, "pending")), label
            assert json.loads(row["sub_detail"])["state"] == READER_STATE[reader] and json.loads(row["sub_detail"])["reader"] == reader
        else:       # waiting for the reader, or found empty by it: neither is read again by a rebuild
            assert row["sub_state"] == state and tuple(now or ()) == before[item], label


def test_a_title_the_reader_found_nothing_in_is_not_read_again(con):
    lib = add_library(con)
    detail = json.dumps({"state": "bitmap", "reason": "Read the pictures and found no text.", "track": {"index": 3}, "reader": "ocr"})
    item = add_item(con, lib, "Empty", sub_state="bitmap", sub_detail=detail)
    con.execute("INSERT INTO job(item_id, lane, state, updated_at) VALUES (?, 'ocr', 'done', 1)", (item,))
    assert maintenance.rebuild_index(con)["queued"] == 0
    assert con.execute("SELECT state FROM job WHERE item_id = ?", (item,)).fetchone()[0] == "done"


def test_a_stop_interrupts_the_scan_for_lines_to_update(con):
    """The scan reads every stored line; a stop must not have to wait for it, and leaves the pass to the next start."""
    _, ids = _library_of_three(con, 1)
    con.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 20000) "
                "INSERT INTO cue(item_id, seq, start_ms, end_ms, text) SELECT ?, i + 100, i, i, 'plain line' FROM n", (ids[0],))
    con.execute("DELETE FROM meta WHERE key = ?", (maintenance.NORM_KEY,))
    assert maintenance.renormalise(con, stop=lambda: True) == 0
    assert con.execute("SELECT 1 FROM meta WHERE key = ?", (maintenance.NORM_KEY,)).fetchone() is None
    assert not con.in_transaction
    assert maintenance.renormalise(con) == 0         # the connection still works and the next start finishes it
    assert con.execute("SELECT value FROM meta WHERE key = ?", (maintenance.NORM_KEY,)).fetchone()[0] == maintenance.NORM_VERSION


def test_a_stop_interrupts_the_word_list_rebuild(con):
    lib = add_library(con)
    item = add_item(con, lib, "Film", sub_state="indexed", sub_source="plex")
    real = SqliteTextIndex(con)
    with db.transaction(con):
        index(con, real, item, say("caf\u00e9 " + " ".join(f"w{i:05d}" for i in range(20000))))
    store.refresh_vocab(con, real)
    before = con.execute("SELECT count(*) FROM vocab").fetchone()[0]
    con.execute("DELETE FROM meta WHERE key = ?", (maintenance.NORM_KEY,))
    stopping = []

    class StopsDuringTheWordList(SqliteTextIndex):
        def terms(self, min_docs: int = 1):
            stopping.append(True)
            yield from super().terms(min_docs)

    assert maintenance.renormalise(con, engine=StopsDuringTheWordList(con), stop=lambda: bool(stopping)) == 0
    assert con.execute("SELECT count(*) FROM vocab").fetchone()[0] == before
    assert con.execute("SELECT 1 FROM meta WHERE key = ?", (maintenance.NORM_KEY,)).fetchone() is None
    assert not con.in_transaction
