"""Subtitles in languages other than English: splitting words, choosing a track, the setting and what is reported."""
from __future__ import annotations

import asyncio
import itertools
import json
import random
import threading
import time
import unicodedata

import httpx
import pytest

from plexiac import settings, textnorm
from plexiac.index import locator, maintenance, sqlite_engine, store
from plexiac.index.search import Searcher
from plexiac.index.speller import Speller
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.models import Cue, SubtitleTrack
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


# ---- review fixes ----------------------------------------------------------------------------------------------------

def app_with(config, sync_library):
    from plexiac.web.app import create_app
    from test_crawler_support import FakeClient
    from test_web_api import FakeCrawler, FakeSearcher
    return create_app(config, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]),
                      client_factory=lambda: FakeClient(), sync_library=sync_library)


@pytest.mark.parametrize("busy", ["sync", "rebuild"])
async def test_languages_saved_while_busy_are_applied_by_a_following_sync(cfg, monkeypatch, busy):  # noqa: F811
    seen: list[list[str]] = []
    release, gate = asyncio.Event(), threading.Event()

    async def sync_library(con, client, library_id):
        seen.append(settings.get(con, "subtitle_languages"))
        await release.wait()

    monkeypatch.setattr("plexiac.index.maintenance.rebuild_index", lambda con, **kw: gate.wait(5))
    app = app_with(cfg, sync_library)
    async with app.router.lifespan_context(app):
        from test_pages_admin import add_library as add
        add(app.state.con)
        from test_crawler_support import FakeClient

        class Libraries(FakeClient):
            async def libraries(self):
                return [{"key": "Harbor Films", "title": "Harbor Films", "kind": "movie", "locations": []}]

        app.state.client_factory = Libraries
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers={"origin": "http://test"}) as c:
            await c.post("/status/rebuild" if busy == "rebuild" else "/status/sync")
            for _ in range(20):
                await asyncio.sleep(0.01)
            await c.post("/settings/languages", data={"lang_es": "1"})
            release.set()
            gate.set()
            for task in (app.state.rebuild_task, app.state.sync_task):
                if task is not None:
                    await task
            if app.state.sync_task is not None:
                await app.state.sync_task
    assert seen and seen[-1] == ["es"]


async def test_the_upgrade_puts_titles_with_dropped_letters_right_by_itself(cfg):  # noqa: F811
    from plexiac import db
    con = db.open_database(cfg.db_path)
    engine = SqliteTextIndex(con)
    lib = add_library(con)
    item = add_item(con, lib, "Film")
    index(con, engine, item, say("Søren is here"))
    plain = add_item(con, lib, "Plain")
    index(con, engine, plain, say("Zoë is here"))
    con.execute("UPDATE transcript SET norm = ' sren is here ' WHERE item_id = ?", (item,))    # as the last release left it
    engine.replace(item, " sren is here ")
    con.execute("DELETE FROM meta WHERE key = 'norm_version'")
    stamp = con.execute("SELECT indexed_at FROM item WHERE id = ?", (plain,)).fetchone()[0]
    con.execute("UPDATE item SET indexed_at = 1 WHERE id = ?", (plain,))
    con.commit()
    app = app_with(cfg, None)
    async with app.router.lifespan_context(app):
        if getattr(app.state, "renorm_task", None):
            await app.state.renorm_task
        assert [h.item_id for h in Searcher(con, engine).search("soren", {}).hits] == [item]
        assert con.execute("SELECT indexed_at FROM item WHERE id = ?", (plain,)).fetchone()[0] == 1 and stamp
        assert con.execute("SELECT value FROM meta WHERE key = 'norm_version'").fetchone()
    con.close()


def test_separate_chinese_characters_are_not_a_match(con):
    engine = SqliteTextIndex(con)
    lib = add_library(con)
    index(con, engine, add_item(con, lib, "Film"), say("北方的京城"))
    assert Searcher(con, engine).search("北京", {}).mode == "none"


def test_accented_latin_lines_take_the_fast_path(monkeypatch):
    lines = ["¿Dónde está la niña? Zoë’s café — ½ Straße Søren", "l'été, ça va… «oui»", "don't — 10°C"]
    expected = [" ".join(w for w, _, _ in textnorm.word_spans(textnorm.display_text(x))) for x in lines]
    monkeypatch.setattr(textnorm, "word_spans", lambda text: pytest.fail("slow path"))
    assert [textnorm.norm_text(x) for x in lines] == expected


def test_decomposed_korean_is_the_same_word():
    text = unicodedata.normalize("NFD", "안녕하세요 여러분")
    assert textnorm.norm_text(text) == "안녕하세요 여러분"
    assert [text[a:b] for _, a, b in textnorm.word_spans(text)] == text.split()


def stale(con, engine, item, norm):
    """Leave a title as the last release indexed it."""
    con.execute("UPDATE transcript SET norm = ? WHERE item_id = ?", (norm, item))
    engine.replace(item, norm)
    con.execute("DELETE FROM meta WHERE key = 'norm_version'")


