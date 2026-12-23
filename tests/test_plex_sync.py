from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from plex_fixtures import CLIENT_ID, TOKEN, FakePlex, episode, media, movie, paged, show, sub
from plexiac import settings
from plexiac.crawler.sync_all import sync_libraries
from plexiac.models import TrackChoice
from plexiac.plex.client import PlexClient
from plexiac.plex.sync import check_paths, map_path, sync_library


def fake_choose(tracks, has_cc, prefer_sdh=False) -> TrackChoice:
    for t in tracks:
        if t.key:
            return TrackChoice("api", t, "Plex serves it.")
    if tracks:
        return TrackChoice("embedded", tracks[0], "Inside the file.")
    return TrackChoice("none", None, "No subtitles.")


class Remover:
    """Stands in for index.store.remove_item: records the call and drops the item's index rows."""

    def __init__(self):
        self.calls: list[int] = []

    def __call__(self, con, engine, item_id: int) -> None:
        self.calls.append(item_id)
        con.execute("DELETE FROM cue WHERE item_id = ?", (item_id,))


def setup(con, metas: list[dict], kind: str = "movie"):
    con.execute("INSERT INTO library(id, plex_key, title, kind, locations) VALUES (1, '1', 'Lib', ?, '[\"/data/Films\"]')",
                (kind,))
    routes = {"/library/sections/1/all": lambda r: paged(metas)(r)}
    fake = FakePlex(routes)
    return PlexClient("http://plex.example:32400", TOKEN, CLIENT_ID, transport=fake.transport), metas


async def run(con, client, remover=None):
    return await sync_library(con, client, 1, engine=object(), remove=remover or Remover(), choose=fake_choose)


def with_sub(key: int, size: int = 1000, **kw) -> dict:
    return movie(key, medias=[media(size=size, file=f"/data/Films/{key}.mkv",
                                    subs=(sub(100 + key, key=f"/library/streams/{100 + key}"),))], **kw)


async def test_first_sync_adds_items_and_queues_jobs(con):
    client, _ = setup(con, [with_sub(1), movie(2, medias=[media(file="/data/Films/2.mkv", subs=(sub(7, index=2),))]),
                            movie(3)])
    stats = await run(con, client)
    assert (stats.added, stats.changed, stats.gone, stats.unchanged) == (3, 0, 0, 0)
    rows = {r["rating_key"]: r for r in con.execute("SELECT * FROM item")}
    assert rows["1"]["sub_state"] == "pending" and rows["1"]["sub_source"] == "sidecar"
    assert rows["3"]["sub_state"] == "none" and rows["3"]["sub_source"] is None
    jobs = {r["item_id"]: r["lane"] for r in con.execute("SELECT * FROM job")}
    assert jobs == {rows["1"]["id"]: "api", rows["2"]["id"]: "embedded"}
    assert json.loads(rows["1"]["facets"])["genre"] == ["Drama"]
    assert json.loads(rows["1"]["sub_detail"])["track"]["stream_id"] == "101"
    assert con.execute("SELECT synced_at FROM library").fetchone()[0] is not None
    assert settings.generation(con) > 0


async def test_second_sync_of_unchanged_data_writes_nothing(con):
    client, _ = setup(con, [with_sub(1), movie(2)])
    await run(con, client)
    before = con.total_changes
    stats = await run(con, client)
    assert con.total_changes == before
    assert (stats.added, stats.changed, stats.gone, stats.unchanged) == (0, 0, 0, 2)


async def test_changed_file_size_creates_a_new_job(con):
    metas = [with_sub(1, size=1000)]
    client, _ = setup(con, metas)
    await run(con, client)
    con.execute("UPDATE item SET sub_state = 'indexed'")
    con.execute("UPDATE job SET state = 'done'")
    metas[0] = with_sub(1, size=2000)
    stats = await run(con, client)
    assert stats.changed == 1
    assert con.execute("SELECT sub_state FROM item").fetchone()[0] == "pending"
    assert con.execute("SELECT state, attempts FROM job").fetchall()[0][:] == ("pending", 0)


