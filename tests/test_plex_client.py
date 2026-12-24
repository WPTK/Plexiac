from __future__ import annotations

import httpx
import pytest

from plex_fixtures import CLIENT_ID, TOKEN, FakePlex, container, episode, media, movie, paged, show, sub
from plexiac.plex.client import PlexClient, PlexError


def client(routes: dict) -> tuple[PlexClient, FakePlex]:
    fake = FakePlex(routes)
    return PlexClient("http://plex.example:32400/", TOKEN, CLIENT_ID, transport=fake.transport), fake


async def collect(aiter) -> list:
    return [x async for x in aiter]


async def test_every_request_carries_the_identifying_headers():
    c, fake = client({"/": {"MediaContainer": {"machineIdentifier": "abc", "version": "1.2.3"}}})
    ident = await c.identity()
    assert ident["machine_id"] == "abc" and ident["version"] == "1.2.3"
    h = fake.requests[0].headers
    assert h["x-plex-token"] == TOKEN and h["x-plex-client-identifier"] == CLIENT_ID
    assert h["x-plex-product"] == "Plexiac" and h["accept"] == "application/json"


async def test_libraries_lists_video_libraries_only():
    c, _ = client({"/library/sections": {"MediaContainer": {"Directory": [
        {"key": "1", "type": "movie", "title": "Films", "Location": [{"path": "/data/Films"}]},
        {"key": "2", "type": "show", "title": "Shows", "Location": [{"path": "/data/Shows"}, {"path": "D:\\Shows"}]},
        {"key": "3", "type": "artist", "title": "Music", "Location": [{"path": "/data/Music"}]}]}}})
    libs = await c.libraries()
    assert [lib["key"] for lib in libs] == ["1", "2"]
    assert libs[1] == {"key": "2", "title": "Shows", "kind": "show", "locations": ["/data/Shows", "D:\\Shows"]}


async def test_items_pages_through_the_whole_library():
    metas = [movie(i, f"Film {i}") for i in range(1, 8)]
    c, fake = client({"/library/sections/1/all": paged(metas)})
    items = await collect(c.items("1", "movie", page_size=3))
    assert [i.rating_key for i in items] == [str(i) for i in range(1, 8)]
    starts = [r.url.params["X-Plex-Container-Start"] for r in fake.requests]
    assert starts == ["0", "3", "6"]
    assert all(r.url.params["type"] == "1" for r in fake.requests)


async def test_items_stops_on_an_empty_library():
    c, fake = client({"/library/sections/1/all": paged([])})
    assert await collect(c.items("1", "movie")) == []
    assert len(fake.requests) == 1


async def test_movie_fields_and_tags():
    c, _ = client({"/library/sections/1/all": paged([movie(5, viewCount=2, lastViewedAt=1700000500)])})
    (item,) = await collect(c.items("1", "movie"))
    assert (item.kind, item.title, item.year, item.library_key) == ("movie", "A Film", 2001, "1")
    assert item.genres == ["Drama"] and item.actors == ["Ann Actor"] and item.directors == ["Dee Director"]
    assert item.collections == ["Example Collection"] and item.studio == "Example Pictures"
    assert item.watched and item.last_viewed_at == 1700000500
    assert item.file == "/data/Films/A Film (2001)/a.mkv" and item.file_size == 1000
    assert item.media["video_codec"] == "h264" and item.media["container"] == "mkv"


async def test_version_choice_prefers_sdr_then_1080p_then_smallest():
    versions = [
        media(res="4k", size=500, file="/f/uhd-hdr.mkv", hdr="hdr"),
        media(res="1080", size=900, file="/f/hd-hdr.mkv", hdr="hdr"),
        media(res="720", size=100, file="/f/720.mkv"),
        media(res="1080", size=800, file="/f/hd-big.mkv"),
        media(res="1080", size=300, file="/f/hd-small.mkv"),
    ]
    c, _ = client({"/library/sections/1/all": paged([movie(5, medias=versions)])})
    (item,) = await collect(c.items("1", "movie"))
    assert item.file == "/f/hd-small.mkv" and item.hdr == "SDR" and item.resolution == "1080p"


async def test_sdr_720p_beats_hdr_1080p():
    versions = [media(res="1080", size=1, file="/f/hdr.mkv", hdr="hlg"), media(res="720", size=9, file="/f/sd.mkv")]
    c, _ = client({"/library/sections/1/all": paged([movie(5, medias=versions)])})
    (item,) = await collect(c.items("1", "movie"))
    assert item.file == "/f/sd.mkv"


@pytest.mark.parametrize(("flavour", "expected"), [("hdr", "HDR"), ("hlg", "HDR"), ("dv", "Dolby Vision"), (None, "SDR")])
async def test_hdr_detection(flavour, expected):
    c, _ = client({"/library/sections/1/all": paged([movie(5, medias=[media(hdr=flavour)])])})
    (item,) = await collect(c.items("1", "movie"))
    assert item.hdr == expected
    if flavour == "dv":
        assert item.media["dovi_profile"] == 5


async def test_subtitle_streams_become_tracks():
    subs = (sub(11, key="/library/streams/11"), sub(12, index=3, forced=True, title="Signs"),
            sub(13, index=4, hearingImpaired=True, lang="fra"), sub(14, index=5, codec="eia_608"))
    c, _ = client({"/library/sections/1/all": paged([movie(5, medias=[media(subs=subs)])])})
    (item,) = await collect(c.items("1", "movie"))
    external, forced, sdh = item.subtitle_tracks
    assert (external.key, external.external, external.index) == ("/library/streams/11", True, None)
    assert forced.forced and forced.title == "Signs" and not forced.external and forced.key is None
    assert sdh.hearing_impaired and sdh.language == "fra"
    assert item.has_closed_captions            # the eia_608 stream is captions, not a track


