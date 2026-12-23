"""The plumbing for the optional readers (pictures, captions, speech): sync decisions, the upgrade of an installed
library, the crawler's lanes and limits, and the settings that switch them on. No reader exists yet: these tests use
fakes registered in the table, and prove that with every switch off nothing changes for an existing install."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time

import pytest

from plex_fixtures import CLIENT_ID, TOKEN, FakePlex, media, movie, paged, sub
from plexiac import db, settings
from plexiac.crawler import readers, worker
from plexiac.crawler.worker import Crawler, lane_limit_s
from plexiac.index import store
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.models import READER_LANES, READER_SETTING, READER_STATE, SubtitleTrack, TrackChoice
from plexiac.plex.client import PlexClient
from plexiac.plex.sync import _fingerprint, sync_library
from test_crawler_support import FakeClient, FakeDeps, add_item, add_library
from test_crawler_worker import make, running, states, until
from test_db_upgrade import _build
from test_index_support import GAP_MS, say


@pytest.fixture(autouse=True)
def only_the_plumbing(monkeypatch):
    """These tests are about the plumbing, with fakes in the table: the real readers (each has its own test file) are left out."""
    for lane in [lane for lane in readers.READERS if lane != "embedded"]:
        monkeypatch.delitem(readers.READERS, lane)



# ---- the settings ------------------------------------------------------------------------------------------------

def test_every_reader_is_off_by_default_and_each_has_one_setting(con):
    assert set(READER_SETTING) == set(READER_LANES) == {"ocr", "captions", "speech"}
    for key in READER_SETTING.values():
        assert settings.DEFAULTS[key] is False and settings.get(con, key) is False
    assert READER_STATE == {"ocr": "bitmap", "captions": "captions", "speech": "none"}


def test_a_switch_cannot_be_turned_on_for_a_reader_that_is_not_in_this_version(con, monkeypatch):
    for lane in READER_SETTING:                        # whichever readers this version has, the test looks at none of them
        monkeypatch.delitem(readers.READERS, lane, raising=False)
    assert readers.readers_available() == frozenset()
    for key in READER_SETTING.values():
        with pytest.raises(ValueError, match="cannot read titles this way yet"):
            settings.set(con, key, True)
        settings.set(con, key, False)                  # off is always allowed
        with pytest.raises(TypeError):
            settings.set(con, key, "yes")
        assert settings.get(con, key) is False


def test_a_reader_added_to_the_table_can_be_switched_on(con, monkeypatch):
    monkeypatch.setitem(readers.READERS, "speech", readers.read_embedded)
    assert readers.readers_available() == frozenset({"speech"})
    settings.set(con, "read_speech", True)
    assert settings.get(con, "read_speech") is True
    with pytest.raises(ValueError):
        settings.set(con, "read_pictures", True)


def test_the_table_holds_the_embedded_reader():
    assert set(readers.READERS) == {"embedded"}          # the fixture above takes the optional readers out for this file


# ---- what sync decides --------------------------------------------------------------------------------------------

def old_fingerprint(file: str, size: int, track: str | None, state: str) -> str:
    """The fingerprint before readers existed: a row with no reader must keep exactly this."""
    return hashlib.sha1(json.dumps([file, size, track, state]).encode()).hexdigest()


def _item(**kw):
    from plexiac.models import PlexItem
    return PlexItem(rating_key="1", library_key="1", kind="movie", title="T", file="/m/a.mkv", file_size=10, **kw)


def test_a_row_with_no_reader_keeps_its_fingerprint_and_a_row_with_one_gains_it():
    t = SubtitleTrack("77", "srt", "eng", None, False, False, None, 3, False)
    item = _item()
    assert _fingerprint(item, TrackChoice("embedded", t, "r")) == old_fingerprint("/m/a.mkv", 10, "77", "embedded")
    assert _fingerprint(item, TrackChoice("none", None, "r")) == old_fingerprint("/m/a.mkv", 10, None, "none")
    assert _fingerprint(item, TrackChoice("foreign", None, "r")) == old_fingerprint("/m/a.mkv", 10, None, "foreign")
    with_reader = _fingerprint(item, TrackChoice("none", None, "r", "speech"))
    assert with_reader != old_fingerprint("/m/a.mkv", 10, None, "none")
    assert len({_fingerprint(item, TrackChoice("none", None, "r", lane)) for lane in READER_LANES}) == 3


def picture(i, **kw) -> dict:
    return movie(i, f"Pictures {i}", medias=[media(file=f"/data/Films/p{i}.mkv", subs=(sub(500 + i, index=4, codec="hdmv_pgs_subtitle"),))], **kw)


def captioned(i) -> dict:
    m = media(file=f"/data/Films/c{i}.mkv")
    m["Part"][0]["Stream"][0]["closedCaptions"] = 1
    return movie(i, f"Captions {i}", medias=[m])


def silent(i) -> dict:
    return movie(i, f"Silent {i}", medias=[media(file=f"/data/Films/s{i}.mkv")])


def text(i) -> dict:
    return movie(i, f"Text {i}", medias=[media(file=f"/data/Films/t{i}.mkv", subs=(sub(600 + i, key=f"/library/streams/{600 + i}"),))])


def embedded(i) -> dict:
    return movie(i, f"Embedded {i}", medias=[media(file=f"/data/Films/e{i}.mkv", subs=(sub(700 + i, index=2),))])


def forced(i) -> dict:
    return movie(i, f"Forced {i}", medias=[media(file=f"/data/Films/f{i}.mkv", subs=(sub(800 + i, index=2, forced=True),))])


def foreign(i) -> dict:
    return movie(i, f"Foreign {i}", medias=[media(file=f"/data/Films/g{i}.mkv", subs=(sub(900 + i, index=2, lang="fre"),))])


def client_for(metas: list[dict]) -> PlexClient:
    fake = FakePlex({"/library/sections/1/all": lambda r: paged(metas)(r)})
    return PlexClient("http://plex.example:32400", TOKEN, CLIENT_ID, transport=fake.transport)


def add_lib(con) -> None:
    con.execute("INSERT INTO library(id, plex_key, title, kind, locations) VALUES (1, '1', 'Lib', 'movie', '[\"/data/Films\"]')")


async def test_each_title_with_no_text_gets_a_job_for_its_reader_and_keeps_its_state(con):
    add_lib(con)
    stats = await sync_library(con, client_for([picture(1), captioned(2), silent(3), text(4), embedded(5), forced(6), foreign(7)]), 1)
    assert stats.added == 7
    rows = {r["title"]: r for r in con.execute("SELECT * FROM item")}
    jobs = {r["item_id"]: (r["lane"], r["state"]) for r in con.execute("SELECT * FROM job")}
    expect = {"Pictures 1": ("bitmap", "ocr"), "Captions 2": ("captions", "captions"), "Silent 3": ("none", "speech")}
    for title, (state, lane) in expect.items():
        row = rows[title]
        assert row["sub_state"] == state and row["sub_source"] is None          # still labelled as before, no text yet
        assert jobs[row["id"]] == (lane, "pending")
        assert json.loads(row["sub_detail"])["reader"] == lane
    assert json.loads(rows["Pictures 1"]["sub_detail"])["track"]["index"] == 4   # the picture track is kept for the reader
    assert jobs[rows["Text 4"]["id"]] == ("api", "pending") and jobs[rows["Embedded 5"]["id"]] == ("embedded", "pending")
    for title in ("Forced 6", "Foreign 7"):
        assert rows[title]["id"] not in jobs and "reader" not in json.loads(rows[title]["sub_detail"])
    for title in ("Text 4", "Embedded 5"):
        assert "reader" not in json.loads(rows[title]["sub_detail"])


async def test_a_synced_title_waiting_for_a_reader_is_not_resynced_and_not_counted_as_waiting_to_be_read(con):
    add_lib(con)
    client = client_for([picture(1), silent(2)])
    await sync_library(con, client, 1)
    before = con.total_changes
    stats = await sync_library(con, client, 1)
    assert (stats.changed, stats.unchanged) == (0, 2) and con.total_changes == before
    assert con.execute("SELECT count(*) FROM item WHERE sub_state = 'pending'").fetchone()[0] == 0   # what Status counts


LEGACY_PICTURES = SubtitleTrack("501", "hdmv_pgs_subtitle", "eng", None, False, False, None, 4, False)


def legacy_choose(tracks, has_cc, prefer_sdh=False) -> TrackChoice:
    """What choose_track answered before readers: the same, with no reader and no picture track."""
    from plexiac.subtitles.select import choose_track
    c = choose_track(tracks, has_cc, prefer_sdh)
    return TrackChoice(c.state, None if c.state == "bitmap" else c.track, c.reason)


async def test_an_installed_library_is_not_read_or_decided_again_on_upgrade(tmp_path):
    """An install with read titles, made by the schema before this one, upgrades and syncs: the read titles are not
    touched; only the picture, caption and no-track rows (which now have a reader) gain a pending job, and the foreign
    row is decided once more to record its languages."""
    metas = [text(1), embedded(2), embedded(3), forced(4), foreign(5), picture(6), captioned(7), silent(8), silent(9)]
    legacy_db = tmp_path / "legacy.db"
    seed = db.open_database(tmp_path / "seed.db")
    seed.execute("INSERT INTO library(id, plex_key, title, kind, locations) VALUES (1, '1', 'Lib', 'movie', '[\"/data/Films\"]')")
    # the sync of the release before this one: the same choices, no reader
    await sync_library(seed, client_for(metas), 1, choose=legacy_choose, engine=object(), remove=lambda *a: None)
    old = _build(legacy_db, 3)
    old.row_factory = sqlite3.Row
    seed.execute(f"ATTACH DATABASE '{legacy_db.as_posix()}' AS old")
    for table in ("library", "item", "job"):
        seed.execute(f"INSERT INTO old.{table} SELECT * FROM main.{table}")
    seed.execute("DETACH DATABASE old")
    seed.close()
    engine = SqliteTextIndex(old)
    ids = {r["title"]: r["id"] for r in old.execute("SELECT id, title FROM item")}
    read = ["Text 1", "Embedded 2", "Embedded 3"]
    for title in read[:2]:       # two titles the crawler had read
        with db.transaction(old):
            store.index_item(old, engine, ids[title], say("never trust a robot", "the harbor is closed"), gap_ms=GAP_MS)
            old.execute("UPDATE item SET sub_state = 'indexed', sub_source = 'plex' WHERE id = ?", (ids[title],))
            old.execute("UPDATE job SET state = 'done' WHERE item_id = ?", (ids[title],))
    old.execute("INSERT INTO meta VALUES ('setting:prefer_sdh', 'true')")
    old.execute("INSERT INTO saved(kind, item_id, title, params, path, mime, bytes, created_at) "
                "VALUES ('meme', ?, 'Kept', '{}', 'a.jpg', 'image/jpeg', 10, 5)", (ids["Text 1"],))
    old.close()
    assert sqlite3.connect(legacy_db).execute("PRAGMA user_version").fetchone()[0] == 3

    con = db.open_database(legacy_db)         # the upgrade
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
        assert sorted(r[0] for r in con.execute("SELECT id FROM doc_docsize")) == sorted(ids[t] for t in read[:2])
        rows_before = {r["id"]: tuple(r) for r in con.execute("SELECT * FROM item")}
        jobs_before = {r["item_id"]: tuple(r) for r in con.execute("SELECT * FROM job")}
        saved_before = [tuple(r) for r in con.execute("SELECT * FROM saved")]
        stats = await sync_library(con, client_for(metas), 1)
        assert (stats.added, stats.changed, stats.gone, stats.unchanged) == (0, 5, 0, 4)
        for item_id, row in rows_before.items():
            now = tuple(con.execute("SELECT * FROM item WHERE id = ?", (item_id,)).fetchone())
            title = row[con.execute("SELECT * FROM item WHERE id = ?", (item_id,)).fetchone().keys().index("title")]
            if title in ("Pictures 6", "Captions 7", "Silent 8", "Silent 9", "Foreign 5"):
                continue
            assert now == row, title                              # every other row, including every read one, is byte for byte the same
        for item_id, row in jobs_before.items():
            if item_id not in {ids[t] for t in ("Pictures 6", "Captions 7", "Silent 8", "Silent 9")}:
                assert tuple(con.execute("SELECT * FROM job WHERE item_id = ?", (item_id,)).fetchone()) == row
        foreign_row = con.execute("SELECT sub_state, sub_detail FROM item WHERE id = ?", (ids["Foreign 5"],)).fetchone()
        assert foreign_row["sub_state"] == "foreign" and json.loads(foreign_row["sub_detail"])["languages"] == ["fr"]
        assert con.execute("SELECT count(*) FROM job WHERE item_id = ?", (ids["Foreign 5"],)).fetchone()[0] == 0
        for title, lane in (("Pictures 6", "ocr"), ("Captions 7", "captions"), ("Silent 8", "speech"), ("Silent 9", "speech")):
            job = con.execute("SELECT lane, state FROM job WHERE item_id = ?", (ids[title],)).fetchone()
            assert tuple(job) == (lane, "pending")
            assert con.execute("SELECT sub_state FROM item WHERE id = ?", (ids[title],)).fetchone()[0] == READER_STATE[lane]
        assert [tuple(r) for r in con.execute("SELECT * FROM saved")] == saved_before
        assert settings.get(con, "prefer_sdh") is True
        assert [r[0] for r in con.execute("SELECT item_id FROM cue GROUP BY item_id ORDER BY 1")] == sorted(ids[t] for t in read[:2])
    finally:
        con.close()


# ---- the crawler -------------------------------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def no_pressure_file(monkeypatch):
    monkeypatch.setattr("plexiac.crawler.worker.read_pressure", lambda: None)


class FakeReader:
    """A reader for one lane: records what it was handed and how many ran at once; returns SRT bytes."""

    def __init__(self, delay: float = 0.0, data: bytes = b"srt"):
        self.calls: list[tuple] = []
        self.active = self.peak = 0
        self.delay, self.data = delay, data

    async def __call__(self, deps, path, track, opts):
        self.calls.append((str(path), dict(track), opts))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.active -= 1
        return self.data


def reader_item(con, lib, title, lane, **kw):
    track = {"index": 4, "codec": "hdmv_pgs_subtitle", "stream_id": "9"}
    item = add_item(con, lib, title, lane=lane, state=READER_STATE[lane], track=track, **kw)
    detail = json.loads(con.execute("SELECT sub_detail FROM item WHERE id = ?", (item,)).fetchone()[0])
    con.execute("UPDATE item SET sub_detail = ? WHERE id = ?", (json.dumps({**detail, "state": READER_STATE[lane], "reader": lane}), item))
    return item


async def test_jobs_of_a_reader_that_is_switched_off_wait_and_the_crawler_says_it_is_idle(con, tmp_path, monkeypatch):
    lib = add_library(con)
    api = add_item(con, lib, "Text", lane="api")
    waiting = [reader_item(con, lib, f"R{lane}", lane) for lane in READER_LANES]
    fake, fakes = FakeDeps(), {lane: FakeReader() for lane in READER_LANES}
    for lane, r in fakes.items():
        monkeypatch.setitem(readers.READERS, lane, r)
    crawler = make(tmp_path / "plexiac.db", fake)
    async with running(crawler):
        await until(lambda: crawler.status()["state"] == "idle")
        status = crawler.status()
    assert states(tmp_path / "plexiac.db")[api] == "done"
    assert all(states(tmp_path / "plexiac.db")[i] == "pending" for i in waiting)
    assert all(not r.calls for r in fakes.values())
    assert status["readers"] == {"ocr": False, "captions": False, "speech": False}
    assert list(status["lanes"]) == ["api", "embedded", "ocr", "captions", "speech"]
    assert status["lanes"]["ocr"]["pending"] == 1 and "Nothing is waiting" in status["reason"]


async def test_a_switch_on_with_no_reader_in_the_table_claims_nothing(con, tmp_path):
    """The Settings route refuses the switch, but a stored value must not be able to start a job with no reader."""
    lib = add_library(con)
    item = reader_item(con, lib, "Spoken", "speech")
    con.execute("INSERT INTO meta VALUES ('setting:read_speech', 'true')")
    crawler = make(tmp_path / "plexiac.db", FakeDeps())
    async with running(crawler):
        await until(lambda: crawler.status()["state"] == "idle")
        assert crawler.status()["readers"]["speech"] is False
    assert states(tmp_path / "plexiac.db")[item] == "pending" and crawler.status()["errors"] == 0


async def test_with_a_reader_and_the_switch_on_a_job_is_read_parsed_and_indexed_with_its_source(con, tmp_path, monkeypatch):
    lib = add_library(con)
    item = reader_item(con, lib, "Pictures", "ocr", file="/m/p.mkv")
    reader = FakeReader()
    monkeypatch.setitem(readers.READERS, "ocr", reader)
    settings.set(con, "read_pictures", True)
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await until(lambda: fake.indexed == [item])
    assert states(tmp_path / "plexiac.db")[item] == "done"
    assert states(tmp_path / "plexiac.db", "item", "sub_state")[item] == "indexed"
    assert states(tmp_path / "plexiac.db", "item", "sub_source")[item] == "ocr"
    path, track, opts = reader.calls[0]
    assert path.replace("\\", "/") == "/m/p.mkv" and track["index"] == 4
    assert opts.timeout_s == lane_limit_s("ocr", worker.SLOWEST_RATE, 0) and opts.threads == 2          # full speed: two threads


async def test_a_slowed_reader_gets_one_thread(con, tmp_path, monkeypatch):
    lib = add_library(con)
    reader_item(con, lib, "Spoken", "speech")
    reader = FakeReader()
    monkeypatch.setitem(readers.READERS, "speech", reader)
    settings.set(con, "read_speech", True)
    client = FakeClient(sessions=[{"state": "playing", "transcode": False}])      # one stream: the normal pace slows down
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake, client)):
        await until(lambda: reader.calls)
    assert reader.calls[0][2].threads == 1 and reader.calls[0][2].readrate is not None


async def test_the_reader_lanes_take_one_job_at_a_time_whatever_the_pace(con, tmp_path, monkeypatch):
    lib = add_library(con)
    for n in range(4):
        reader_item(con, lib, f"R{n}", "ocr")
    reader = FakeReader(delay=0.05)
    monkeypatch.setitem(readers.READERS, "ocr", reader)
    settings.set(con, "read_pictures", True)
    settings.set(con, "reading_pace", "fast")           # four files at once for the plain lanes
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await until(lambda: len(fake.indexed) == 4)
    assert reader.peak == 1 and len(reader.calls) == 4


async def test_the_reader_lanes_run_only_when_the_api_and_embedded_lanes_have_nothing(con, tmp_path, monkeypatch):
    lib = add_library(con)
    ocr = reader_item(con, lib, "Pictures", "ocr", priority=99)
    emb = add_item(con, lib, "Emb", lane="embedded")
    monkeypatch.setitem(readers.READERS, "ocr", FakeReader())
    settings.set(con, "read_pictures", True)
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await until(lambda: len(fake.indexed) == 2)
    assert fake.indexed == [emb, ocr]


async def test_a_reader_that_finds_no_text_keeps_the_label_says_why_and_is_not_tried_again(con, tmp_path, monkeypatch):
    lib = add_library(con)
    items = {lane: reader_item(con, lib, f"R{lane}", lane) for lane in READER_LANES}
    fakes = {lane: FakeReader() for lane in READER_LANES}
    for lane, r in fakes.items():
        monkeypatch.setitem(readers.READERS, lane, r)
        settings.set(con, READER_SETTING[lane], True)
    fake = FakeDeps(cues=[])
    crawler = make(tmp_path / "plexiac.db", fake)
    async with running(crawler):
        await until(lambda: crawler.status()["state"] == "idle")
        await asyncio.sleep(0.15)               # a retry would show here
    p = tmp_path / "plexiac.db"
    for lane, item in items.items():
        assert states(p)[item] == "done"
        assert states(p, "item", "sub_state")[item] == READER_STATE[lane]          # the picture or caption label stays
        assert states(p, "item", "sub_source")[item] is None
        detail = json.loads(states(p, "item", "sub_detail")[item])
        assert detail["reason"] == worker.EMPTY_READ[lane] and detail["state"] == READER_STATE[lane] and detail["reader"] == lane
        assert len(fakes[lane].calls) == 1
    assert sorted(fake.indexed) == sorted(items.values())


async def test_a_reader_that_fails_three_times_marks_the_title_failed_and_a_rebuild_can_find_its_reader_again(con, tmp_path, monkeypatch):
    from plexiac.index import maintenance
    lib = add_library(con)
    item = reader_item(con, lib, "Pictures", "ocr")

    async def broken(deps, path, track, opts):
        raise RuntimeError("tesseract fell over")
    monkeypatch.setitem(readers.READERS, "ocr", broken)
    settings.set(con, "read_pictures", True)
    async with running(make(tmp_path / "plexiac.db", FakeDeps())):
        await until(lambda: states(tmp_path / "plexiac.db")[item] == "failed")
    row = con.execute("SELECT sub_state, sub_detail FROM item WHERE id = ?", (item,)).fetchone()
    assert row["sub_state"] == "failed" and json.loads(row["sub_detail"])["reader"] == "ocr"
    assert maintenance.rebuild_index(con)["queued"] == 1
    assert tuple(con.execute("SELECT lane, state FROM job WHERE item_id = ?", (item,)).fetchone()) == ("ocr", "pending")
    assert con.execute("SELECT sub_state FROM item WHERE id = ?", (item,)).fetchone()[0] == "bitmap"


# ---- the time limit, in one place ---------------------------------------------------------------------------------

def test_one_function_gives_every_lane_its_limit():
    long_ms = 3 * 3600 * 1000
    for lane in ("api", "embedded"):
        assert lane_limit_s(lane, 4.0, long_ms) == worker.extract_limit_s(4.0, long_ms)
    assert lane_limit_s("ocr", None, long_ms) == worker.extract_limit_s(None, long_ms) + 3600
    assert lane_limit_s("captions", None, long_ms) == 3 * 3 * 3600                   # three times the length
    assert lane_limit_s("captions", None, 60_000) == worker.EXTRACT_TIMEOUT_S         # never below the floor
    assert lane_limit_s("speech", None, long_ms) == 6 * 3 * 3600
    assert lane_limit_s("speech", None, 60_000) == 3 * 3600                           # at least three hours
    assert lane_limit_s("speech", 2.0, 0) == 6 * worker.UNKNOWN_LENGTH_S              # a title of unknown length is long
    for lane in READER_LANES:         # none is below the sweep's cutoff, which is what lets it skip the lane lookup
        assert lane_limit_s(lane, worker.SLOWEST_RATE, 0) + 600.0 >= worker.EXTRACT_TIMEOUT_S + 600.0


@pytest.mark.parametrize(("lane", "age_s", "returned"), [
    ("embedded", worker.STALE_RUNNING_S + 60, True),
    ("ocr", worker.STALE_RUNNING_S + 60, False),                       # a picture job is allowed an extra hour
    ("ocr", worker.lane_limit_s("ocr", worker.SLOWEST_RATE, 0) + 700, True),
    ("captions", worker.STALE_RUNNING_S + 60, False),                  # a caption read of an unknown length is long
    ("captions", worker.lane_limit_s("captions", worker.SLOWEST_RATE, 0) + 700, True),
    ("speech", 3 * 3600 + 700, False),
    ("speech", worker.lane_limit_s("speech", worker.SLOWEST_RATE, 0) + 700, True),
])
def test_the_stale_sweep_gives_each_lane_its_own_limit(con, lane, age_s, returned):
    lib = add_library(con)
    item = add_item(con, lib, "T", lane=lane)
    con.execute("UPDATE item SET duration_ms = 0 WHERE id = ?", (item,))
    con.execute("UPDATE job SET state = 'running', updated_at = ? WHERE item_id = ?", (int(time.time() - age_s), item))
    assert Crawler._requeue_stale(con, frozenset()) == (1 if returned else 0)
    assert con.execute("SELECT state FROM job WHERE item_id = ?", (item,)).fetchone()[0] == ("pending" if returned else "running")


# ---- the process helper readers use --------------------------------------------------------------------------------

async def test_a_reader_starts_its_children_through_the_one_low_priority_helper(monkeypatch):
    from types import SimpleNamespace

    from plexiac.media import runner
    started, lowered = [], []

    async def fake_exec(*argv, **kwargs):
        started.append((argv, kwargs))
        return SimpleNamespace(pid=4242)
    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(runner, "_lower_priority", lambda pid: lowered.append(pid))
    proc = await runner.spawn_low_priority("tool", "--flag", stdin=None)
    assert proc.pid == 4242 and started[0][0] == ("tool", "--flag") and started[0][1]["stdin"] is None
    assert lowered == [4242]                      # (a no-op on Windows, which lowers the priority at creation instead)
    if runner.sys.platform == "win32":
        assert started[0][1]["creationflags"] == runner.WINDOWS_BELOW_NORMAL
    await runner.spawn_low_priority("tool", low_priority=False)
    assert "creationflags" not in started[1][1] and lowered == [4242]      # normal priority when asked


async def test_a_reader_started_at_full_speed_slows_to_one_thread_when_someone_starts_watching(con, tmp_path, monkeypatch):
    lib = add_library(con)
    reader_item(con, lib, "Spoken", "speech")
    release, started, seen, reader_now = asyncio.Event(), asyncio.Event(), [], []

    async def reader(deps, path, track, opts):
        reader_now.append(opts.now)
        seen.append(opts.now())              # what it was told at the start
        started.set()
        await release.wait()
        return b"srt"

    monkeypatch.setitem(readers.READERS, "speech", reader)
    settings.set(con, "read_speech", True)
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.05"))
    client = FakeClient()
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake, client)):
        await asyncio.wait_for(started.wait(), 10)
        assert seen[0].threads == 2 and seen[0].readrate is None
        client.sessions_list = [{"state": "playing", "transcode": False}]
        await until(lambda: reader_now[0]().threads == 1)
        assert reader_now[0]().readrate is not None
        release.set()
        await until(lambda: len(fake.indexed) == 1)


async def test_a_reader_limit_covers_a_read_at_the_slowest_pace_it_may_be_told_to_use(con, tmp_path, monkeypatch):
    lib = add_library(con)
    item = reader_item(con, lib, "Long", "ocr")
    hours3 = 3 * 3600 * 1000
    con.execute("UPDATE item SET duration_ms = ? WHERE id = ?", (hours3, item))
    release, started, opts_seen = asyncio.Event(), asyncio.Event(), []

    async def reader(deps, path, track, opts):
        opts_seen.append(opts)
        started.set()
        await release.wait()
        return b"srt"

    monkeypatch.setitem(readers.READERS, "ocr", reader)
    settings.set(con, "read_pictures", True)
    settings.set(con, "reading_pace", "gentle")
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", ("setting:sessions_poll_s", "0.05"))
    client = FakeClient()
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake, client)):
        await asyncio.wait_for(started.wait(), 10)
        client.sessions_list = [{"state": "playing", "transcode": False}] * 2
        await until(lambda: opts_seen[0].now().threads == 1)
        slowed = opts_seen[0].now().readrate
        assert slowed is not None
        assert opts_seen[0].timeout_s >= lane_limit_s("ocr", slowed, hours3)      # the limit of the pace it may be slowed to
        release.set()
        await until(lambda: len(fake.indexed) == 1)


async def test_a_pause_before_the_reader_task_first_runs_puts_the_job_back(con, tmp_path, monkeypatch):
    lib = add_library(con)
    item = reader_item(con, lib, "Pictures", "ocr", file="/m/p.mkv")
    reader = FakeReader()
    monkeypatch.setitem(readers.READERS, "ocr", reader)
    settings.set(con, "read_pictures", True)
    crawler = make(tmp_path / "plexiac.db", FakeDeps())
    announce, paused = crawler._announce, []

    def pause_at_once(decision):                # called right after the reader task is made, before it has run at all
        announce(decision)
        paused.append(True)
        crawler.pause()
    crawler._announce = pause_at_once
    async with running(crawler):
        await until(lambda: paused and states(tmp_path / "plexiac.db")[item] == "pending")
        assert not reader.calls and crawler.status()["current"] is None