def test_the_upgrade_only_locks_the_database_for_titles_that_differ(con, monkeypatch):
    engine = SqliteTextIndex(con)
    lib = add_library(con)
    for n in range(4):
        index(con, engine, add_item(con, lib, f"Film {n}"), say("Zoë is here"))
    for n in range(2):
        item = add_item(con, lib, f"Old {n}")
        index(con, engine, item, say("Søren is here"))
        stale(con, engine, item, " sren is here ")
    # sleeps between titles happen with no transaction open, so another writer gets in
    turns = []
    monkeypatch.setattr(maintenance, "HOLD_S", 0.0, raising=False)
    monkeypatch.setattr(time, "sleep", lambda s: turns.append((s, con.in_transaction)))
    statements = []
    con.set_trace_callback(statements.append)
    assert maintenance.renormalise(con, engine=engine) == 2
    con.set_trace_callback(None)
    assert statements.count("BEGIN IMMEDIATE") == 4          # two titles, the word list, the version
    assert len(turns) == 2 and all(s >= 0.1 and not held for s, held in turns)


def test_a_stopped_upgrade_still_refreshes_the_word_list_when_it_finishes(con, monkeypatch):
    engine = SqliteTextIndex(con)
    lib = add_library(con)
    first = add_item(con, lib, "First")
    index(con, engine, first, say("Søren is here"))
    index(con, engine, add_item(con, lib, "Second"), say("Zoë is here"))
    stale(con, engine, first, " sren is here ")
    store.refresh_vocab(con, engine)
    # stop once one title is written, however often stop is asked (SQLite asks too, between its own steps): the pass
    # pauses after that title's commit, and the pause is what raises the flag
    stopped = []
    monkeypatch.setattr(maintenance, "STOP_CHECK_STEPS", 1)
    monkeypatch.setattr(maintenance, "HOLD_S", 0.0)
    monkeypatch.setattr(time, "sleep", stopped.append)
    assert maintenance.renormalise(con, engine=engine, stop=lambda: bool(stopped)) == 1
    assert maintenance.renormalise(con, engine=engine) == 0
    terms = {r[0] for r in con.execute("SELECT term FROM vocab")}
    assert "soren" in terms and "sren" not in terms


@pytest.mark.parametrize(("line", "query", "marked"), [
    ("東京の古いバス", "東京 バス", ["東京", "バス"]),
    ("東京の古いバス", "バス、東京", ["東京", "バス"]),
    ("We take the 東京 night bus", "東京 bus", ["東京", "bus"]),
])
def test_separate_japanese_words_are_found_near_each_other(con, line, query, marked):
    engine = SqliteTextIndex(con)
    item = add_item(con, add_library(con), "Film")
    index(con, engine, item, say(line))
    searcher = Searcher(con, engine)
    result = searcher.search(query, {})
    assert result.mode == "near" and [h.item_id for h in result.hits] == [item]
    assert [line[a:b] for a, b in result.hits[0].best.marks] == marked
    assert searcher.lines(query, item)["total"] == 1


@pytest.mark.parametrize("query", ["北京 天气", "北京天气"])
def test_the_characters_of_one_word_stay_together_in_a_near_match(con, query):
    engine = SqliteTextIndex(con)
    index(con, engine, add_item(con, add_library(con), "Film"), say("北方的京城天气"))
    assert Searcher(con, engine).search(query, {}).mode == "none"


def test_near_phrases_agree_between_the_engine_and_the_stored_lines(con, monkeypatch):
    monkeypatch.setattr(sqlite_engine, "READ_BATCH", 0)      # every step that settles candidates runs
    engine = SqliteTextIndex(con)
    lib = add_library(con)
    rng = random.Random(7)
    items = []
    for n in range(300):
        item = add_item(con, lib, f"Film {n}")
        cues = say(*(" ".join(rng.choices("abcx", k=rng.randint(1, 4))) for _ in range(3)))
        cues[-1] = Cue(cues[-1].seq, cues[-1].start_ms + 60_000, cues[-1].end_ms + 60_000, cues[-1].text)
        index(con, engine, item, cues)
        items.append(item)
    for words in (["a b", "c"], ["a b", "b c"], ["a", "b"], ["a b", "b", "c"], ["a b c", "b"]):
        for distance in (0, 1, 3, 8):
            want = {i for i in items if _brute(con, i, words, distance)}
            assert set(engine.match_near(words, distance)[0].tolist()) == want, (words, distance)
            assert {i for i in items if locator.locate_near(con, i, words, distance)[0]} == want, (words, distance)


def _brute(con, item_id, words, distance):
    """FTS5's NEAR rule, tried on every choice of one place per phrase inside each scene."""
    norm = con.execute("SELECT norm FROM transcript WHERE item_id = ?", (item_id,)).fetchone()[0]
    for scene in norm.split("_"):
        tokens = scene.split()
        places = [[(s, len(p)) for p in [w.split()] for s in range(len(tokens)) if tokens[s:s + len(p)] == p]
                  for w in words]
        for chosen in itertools.product(*places):
            last = max(s for s, _ in chosen)
            if all(last - (s + n) <= distance for s, n in chosen):
                return True
    return False


def test_a_variation_selector_does_not_split_a_run(con):
    engine = SqliteTextIndex(con)
    index(con, engine, add_item(con, add_library(con), "Film"), say("葛\U000e0100の城とバス"))
    assert Searcher(con, engine).search("葛\U000e0100城 バス", {}).mode == "none"
