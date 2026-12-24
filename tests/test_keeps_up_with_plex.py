"""What goes wrong once a library changes after the first read: nothing asks Plex again, a replaced file no longer matches
the recorded track, a long path or a frame-timed subtitle file cannot be read, and a failed title is never tried again."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from plexiac import settings
from plexiac.db import connect, transaction
from plexiac.index.maintenance import retry_failed
from plexiac.plex.client import parse_item
from plexiac.plex.sync import MANY_GONE, MostlyGone, sync_library
from plexiac.subtitles.extract import ExtractError
from plexiac.subtitles.isolated import parse_isolated
from plexiac.subtitles.streams import frame_rate, index_in_file
from plexiac.web import api
from test_crawler_support import FakeClient, FakeDeps, add_item, add_library
from test_pages_admin import site  # noqa: F401
from test_web_api import cfg  # noqa: F401


def stream(index, kind="subtitle", language="eng", codec="subrip", title=None, **flags):
    return {"index": index, "codec_type": kind, "codec_name": codec, "disposition": flags,
            "tags": {k: v for k, v in (("language", language), ("title", title)) if v}}


TRACK = {"index": 2, "language": "eng"}


def pick(streams, track=TRACK, languages=("en",), sdh=False):
    return index_in_file(track, streams, languages, sdh)


# ---- the recorded track against the file ----

def test_a_recorded_track_the_file_agrees_with_is_kept():
    assert pick([stream(1, "audio"), stream(2), stream(3)]) == 2
    assert pick([stream(2, language=None)]) == 2
    assert pick([stream(2, language="und")]) == 2
    assert pick([stream(2, language="nqo"), stream(3)]) == 2      # a tag nobody knows is no contradiction


def test_a_number_that_now_points_at_the_audio_moves_to_the_real_track():
    streams = [stream(0, "video", None), stream(1, "audio", "por"), stream(2, "audio", "eng"),
               stream(3, language="por", forced=1), stream(5, title="English [SDH]"), stream(6, language="ara")]
    assert pick(streams) == 5


def test_a_number_that_now_points_at_another_language_moves_too():
    assert pick([stream(2, language="ger"), stream(3)]) == 3


def test_a_track_that_is_gone_is_an_error_and_never_another_language():
    with pytest.raises(ExtractError, match="not in the file"):
        pick([stream(2, language="ger"), stream(3, language="fre")])


def test_a_number_that_now_points_at_forced_or_commentary_lines_moves():
    for wrong in (stream(2, forced=1), stream(2, title="Commentary"), stream(2, codec="hdmv_pgs_subtitle")):
        assert pick([wrong, stream(3)]) == 3
        assert pick([wrong]) == 2                 # nothing better in the file: read as before


def test_a_file_that_cannot_be_examined_is_read_as_recorded():
    assert pick([]) == 2


async def test_the_crawler_reads_the_track_the_file_has(tmp_path):
    from plexiac.crawler.readers import ReadOpts, read_embedded
    fake = FakeDeps()

    async def streams(path):
        return [stream(2, "audio"), stream(5)]
    fake.file_streams = streams
    await read_embedded(fake.deps(), tmp_path, {**TRACK, "languages": ["en"], "prefer_sdh": False}, ReadOpts(None, 5))
    assert fake.extract_calls[0][1] == 5


# ---- paths and formats ----

@pytest.mark.parametrize(("reported", "stored"), [
    ("\\\\?\\D:\\Films\\A\\a.mkv", "D:\\Films\\A\\a.mkv"),
    ("\\\\?\\UNC\\nas\\films\\a.mkv", "\\\\nas\\films\\a.mkv"),
    ("\\\\nas\\films\\a.mkv", "\\\\nas\\films\\a.mkv"),
    ("/data/a.mkv", "/data/a.mkv"),
])
def test_the_long_path_prefix_is_dropped_where_plex_reports_it(reported, stored):
    item = parse_item({"ratingKey": 1, "type": "movie", "title": "A", "Media": [{"Part": [{"file": reported}]}]}, "1")
    assert item.file == item.media["file"] == stored


FRAMES = b"{25}{50}First line|second line\r\n{75}{100}{y:i}Last\r\n"


def test_a_frame_timed_file_called_srt_is_read_at_the_videos_rate():
    cues = parse_isolated(FRAMES, "srt", fps=25.0)
    assert [(c.start_ms, c.end_ms) for c in cues] == [(1000, 2000), (3000, 4000)]
    assert "First line" in cues[0].text and cues[1].text == "Last"


def test_a_rate_stated_in_the_file_wins():
    assert parse_isolated(b"{1}{1}50\r\n" + FRAMES, "srt", fps=25.0)[0].start_ms == 500


def test_without_a_rate_the_reason_says_so():
    with pytest.raises(ValueError, match="frame rate"):
        parse_isolated(FRAMES, "srt")


def test_frame_rate_skips_a_cover_picture():
    assert frame_rate([{"codec_type": "video", "avg_frame_rate": "90000/1", "disposition": {"attached_pic": 1}},
                       {"codec_type": "video", "avg_frame_rate": "0/0", "r_frame_rate": "24000/1001"}]) == pytest.approx(23.976, abs=.001)
    assert frame_rate([]) is None


async def test_the_crawler_asks_the_video_for_the_rate(tmp_path, con):
    from plexiac.crawler.worker import Crawler
    fake = FakeDeps()
    seen = {}

    async def streams(path):
        return [{"codec_type": "video", "avg_frame_rate": "25/1"}]
    fake.file_streams = streams
    fake.parse = lambda data, codec=None, **kw: seen.update(kw) or fake.cues

    class Client(FakeClient):
        async def subtitle_bytes(self, key):
            return FRAMES
    add_item(con, add_library(con), "Example")
    crawler = Crawler(None, lambda: con, Client, deps=fake.deps())
    crawler._client = Client()
    row = con.execute("SELECT media, sub_detail, duration_ms, '[]' AS locations FROM item").fetchone()
    await crawler._fetch("api", row, None, settings.all(con))
    assert seen["fps"] == 25.0


async def test_a_frame_timed_file_needs_no_reachable_video(con):
    from plexiac.crawler.worker import Crawler
    fake = FakeDeps()
    fake.local_path = lambda *a, **k: None

    class Client(FakeClient):
        async def subtitle_bytes(self, key):
            return b"{1}{1}25\r\n" + FRAMES
    add_item(con, add_library(con), "Example")
    crawler = Crawler(None, lambda: con, Client, deps=fake.deps())
    crawler._client = Client()
    row = con.execute("SELECT media, sub_detail, duration_ms, '[]' AS locations FROM item").fetchone()
    assert (await crawler._fetch("api", row, None, settings.all(con)))[0] == fake.cues


# ---- trying again ----

def fail(con, title, age_s):
    i = add_item(con, add_library(con, title), title, state="failed", source="embedded", lane="embedded")
    con.execute("UPDATE job SET state = 'failed', attempts = 3, last_error = 'x', updated_at = ? WHERE item_id = ?",
                (int(time.time()) - age_s, i))
    return i


def test_failed_titles_go_back_to_the_queue(con):
    old, new = fail(con, "Old", 8 * 86400), fail(con, "New", 60)
    assert retry_failed(con, older_than_s=7 * 86400) == 1
    state = "SELECT i.sub_state, j.state, j.attempts, j.last_error FROM item i JOIN job j ON j.item_id = i.id WHERE i.id = ?"
    assert tuple(con.execute(state, (old,)).fetchone()) == ("pending", "pending", 0, None)
    assert con.execute(state, (new,)).fetchone()[0] == "failed"
    assert retry_failed(con) == 1


async def test_the_try_again_button(site):  # noqa: F811
    con = site.app.state.con
    with transaction(con):
        i = fail(con, "Broken", 60)
    assert "btn-retry" in (await site.get("/status/details")).text
    assert (await site.post("/status/retry")).status_code == 303
    assert con.execute("SELECT state FROM job WHERE item_id = ?", (i,)).fetchone()[0] == "pending"
    assert "btn-retry" not in (await site.get("/status/details")).text


# ---- asking Plex again ----

def started(app, synced_ago=None):
    con = app.state.con
    with transaction(con):
        con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, '1')", (settings.READING_STARTED_KEY,))
        if synced_ago is not None:
            con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (api.SYNCED_KEY, str(int(time.time() - synced_ago))))


async def test_when_a_sync_is_due(site):  # noqa: F811
    app, now = site.app, time.time()
    assert not api.sync_due(app, now)                 # setup is not finished
    started(app)
    assert api.sync_due(app, now)                     # an install from before this was recorded
    started(app, 60)
    assert not api.sync_due(app, now)
    started(app, api.SYNC_EVERY_S + 60)
    assert api.sync_due(app, now)
    app.state.sync_tried = now - 60                   # the last try failed a minute ago
    assert not api.sync_due(app, now)
    assert api.sync_due(app, now + api.SYNC_RETRY_S)


async def test_the_app_syncs_by_itself_and_remembers_when(site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(api, "SYNC_LOOK_S", 0.01)
    app = site.app
    started(app)
    asked = []

    async def sync(con, client, library_id, *, unattended=False):
        asked.append(unattended)
        return {"added": 0}
    app.state.sync_library = sync
    task = asyncio.create_task(api.keep_synced(app))
    try:
        for _ in range(500):
            await asyncio.sleep(0.01)
            if app.state.sync["stats"]:
                break
    finally:
        task.cancel()
    assert app.state.sync["stats"] and all(asked)
    with connect(app.state.cfg.db_path) as con:
        assert con.execute("SELECT value FROM meta WHERE key = ?", (api.SYNCED_KEY,)).fetchone()
    assert "Just now" in (await site.get("/status/details")).text


async def test_an_unattended_sync_keeps_a_library_that_vanished(con):
    lib = add_library(con)
    for n in range(MANY_GONE + 5):
        add_item(con, lib, f"Title {n}")

    class Empty:
        async def items(self, key, kind):
            for _ in ():
                yield
    kept = "SELECT COUNT(*) FROM item WHERE gone = 0"
    with pytest.raises(MostlyGone, match="more than half"):
        await sync_library(con, Empty(), lib, unattended=True)
    assert con.execute(kept).fetchone()[0] == MANY_GONE + 5
    await sync_library(con, Empty(), lib)              # a person pressed the button
    assert con.execute(kept).fetchone()[0] == 0


async def test_a_library_that_vanished_does_not_hold_up_the_others(site):  # noqa: F811
    app, done = site.app, []
    for title in ("A gone", "B fine"):
        add_library(app.state.con, title)
    app.state.con.commit()

    async def sync(con, client, library_id, *, unattended=False):
        if con.execute("SELECT title FROM library WHERE id = ?", (library_id,)).fetchone()[0] == "A gone":
            raise MostlyGone(500)
        done.append(library_id)
        return {"added": 0}
    app.state.sync_library = sync
    started(app)
    api.begin_sync(app, unattended=True)
    await app.state.sync_task
    assert done and "more than half" in app.state.sync["error"]
    assert not api.sync_due(app, time.time() + api.SYNC_RETRY_S + 1)      # looked at again at the usual time


async def test_a_sync_tries_old_failures_again(site):  # noqa: F811
    con = site.app.state.con
    with transaction(con):
        old, new = fail(con, "Old", 8 * 86400), fail(con, "New", 60)
    api.begin_sync(site.app)
    await site.app.state.sync_task
    states = dict(con.execute("SELECT item_id, state FROM job").fetchall())
    assert (states[old], states[new]) == ("pending", "failed")
    assert json.loads(con.execute("SELECT sub_detail FROM item WHERE id = ?", (old,)).fetchone()[0])["state"] == "embedded"
