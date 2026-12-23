"""Subtitles in languages other than English: splitting words, choosing a track, the setting and what is reported."""
from __future__ import annotations

import json
import random

import pytest

from plexiac import settings, textnorm
from plexiac.index import store
from plexiac.index.search import Searcher
from plexiac.index.speller import Speller
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.models import SubtitleTrack
from plexiac.plex.sync import sync_library
from plexiac.subtitles.select import choose_track
from test_index_support import add_item, add_library, index, say
from test_pages_admin import cfg  # noqa: F401
from test_pages_admin import site as _site
from test_plex_sync import Remover, setup, with_sub

site = _site        # the page tests' app fixture, under the name pytest looks for


def T(sid, lang="eng", codec="srt", index=3, key=None):
    return SubtitleTrack(sid, codec, lang, None, False, False, key, index, False)


# ---- words -----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("text", "expected"), [
    ("Straße øl Łódź æble cœur ılık", "strasse ol lodz aeble coeur ilik"),
    ("Ёлка и йод, Привет!", "елка и йод привет"),
    ("Καλημέρα σας, ΟΔΟΣ", "καλημερα σασ οδοσ"),
    ("שָׁלוֹם", "שלום"),
    ("أَهْلاً مـــرحبا", "اهلا مرحبا"),
    ("Ｆｕｌｌ ｶﾞｷﾞ", "full ガ ギ"),
    ("我们走吧。OK", "我 们 走 吧 ok"),
    ("안녕하세요 여러분", "안녕하세요 여러분"),
    ("don’t stop ♪ ♪", "dont stop"),
])
def test_words_are_kept_in_every_offered_script(text, expected):
    assert textnorm.norm_text(text) == expected


def test_marked_words_are_the_indexed_words():
    pool = "ab CZ09 '’\"-_.♪…ß øé́ йё ΣςЖשָ ا ـ مـ中文かﾞｶ한 ½™\u200b"
    rng = random.Random(1)
    for _ in range(3000):
        text = "".join(rng.choice(pool) for _ in range(rng.randrange(14)))
        shown = textnorm.display_text(text)
        assert textnorm.norm_text(shown) == " ".join(w for w, _, _ in textnorm.word_spans(shown)), repr(text)


@pytest.mark.parametrize(("line", "query", "marked"), [
    ("Мы не одни в этом доме", "не одни", "не одни"),
    ("¿Dónde está la biblioteca?", "donde esta", "Dónde está"),
    ("我们现在走吧", "现在", "现在"),
])
def test_a_phrase_in_another_language_is_found_and_marked(con, line, query, marked):
    engine = SqliteTextIndex(con)
    item = add_item(con, add_library(con), "Film")
    index(con, engine, item, say(line))
    result = Searcher(con, engine).search(query, {})
    assert result.mode == "exact" and [h.item_id for h in result.hits] == [item]
    a, b = textnorm.find_marks([line], textnorm.words(query))[0][0]
    assert line[a:b] == marked


@pytest.mark.parametrize(("line", "typo", "fixed"), [("Это наша библиотека", "библиотика", "библиотека"),
                                                     ("Vamos a la biblioteca", "bibloteca", "biblioteca")])
def test_a_typo_is_corrected_in_another_alphabet(con, line, typo, fixed):
    engine = SqliteTextIndex(con)
    lib = add_library(con)
    for n in range(2):          # a word in only one title is never offered
        index(con, engine, add_item(con, lib, f"Film {n}"), say(line))
    store.refresh_vocab(con, engine)
    result = Searcher(con, engine).search(typo, {})
    assert (result.mode, result.used_text) == ("corrected", fixed)


def test_a_single_character_is_never_corrected():
    assert Speller([("中", 9), ("文", 9)]).suggest("申") == []


# ---- which track -----------------------------------------------------------------------------------------------------

def test_a_listed_language_is_read():
    choice = choose_track([T("es", "spa")], False, languages=("en", "es"))
    assert (choice.state, choice.track.stream_id) == ("embedded", "es")
    assert choice.reason == "Using the Spanish srt track inside the video file."


def test_the_first_listed_language_wins_and_unlabelled_comes_after_all():
    tracks = [T("u", None), T("es", "es-419"), T("en", "eng")]
    assert choose_track(tracks, False, languages=("en", "es")).track.stream_id == "en"
    assert choose_track(tracks, False, languages=("es",)).track.stream_id == "es"
    assert choose_track(tracks[:1] + tracks[2:], False, languages=("es",)).track.stream_id == "u"


