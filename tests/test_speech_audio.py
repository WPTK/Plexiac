"""The audio facts the speech reader needs: which audio stream of a title it would listen to, and that a title with no
English audio is never queued for it."""
from __future__ import annotations

import json

import pytest

from plex_fixtures import CLIENT_ID, TOKEN, FakePlex, aud, media, movie, paged
from plexiac.models import TrackChoice
from plexiac.plex.client import PlexClient, parse_item
from plexiac.plex.sync import sync_library
from plexiac.subtitles.select import NO_ENGLISH_AUDIO, english_audio_index, with_audio

CASES = [
    ("one English stream", [aud(1, "eng")], 1),
    ("two letters", [aud(1, "en")], 1),
    ("a region", [aud(1, "en-GB")], 1),
    ("another language only", [aud(1, "fra")], None),
    ("another language first, English second", [aud(1, "jpn"), aud(2, "eng")], 2),
    ("English before unlabelled", [aud(1, None), aud(2, "eng")], 2),
    ("unlabelled is the last resort", [aud(1, None)], 1),
    ("unlabelled loses only to English, not to another language", [aud(1, "fra"), aud(2, None)], 2),
    ("a commentary is skipped", [aud(1, "eng", title="Director's Commentary"), aud(2, "eng")], 2),
    ("a commentary alone gives nothing", [aud(1, "eng", title="Commentary")], None),
    ("a described-video track is skipped", [aud(1, "eng", displayTitle="English (Audio Description)")], None),
    ("ties keep Plex's order", [aud(3, "eng"), aud(1, "eng")], 3),
    ("no audio", [], None),
    ("a stream with no index", [{"streamType": 2, "languageCode": "eng"}], None),
    ("video and subtitles are not audio", [{"streamType": 1, "index": 0, "languageCode": "eng"}, {"streamType": 3, "index": 2, "languageCode": "eng"}], None),
]


@pytest.mark.parametrize(("label", "streams", "expect"), CASES, ids=[c[0] for c in CASES])
def test_the_english_audio_stream_is_chosen_and_commentary_is_skipped(label, streams, expect):
    assert english_audio_index(streams) == expect


def test_the_item_records_the_audio_stream_in_its_media_facts():
    item = parse_item(movie(1, medias=[media(audio=(aud(1, "jpn"), aud(2, "eng")))]), "1")
    assert item.media["audio_index"] == 2
    assert "audio_index" not in parse_item(movie(1, medias=[media(audio=(aud(1, "fra"),))]), "1").media


def test_a_title_with_a_reader_but_no_audio_it_can_read_gets_no_reader():
    speech = TrackChoice("none", None, "The file has no subtitle tracks.", "speech")
    assert with_audio(speech, 1) is speech
    assert with_audio(speech, None) == TrackChoice("none", None, NO_ENGLISH_AUDIO)
    other = TrackChoice("captions", None, "r", "captions")
    assert with_audio(other, None) is other              # only the speech reader needs audio


def _client(metas):
    fake = FakePlex({"/library/sections/1/all": lambda r: paged(metas)(r)})
    return PlexClient("http://plex.example:32400", TOKEN, CLIENT_ID, transport=fake.transport)


async def test_no_english_audio_means_no_job(con):
    con.execute("INSERT INTO library(id, plex_key, title, kind, locations) VALUES (1, '1', 'Lib', 'movie', '[\"/data/Films\"]')")
    metas = [movie(1, "Spoken", medias=[media(file="/data/Films/a.mkv")]),
             movie(2, "Dubbed", medias=[media(file="/data/Films/b.mkv", audio=(aud(1, "fra"),))]),
             movie(3, "Silent film", medias=[media(file="/data/Films/c.mkv", audio=())])]
    await sync_library(con, _client(metas), 1)
    rows = {r["title"]: r for r in con.execute("SELECT * FROM item")}
    jobs = {r["item_id"]: r["lane"] for r in con.execute("SELECT * FROM job")}
    assert jobs[rows["Spoken"]["id"]] == "speech"
    for title in ("Dubbed", "Silent film"):
        assert rows[title]["id"] not in jobs
        assert rows[title]["sub_state"] == "none"
        assert json.loads(rows[title]["sub_detail"])["reason"] == NO_ENGLISH_AUDIO