async def test_metadata_change_alone_keeps_the_subtitle_decision(con):
    metas = [with_sub(1)]
    client, _ = setup(con, metas)
    await run(con, client)
    con.execute("UPDATE item SET sub_state = 'indexed'")
    con.execute("UPDATE job SET state = 'done'")
    metas[0] = with_sub(1, viewCount=1, lastViewedAt=1700009999)
    stats = await run(con, client)
    row = con.execute("SELECT * FROM item").fetchone()
    assert stats.changed == 1 and row["watched"] == 1 and row["last_viewed_at"] == 1700009999
    assert row["sub_state"] == "indexed"
    assert con.execute("SELECT state FROM job").fetchone()[0] == "done"


async def test_item_missing_from_plex_becomes_gone_and_loses_its_index_rows(con):
    metas = [with_sub(1), with_sub(2)]
    client, _ = setup(con, metas)
    await run(con, client)
    ids = {r["rating_key"]: r["id"] for r in con.execute("SELECT id, rating_key FROM item")}
    con.execute("INSERT INTO cue VALUES (?, 0, 0, 1000, 'hello')", (ids["2"],))
    remover = Remover()
    del metas[1]
    stats = await run(con, client, remover)
    assert stats.gone == 1 and remover.calls == [ids["2"]]
    assert con.execute("SELECT gone FROM item WHERE rating_key = '2'").fetchone()[0] == 1
    assert con.execute("SELECT count(*) FROM cue").fetchone()[0] == 0
    assert con.execute("SELECT count(*) FROM job WHERE item_id = ?", (ids["2"],)).fetchone()[0] == 0
    again = await run(con, client, remover)                       # already gone: nothing more to do
    assert again.gone == 0 and remover.calls == [ids["2"]]


async def test_item_that_returns_is_queued_again(con):
    metas = [with_sub(1)]
    client, _ = setup(con, metas)
    await run(con, client)
    saved = metas.pop()
    await run(con, client)
    metas.append(saved)
    stats = await run(con, client)
    row = con.execute("SELECT gone, sub_state FROM item").fetchone()
    assert stats.changed == 1 and tuple(row) == (0, "pending")
    assert con.execute("SELECT count(*) FROM job").fetchone()[0] == 1


async def test_episodes_get_show_facts_and_season_numbers(con):
    fake = FakePlex({"/library/sections/2/all": lambda r: paged(
        [show(10)] if r.url.params["type"] == "2" else [episode(20)])(r)})
    con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '2', 'Shows', 'show')")
    client = PlexClient("http://plex.example:32400", TOKEN, CLIENT_ID, transport=fake.transport)
    await run(con, client)
    row = con.execute("SELECT * FROM item").fetchone()
    assert (row["kind"], row["show_title"], row["season"], row["episode"]) == ("episode", "Example Show", 2, 3)
    facets = json.loads(row["facets"])
    assert facets["genre"] == ["Comedy", "Satire"] and facets["studio"] == "Example Network"


# ---- path mapping -----------------------------------------------------------------------------------

@pytest.mark.parametrize(("plex_path", "mappings", "expected"), [
    ("/data/Films/A Film/a.mkv", [("/data/Films", "/media/films")], "/media/films/A Film/a.mkv"),
    ("/data/Films/", [("/data/Films", "/media/films")], "/media/films"),
    ("/data/Films/a.mkv", [("/data/Films/", "/media/films/")], "/media/films/a.mkv"),
    (r"D:\Films\A Film\a.mkv", [("D:\\Films", "/media/films")], "/media/films/A Film/a.mkv"),
    (r"d:\films\A Film\a.mkv", [("D:\\Films\\", "/media/films")], "/media/films/A Film/a.mkv"),
    ("D:/Films/a.mkv", [("D:\\Films", "/media/films")], "/media/films/a.mkv"),
    (r"\\nas\share\Films\a.mkv", [(r"\\nas\share", "/media")], "/media/Films/a.mkv"),
    ("/data/films/a.mkv", [("/data/Films", "/media/films")], None),             # POSIX paths are case-sensitive
    ("/data/FilmsExtra/a.mkv", [("/data/Films", "/media/films")], None),        # whole components only
    ("/other/a.mkv", [("/data/Films", "/media/films")], None),
    ("/data/Films/a.mkv", [], None),
    ("/data/Films/Sub/a.mkv", [("/data", "/media/all"), ("/data/Films", "/media/films")], "/media/films/Sub/a.mkv"),
    ("/data/x.mkv", [("/", "/media")], "/media/data/x.mkv"),
])
def test_map_path(plex_path, mappings, expected):
    got = map_path(plex_path, mappings)
    assert (got.as_posix() if got else None) == expected