def test_the_reason_names_the_other_languages():
    choice = choose_track([T("fr", "fre"), T("de", "ger"), T("es", "spa")], False)
    assert choice.state == "foreign" and choice.languages == ("fr", "de", "es")
    assert choice.reason == "Subtitles exist only in French, German and Spanish."
    unknown = choose_track([T("th", "tha")], False)
    assert unknown.reason == "Subtitles exist only in other languages." and unknown.languages == ()


def test_the_english_readers_are_not_used_when_english_is_not_wanted():
    assert choose_track([], False, languages=("es",)).reader is None
    assert choose_track([T("p", "eng", "pgs")], False, languages=("es",)).state == "foreign"
    pictures = choose_track([T("p", "spa", "pgs")], False, languages=("es",))
    assert (pictures.state, pictures.reader) == ("bitmap", None)
    assert pictures.reason == "The only Spanish subtitles are images, which cannot be searched yet."


# ---- the setting and the sync ----------------------------------------------------------------------------------------

def test_the_setting_is_a_list_of_known_languages(con):
    assert settings.get(con, "subtitle_languages") == ["en"]
    assert settings.validate("subtitle_languages", ["es", "en", "es"]) == ["en", "es"]
    for bad in ([], ["xx"], [1], "es"):
        with pytest.raises((TypeError, ValueError)):
            settings.validate("subtitle_languages", bad)


async def test_adding_a_language_reads_the_titles_that_have_it_and_leaves_english_ones(con):
    from plex_fixtures import media, movie, sub
    spanish = movie(2, medias=[media(file="/data/Films/2.mkv", subs=(sub(7, key="/library/streams/7", lang="spa"),))])
    client, _ = setup(con, [with_sub(1), spanish])
    await sync_library(con, client, 1, engine=object(), remove=Remover())
    query = "SELECT rating_key, sub_state, sub_fingerprint, sub_detail FROM item ORDER BY rating_key"
    english, other = con.execute(query).fetchall()
    assert other["sub_state"] == "foreign" and json.loads(other["sub_detail"])["languages"] == ["es"]
    settings.set(con, "subtitle_languages", ["en", "es"])
    stats = await sync_library(con, client, 1, engine=object(), remove=Remover())
    assert (stats.changed, stats.unchanged) == (1, 1)
    after = con.execute(query).fetchall()
    assert after[0]["sub_fingerprint"] == english["sub_fingerprint"] and after[1]["sub_state"] == "pending"
    assert con.execute("SELECT count(*) FROM job").fetchone()[0] == 2


# ---- the page --------------------------------------------------------------------------------------------------------

async def test_settings_lists_the_languages_with_how_many_titles_have_each(site):
    con = site.app.state.con
    lib = add_library_row(con)
    add_item(con, lib, "A", sub_state="foreign", sub_detail=json.dumps({"languages": ["es", "fr"]}))
    add_item(con, lib, "B", sub_state="indexed", sub_detail=json.dumps({"track": {"language": "spa"}}))
    html = (await site.get("/settings")).text
    section = html[html.index('id="sec-languages"'):html.index("</section>", html.index('id="sec-languages"'))]
    assert 'name="lang_en" value="1" checked' in section and 'name="lang_es" value="1">' in section
    assert "2 titles" in section and "1 title<" in section


async def test_languages_are_saved_and_a_sync_starts(site):
    con = site.app.state.con
    r = await site.post("/settings/languages", data={"lang_es": "1", "lang_en": "1"})
    assert r.status_code == 303 and settings.get(con, "subtitle_languages") == ["en", "es"]
    assert site.app.state.sync_task is not None
    refused = await site.post("/settings/languages", data={})
    assert "Choose a language." in refused.text and settings.get(con, "subtitle_languages") == ["en", "es"]


def add_library_row(con) -> int:
    from test_pages_admin import add_library as add
    return add(con)


async def test_the_downloader_list_names_the_first_wanted_language(site):
    from plexiac.crawler.coverage import export_chunk
    con = site.app.state.con
    add_item(con, add_library_row(con), "A", sub_state="none",
             media=json.dumps({"file": f"{site.app.state.cfg.media_root.as_posix()}/a.mkv"}))
    settings.set(con, "subtitle_languages", ["fr"])
    rows, _, _ = export_chunk(con, site.app.state.cfg, "none", None, 0)
    assert rows[0][1] == "a.fr.srt"