async def test_episode_inherits_show_genres_cast_collections_and_studio():
    routes = {"/library/sections/2/all": lambda r: paged([show(10)] if r.url.params["type"] == "2" else [episode(20)])(r)}
    c, fake = client(routes)
    (item,) = await collect(c.items("2", "episode"))
    assert item.genres == ["Comedy", "Satire"]                       # show first, episode added
    assert item.actors == ["Show Star", "Ann Actor", "Guest Star"]   # show cast, then episode cast, no repeats
    assert item.collections == ["Sitcoms"] and item.studio == "Example Network"
    assert (item.show_title, item.season, item.episode, item.year) == ("Example Show", 2, 3, 2000)
    assert {r.url.params["type"] for r in fake.requests} == {"2", "4"}


async def test_items_fetches_detail_when_the_list_has_no_streams():
    listed = movie(5)
    for part in listed["Media"][0]["Part"]:
        del part["Stream"]
    detail = movie(5, medias=[media(subs=(sub(11, key="/library/streams/11"),))], librarySectionID=1)
    c, _ = client({"/library/sections/1/all": paged([listed]), "/library/metadata/5": container([detail])})
    (item,) = await collect(c.items("1", "movie"))
    assert len(item.subtitle_tracks) == 1 and item.library_key == "1"


async def test_item_returns_none_when_plex_has_no_such_item():
    c, _ = client({"/library/metadata/9": container([])})
    assert await c.item("9") is None
    assert await c.item("404") is None          # route missing: HTTP 404


async def test_item_episode_reads_the_show_for_inherited_facts():
    c, _ = client({"/library/metadata/20": container([episode(20, librarySectionID=2)]),
                   "/library/metadata/10": container([show(10)])})
    item = await c.item("20")
    assert item.library_key == "2" and "Comedy" in item.genres and item.studio == "Example Network"


async def test_subtitle_bytes_and_sessions():
    sessions = {"MediaContainer": {"Metadata": [
        {"ratingKey": "5", "Player": {"state": "playing"}, "TranscodeSession": {"videoDecision": "transcode"}},
        {"ratingKey": "6", "Player": {"state": "paused"}}]}}
    c, _ = client({"/library/streams/11": lambda r: httpx.Response(200, content=b"1\n00:00:01,000 --> 00:00:02,000\nHi\n"),
                   "/status/sessions": sessions})
    assert (await c.subtitle_bytes("/library/streams/11")).startswith(b"1\n")
    assert await c.sessions() == [
        {"rating_key": "5", "state": "playing", "transcode": True, "video_decision": "transcode"},
        {"rating_key": "6", "state": "paused", "transcode": False, "video_decision": "directplay"}]


async def test_token_never_appears_in_error_messages():
    c, _ = client({"/library/sections": lambda r: httpx.Response(401, text=f"bad {TOKEN}")})
    with pytest.raises(PlexError) as err:
        await c.libraries()
    assert TOKEN not in str(err.value) and TOKEN not in repr(err.value) and err.value.__cause__ is None
    assert "401" in str(err.value)


async def test_connection_failure_message_has_no_token():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url} with {TOKEN}")
    c = PlexClient("http://plex.example:32400", TOKEN, CLIENT_ID, transport=httpx.MockTransport(boom))
    with pytest.raises(PlexError) as err:
        await c.identity()
    assert TOKEN not in str(err.value) and "ConnectError" in str(err.value)


async def test_token_not_in_logs(caplog):
    caplog.set_level("DEBUG")
    c, _ = client({"/": {"MediaContainer": {}}})
    await c.identity()
    assert TOKEN not in caplog.text


async def test_titles_listed_without_streams_are_asked_for_many_at_a_time():
    listed, full = [], []
    for n in range(1000, 1250):
        full.append(episode(n))
        listed.append({**episode(n), "Media": [media(file=f"/f/{n}.mkv")]})
        for part in listed[-1]["Media"][0]["Part"]:
            part.pop("Stream", None)
    parent = str(full[0]["grandparentRatingKey"])
    by_key = {str(m["ratingKey"]): m for m in [*full, show(int(parent))]}

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        asked.append(path)
        if path.startswith("/library/metadata/"):
            metas = [by_key[k] for k in path.rsplit("/", 1)[1].split(",") if k != "1007"]      # one was just removed
        else:
            rows = [show(int(parent))] if request.url.params["type"] == "2" else listed
            start = int(request.url.params["X-Plex-Container-Start"])
            metas = rows[start:start + int(request.url.params["X-Plex-Container-Size"])]
            return httpx.Response(200, json={"MediaContainer": {"totalSize": len(rows), "Metadata": metas}})
        return httpx.Response(200, json={"MediaContainer": {"Metadata": metas}})
    asked: list[str] = []
    c = PlexClient("http://plex.example:32400/", TOKEN, CLIENT_ID, transport=httpx.MockTransport(answer))
    items = await collect(c.items("2", "episode"))
    assert [i.rating_key for i in items] == [str(n) for n in range(1000, 1250)]
    assert all(i.media.get("video_codec") for i in items) and items[0].library_key == "2"
    assert "Comedy" in items[0].genres
    assert len([p for p in asked if p.startswith("/library/metadata/")]) == 4      # three batches and one for the show