def test_check_paths_reads_a_sample_file(con, tmp_path):
    media_dir = tmp_path / "films"
    media_dir.mkdir()
    (media_dir / "1.mkv").write_bytes(b"x")
    settings.set(con, "path_mappings", [["/data/Films", str(media_dir)]])
    con.execute("INSERT INTO library(id, plex_key, title, kind, locations) VALUES (1, '1', 'Films', 'movie', '[\"/data/Films\"]')")
    con.execute("INSERT INTO library(id, plex_key, title, kind, locations) VALUES (2, '2', 'Empty', 'movie', '[\"/data/Films\"]')")
    con.execute("INSERT INTO library(id, plex_key, title, kind, locations) VALUES (3, '3', 'Lost', 'movie', '[\"/nowhere\"]')")
    con.execute("INSERT INTO item(rating_key, library_id, kind, title, media) VALUES ('1', 1, 'movie', 'A Film', ?)",
                (json.dumps({"file": "/data/Films/1.mkv"}),))
    con.execute("INSERT INTO item(rating_key, library_id, kind, title, media) VALUES ('9', 3, 'movie', 'B Film', ?)",
                (json.dumps({"file": "/nowhere/9.mkv"}),))
    cfg = SimpleNamespace(media_root=tmp_path)
    assert check_paths(con, cfg) == {1: True, 2: True, 3: False}     # library 2 has no items: its folder is checked
    assert [r["path_ok"] for r in con.execute("SELECT path_ok FROM library ORDER BY id")] == [1, 1, 0]


def test_check_paths_missing_file_is_not_ok(con, tmp_path):
    settings.set(con, "path_mappings", [["/data/Films", str(tmp_path)]])
    con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Films', 'movie')")
    con.execute("INSERT INTO item(rating_key, library_id, kind, title, media) VALUES ('1', 1, 'movie', 'A Film', ?)",
                (json.dumps({"file": "/data/Films/missing.mkv"}),))
    assert check_paths(con, SimpleNamespace(media_root=tmp_path)) == {1: False}


def test_check_paths_relative_mapping_lives_under_the_media_root(con, tmp_path):
    (tmp_path / "films").mkdir()
    (tmp_path / "films" / "1.mkv").write_bytes(b"x")
    settings.set(con, "path_mappings", [["/data/Films", "films"]])
    con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Films', 'movie')")
    con.execute("INSERT INTO item(rating_key, library_id, kind, title, media) VALUES ('1', 1, 'movie', 'A Film', ?)",
                (json.dumps({"file": "/data/Films/1.mkv"}),))
    assert check_paths(con, SimpleNamespace(media_root=tmp_path)) == {1: True}


async def test_a_renamed_library_bumps_the_item_generation(con):
    class Client:
        title = "Films"

        async def libraries(self):
            return [{"key": "1", "title": self.title, "kind": "movie"}]

    async def no_items(con, client, library_id):
        return None

    client = Client()
    await sync_libraries(con, client, no_items)
    before = settings.generation(con)
    await sync_libraries(con, client, no_items)
    assert settings.generation(con) == before
    client.title = "Cinema"
    await sync_libraries(con, client, no_items)
    assert settings.generation(con) == before + 1
