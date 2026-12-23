"""Start, results, the Filter sheet, Random and the old scene address through the ASGI client, over a small real index
(invented titles, no network). The history rules of the results page are here too."""
from __future__ import annotations

import dataclasses
import re
import sys
from pathlib import Path

import httpx
import pytest

from plexiac import db, models, settings
from plexiac.config import Config
from plexiac.crawler.sync_all import sync_libraries
from plexiac.crawler.worker import Crawler, Deps, open_connection
from plexiac.plex import connection
from plexiac.plex.client import PlexClient
from plexiac.plex.sync import sync_library
from plexiac.web import pages_search
from plexiac.web.app import create_app
from plexiac.web.pages_search import offset_words, segments, timecode
from test_integration_m1 import FakeServer, settle_search, until_idle

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from gate import real_media as gate_real_media


@pytest.fixture
async def site(tmp_path):
    cfg = Config(tmp_path, tmp_path, "127.0.0.1", 0)
    server = FakeServer()
    make_client = lambda: PlexClient("http://plex.test", "token", "client", transport=httpx.MockTransport(server))  # noqa: E731
    con = db.open_database(cfg.db_path)
    connection.save(con, "http://plex.test", "token", {})
    settings.set(con, "index_refresh_s", 0)
    await sync_libraries(con, make_client(), sync_library)
    con.close()
    crawler = Crawler(cfg, lambda: open_connection(cfg), make_client, deps=Deps.default(), tick_s=0.02)
    app = create_app(cfg, crawler=crawler, client_factory=make_client)
    async with app.router.lifespan_context(app):
        await until_idle(crawler)
        app.state.con.execute("UPDATE library SET path_ok = 1")
        app.state.con.commit()
        await settle_search(app)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            client.app = app
            yield client


HX = {"HX-Request": "true"}
MORE = {**HX, "HX-Target": "more"}          # what htmx sends for the "Show more" link (hx-target="#more")
RESULTS = {**HX, "HX-Target": "results"}    # the warming poll, "Try again" and the search field
SETTLED = {**RESULTS, "Plexiac-Entry": "settled"}   # the current history entry is a search the person settled on
OPEN = {**RESULTS, "Plexiac-Entry": "open"}         # the current entry was made by typing and is still being edited
ENTER = {"Plexiac-Submit": "1"}
SHIPS = "/search?q=ships"
ROBOT = "never trust a robot"


def check_page(html: str) -> None:
    assert len(re.findall(r"<h1[ >]", html)) == 1
    assert "<main " in html
    assert not re.search(r"\sstyle=", html)
    assert not re.search(r"\son[a-z]+=", html)


def check_labels(html: str) -> None:
    for tag in re.findall(r"<input\b[^>]*>", html):
        if re.search(r'type="(hidden|checkbox|radio|submit)"', tag):
            continue
        ident = re.search(r'\bid="([^"]+)"', tag)
        assert "aria-label=" in tag or (ident and f'for="{ident.group(1)}"' in html) or "<label" in html, tag


def cells(html: str) -> list[tuple[int, int]]:
    """(item, time in ms) of every cell of the wall, in order."""
    return [(int(i), int(t)) for i, t in re.findall(r'<a class="go" href="/edit/(\d+)\?t=(\d+)"', html)]


def visible(html: str) -> str:
    return re.sub(r"<noscript>.*?</noscript>", "", html, flags=re.S)


def words(html: str) -> list[str]:
    """The words of a page that people read: no tags, no script, no hidden text."""
    text = re.sub(r"<(script|noscript|svg)\b.*?</\1>", " ", html, flags=re.S)
    text = re.sub(r'<[^>]*class="[^"]*\bvh\b[^"]*"[^>]*>.*?</[a-z0-9]+>', " ", text, flags=re.S)
    return re.sub(r"<[^>]+>", " ", text).split()


def _where(response):
    """("push" | "replace", address) from the history header the server chose, or ("none", "")."""
    for header, how in (("hx-push-url", "push"), ("hx-replace-url", "replace")):
        if header in response.headers:
            assert ("hx-replace-url" if how == "push" else "hx-push-url") not in response.headers
            return how, response.headers[header]
    return "none", ""


def test_helpers():
    assert timecode(61000) == "1:01" and timecode(3723000) == "1:02:03" and timecode(None) == "0:00"
    assert segments("don't know", [(0, 5)]) == [("don't", True), (" know", False)]
    assert segments("a\U0001f600 b", [(4, 5)]) == [("a\U0001f600 ", False), ("b", True)]      # UTF-16 offsets: the emoji is 2 units
    assert segments("plain", []) == [("plain", False)]


def test_offset_words():
    assert [offset_words(n) for n in (0, None, 300, -100, 1000, -1500, 2250)] == [
        "No adjustment", "No adjustment", "Subtitles shown 300 ms later", "Subtitles shown 100 ms earlier",
        "Subtitles shown 1 s later", "Subtitles shown 1.5 s earlier", "Subtitles shown 2.25 s later"]


# ---- Start --------------------------------------------------------------------------------------------------------

async def test_start_is_the_name_one_box_random_and_a_foot_row(site):
    for path in ("/", "/search"):
        r = await site.get(path)
        assert r.status_code == 200 and "<!doctype html>" in r.text.lower()
        check_page(r.text)
        check_labels(r.text)
        assert r.text.count('type="search"') == 1 and 'role="search"' in r.text
        assert 'href="/random"' in r.text and ">Random<" in r.text
        assert 'href="/saved"' in r.text and 'href="/settings"' in r.text
        assert "<img" not in r.text and 'class="hit"' not in r.text and "Filter" not in r.text
        assert len(words(r.text)) <= 30, words(r.text)


async def test_start_names_the_reading_progress_while_titles_wait(site):
    con = site.app.state.con
    assert "Still reading subtitles" not in (await site.get("/")).text            # finished jobs are not waiting
    library = con.execute("SELECT library_id FROM item LIMIT 1").fetchone()[0]
    site.app.state.crawler.pause()
    con.execute("UPDATE job SET state = 'pending' WHERE item_id IN (SELECT id FROM item WHERE library_id = ?)", (library,))
    con.execute("UPDATE library SET enabled = 0 WHERE id = ?", (library,))
    con.commit()
    assert "Still reading subtitles" not in (await site.get("/")).text           # a library switched off does not count
    con.execute("UPDATE library SET enabled = 1 WHERE id = ?", (library,))
    con.commit()
    html = (await site.get("/")).text
    assert re.search(r'<a class="note" href="/status">Still reading subtitles: [\d,]+ of [\d,]+ titles</a>', html)
    assert len(words(html)) <= 30
    numbers = gate_real_media.NOTICE_NUMBERS.search(html)       # the real-media gate reads this very line
    assert numbers and int(numbers.group(2).replace(",", "")) >= int(numbers.group(1).replace(",", ""))


async def test_a_title_waiting_for_a_switched_off_reader_does_not_make_a_finished_library_look_unfinished(site, monkeypatch):
    from plexiac import settings
    from plexiac.crawler import readers
    con = site.app.state.con
    assert "Still reading subtitles" not in (await site.get("/")).text
    item = con.execute("SELECT id FROM item LIMIT 1").fetchone()[0]
    con.execute("UPDATE job SET lane = 'speech', state = 'pending' WHERE item_id = ?", (item,))
    con.commit()
    assert "Still reading subtitles" not in (await site.get("/")).text            # the reader is off: the job waits
    monkeypatch.setitem(readers.READERS, "speech", readers.read_embedded)
    settings.set(con, "read_speech", True)
    con.commit()
    assert "Still reading subtitles" in (await site.get("/")).text                # switched on, it is work to do


async def test_start_names_the_reading_progress_when_nothing_is_read_yet(site):
    con = site.app.state.con
    site.app.state.crawler.pause()
    con.execute("UPDATE item SET indexed_at = NULL")
    con.execute("UPDATE job SET state = 'pending'")
    con.commit()
    html = (await site.get("/")).text
    shown = re.search(r'<a class="note" href="/status">Still reading subtitles: 0 of ([\d,]+) titles</a>', html)
    assert shown and int(shown.group(1).replace(",", "")) > 0
    numbers = gate_real_media.NOTICE_NUMBERS.search(html)
    assert numbers and numbers.group(1) == "0"


async def test_not_connected_goes_to_setup(site):
    connection.clear(site.app.state.con)
    r = await site.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/setup"


# ---- results ------------------------------------------------------------------------------------------------------

async def test_full_page_and_fragment(site):
    full = await site.get("/search", params={"q": "ships"})
    assert full.status_code == 200 and "<!doctype html>" in full.text.lower()
    check_page(full.text)
    check_labels(full.text)
    assert 'id="search-form"' in full.text and 'role="search"' in full.text and "data-search-input" in full.text
    assert 'id="filter-open"' in full.text and ">Filter<" in full.text and 'href="/random"' in full.text
    frag = await site.get("/search", params={"q": "ships"}, headers=HX)
    assert frag.status_code == 200 and "<html" not in frag.text and 'class="hit"' in frag.text
    assert frag.headers["vary"] == "HX-Request"
    assert frag.headers["hx-push-url"].endswith("/search?q=ships")


async def test_a_cell_opens_the_editor_at_the_middle_of_its_line(site):
    html = (await site.get("/search", params={"q": ROBOT}, headers=HX)).text
    assert "<mark>Never trust a robot</mark>" in html or "<mark>never trust a robot</mark>" in html.lower()
    found = cells(html)
    assert len(found) == 2 and found[0][0] != found[1][0]
    assert 'data-src="/api/frame?item=' in html and "/make/" not in html and "/scene/" not in html
    assert "S1 E2" in html and "Rust Never Sleeps" not in html          # the show, then season and episode
    con = site.app.state.con
    for item, t in found:
        row = con.execute("SELECT start_ms, end_ms FROM cue WHERE item_id = ? AND text LIKE '%robot%' ORDER BY seq", (item,)).fetchone()
        assert row["start_ms"] <= t <= row["end_ms"]


async def test_a_result_link_opens_the_editor_page(site):
    html = (await site.get("/search", params={"q": ROBOT}, headers=HX)).text
    links = re.findall(r'<a class="go" href="(/edit/\d+\?t=\d+)"', html)
    assert links
    for link in links:
        page = await site.get(link)
        assert page.status_code == 200 and "<!doctype html>" in page.text.lower(), link


async def test_a_title_with_more_matching_lines_has_an_n_lines_link_to_that_title(site):
    html = (await site.get("/search", params={"q": ROBOT}, headers=HX)).text
    links = re.findall(r'<a class="lk" href="([^"]+)" aria-label="[^"]+">(\d+) lines</a>', html)
    assert len(links) == 1                                  # one episode says it three times, the other once
    href, n = links[0]
    assert n == "3" and href.startswith("/search?") and "q=never+trust+a+robot" in href and re.search(r"item=\d+", href)


async def test_an_n_lines_link_from_a_looser_search_keeps_the_stem_so_its_lines_are_found(site):
    stem = "never trust a rob"                      # nothing as typed; the page falls back to a stem search
    html = (await site.get("/search", params={"q": stem})).text
    href = re.search(r'<a class="lk" href="([^"]+)" aria-label="[^"]+">3 lines</a>', html).group(1).replace("&amp;", "&")
    assert "prefix=1" in href
    assert len(cells((await site.get(href)).text)) == 3
    typed = (await site.get("/search", params={"q": stem, "prefix": "1"})).text
    assert "prefix=1" in re.search(r'<a class="lk" href="([^"]+)" aria-label="[^"]+">3 lines</a>', typed).group(1)


async def test_an_n_lines_link_keeps_exact_when_the_search_was_exact_without_quotes(site):
    html = (await site.get("/search", params={"q": ROBOT, "exact": "1"})).text
    href = re.search(r'<a class="lk" href="([^"]+)" aria-label="[^"]+">3 lines</a>', html).group(1).replace("&amp;", "&")
    assert "exact=1" in href and len(cells((await site.get(href)).text)) == 3


async def test_lines_view_lists_every_line_of_one_title_with_the_title_as_a_chip(site):
    first = (await site.get("/search", params={"q": ROBOT}, headers=HX)).text
    href = re.search(r'<a class="lk" href="([^"]+)"', first).group(1).replace("&amp;", "&")
    item = int(re.search(r"item=(\d+)", href).group(1))
    page = await site.get(href)
    assert page.status_code == 200
    check_page(page.text)
    found = cells(page.text)
    assert [i for i, _ in found] == [item] * 3 and len({t for _, t in found}) == 3
    assert page.text.count("<mark>") >= 3 and "0:05" in page.text
    chip = re.search(r'<a class="chip" href="([^"]+)">([^<]*)', page.text)
    assert chip and "S1 E2" in chip.group(2) and "item=" not in chip.group(1) and "q=never+trust+a+robot" in chip.group(1)
    assert "lines</a>" not in page.text                                  # no "N lines" link inside a title's own lines
    frag = await site.get(href, headers=HX)
    assert cells(frag.text) == found and frag.headers["hx-push-url"].endswith(href.replace("&", "&"))
    assert (await site.get("/search", params={"q": ROBOT, "item": "99999"})).status_code == 200


async def test_the_lines_of_a_title_page_like_results(site, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 2)
    first = (await site.get("/search", params={"q": ROBOT})).text
    href = re.search(r'<a class="lk" href="([^"]+)"', first).group(1).replace("&amp;", "&")
    one = await site.get(href)
    assert len(cells(one.text)) == 2 and "2 of 3" in one.text and "Show more" in one.text
    more = await site.get(href + "&page=2", headers=MORE)
    assert len(cells(more.text)) == 1 and "Show more" not in more.text
    both = await site.get(href + "&page=2")
    assert len(cells(both.text)) == 3


async def test_user_text_is_escaped(site):
    html = (await site.get("/search", params={"q": "<script>alert(1)</script>"}, headers=HX)).text
    assert "<script>alert(1)</script>" not in html
    full = (await site.get("/search", params={"q": '"><b>x</b>'})).text
    assert "<b>x</b>" not in full and "&lt;b&gt;x&lt;/b&gt;" in full


async def test_a_corrected_search_has_one_short_line_with_a_link_to_the_exact_words(site):
    for headers in ({}, HX):
        html = (await site.get("/search", params={"q": "harbr"}, headers=headers)).text
        assert "Results for &ldquo;harbor&rdquo;" in html or "Results for \u201charbor\u201d" in html
        link = re.search(r'<a href="([^"]+)">Search for', html).group(1)
        assert "q=%22harbr%22" in link and "exact" not in link
        assert html.count('class="note aside"') == 1 and "Nothing for" not in html
    typing = (await site.get("/search", params={"q": "harbr", "prefix": "1"}, headers=HX)).text
    assert "harbor" in typing and "Nothing for" not in typing
    still_typing = (await site.get("/search", params={"q": "harb", "prefix": "1"}, headers=HX)).text
    assert "Results for" not in still_typing and "Nothing for" not in still_typing      # a stem is left alone


async def test_quotation_marks_mean_exact(site):
    for q, extra in (('"harbr"', {}), ("harbr", {"exact": "1"})):
        html = (await site.get("/search", params={"q": q, **extra}, headers=HX)).text
        assert "Nothing for" in html and "Results for" not in html
        # the looser search still has something: the wall is shown under the one line
        assert cells(html) and html.count("Nothing for") == 1


async def test_near_matches_say_nothing_extra(site):
    html = (await site.get("/search", params={"q": "look ships"}, headers=HX)).text
    assert cells(html) and "close together" not in html and 'class="note' not in html


async def test_a_long_search_is_cut_without_a_notice(site):
    html = (await site.get("/search", params={"q": "ships " * 40}, headers=HX)).text
    assert "cut short" not in html and 'class="alert' not in html


async def test_nothing_found_is_one_plain_line_then_random(site):
    for headers in (RESULTS, {}):
        html = (await site.get("/search", params={"q": "qqqqzzzz"}, headers=headers)).text
        shown = visible(html)
        assert shown.count("Nothing for") == 1 and "&ldquo;qqqqzzzz&rdquo;" in shown
        assert 'href="/random"' in shown and "Try fewer words" not in shown
        assert "<img" not in shown.split('<div class="empty">')[1]
    assert "Still reading subtitles" not in html


async def test_nothing_found_names_the_reading_progress_as_a_link_to_status(site):
    con = site.app.state.con
    site.app.state.crawler.pause()
    con.execute("UPDATE job SET state = 'pending' WHERE rowid IN (SELECT rowid FROM job LIMIT 1)")
    con.commit()
    html = (await site.get("/search", params={"q": "qqqqzzzz"}, headers=HX)).text
    assert re.search(r'<a class="note" href="/status">Still reading subtitles: [\d,]+ of [\d,]+ titles</a>', html)


async def test_looser_results_name_the_reading_progress_under_the_nothing_line(site):
    con = site.app.state.con
    site.app.state.crawler.pause()
    for headers in (HX, {}):
        con.execute("UPDATE job SET state = 'pending' WHERE rowid IN (SELECT rowid FROM job LIMIT 1)")   # a tick in flight may finish one
        con.commit()
        html = (await site.get("/search", params={"q": '"harbr"'}, headers=headers)).text
        assert cells(html) and html.count("Nothing for") == 1
        assert re.search(r'Nothing for[^<]*</p>\s*<a class="note" href="/status">Still reading subtitles: [\d,]+ of [\d,]+ titles</a>\s*<div class="wall"', html)
    con.execute("UPDATE job SET state = 'done'")
    con.commit()
    assert "Still reading subtitles" not in (await site.get("/search", params={"q": '"harbr"'}, headers=HX)).text


async def test_a_later_page_of_a_search_with_no_exact_hits_does_not_run_the_looser_search(site, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 1)
    first = await site.get("/search", params={"q": '"harbr"'}, headers=HX)
    assert len(cells(first.text)) == 1 and "Nothing for" in first.text and "Show more" in first.text
    later = await site.get("/search", params={"q": '"harbr"', "page": "2"}, headers=MORE)
    assert later.status_code == 200 and cells(later.text) == [] and "Show more" not in later.text


async def test_a_suggestion_is_one_short_line_that_keeps_filters(site):
    searcher = site.app.state.searcher
    real = searcher.search
    searcher.search = lambda *a, **k: dataclasses.replace(real(*a, **k), suggestion={
        "text": "harbor <b>", "changes": [], "total_items": 60})
    html = (await site.get("/search", params=[("q", "ships"), ("f.kind", "episode")], headers=HX)).text
    assert 'Did you mean <a href="' in html and "harbor &lt;b&gt;</a>?" in html and html.count("Did you mean") == 1
    link = re.search(r'Did you mean <a href="([^"]+)"', html).group(1)
    assert "q=harbor+%3Cb%3E" in link and "f.kind=episode" in link and "exact" not in link
    assert 'id="suggestion" data-announce' in html


async def test_a_suggestion_leads_the_empty_state_and_works_without_script(site):
    searcher = site.app.state.searcher
    real = searcher.search
    searcher.search = lambda *a, **k: dataclasses.replace(real(*a, **k), suggestion={"text": "harbor", "changes": [], "total_items": 1})
    plain = (await site.get("/search", params={"q": "zzzzqq"})).text
    assert 'Did you mean <a href="' in plain and plain.index("Did you mean") < plain.index("Nothing for")


async def test_the_states_that_exist_keep_one_short_line(site):
    app = site.app
    app.state.search_ready.clear()
    warming = (await site.get("/search", params={"q": "ships"}, headers=RESULTS)).text
    assert 'hx-trigger="load delay:2s"' in warming and "Starting the search" in warming
    app.state.search_ready.set()
    con = app.state.con
    con.execute("UPDATE library SET enabled = 0")
    con.commit()
    empty = (await site.get("/search", params={"q": "ships"}, headers=RESULTS)).text
    assert 'href="/status"' in empty and "Nothing searchable yet" in empty and "<img" not in empty
    con.execute("UPDATE library SET enabled = 1")
    con.commit()
    bad = (await site.get("/search", params=[("q", "ships"), ("f.nonsense", "x")], headers=RESULTS)).text
    assert 'role="alert"' in bad and "not something results can be filtered by" in bad and "Try again" in bad


# ---- filters, chips and the Filter sheet --------------------------------------------------------------------------

async def test_a_kind_filter_shows_as_a_chip_that_removes_it(site):
    html = (await site.get("/search", params=[("q", "ships"), ("f.kind", "movie")])).text
    assert "Lost Ships" in html and "Pilot Voyage" not in html and "Example Show" not in html
    chip = re.search(r'<a class="chip" href="([^"]+)">Films ', html)
    assert chip and chip.group(1) == "/search?q=ships"
    assert 'name="f.kind" value="movie"' in html                  # typing keeps the filter
    assert re.search(r'<a class="btn" id="filter-open" href="/search/filter\?q=ships&amp;f.kind=movie"', html)


async def test_the_title_filter_lists_films_and_shows_alike(site):
    html = (await site.get("/search", params=[("q", "ships"), ("f.title", "Lost Ships (2001)")])).text
    assert len(cells(html)) == 1 and "Lost Ships" in html and "Example Show" not in html
    assert re.search(r'<a class="chip" href="/search\?q=ships">Lost Ships \(2001\) ', html)
    both = (await site.get("/search", params=[("q", "ships"), ("f.title", "Example Show"), ("f.title", "Lost Ships (2001)")],
                           headers=HX)).text
    assert len(cells(both)) == 3 and "Lost Ships" in both


async def test_every_other_filter_parameter_is_still_accepted(site):
    r = await site.get("/search", params=[("q", "ships"), ("f.library", "Example Films")])
    assert "Lost Ships" in r.text and "Pilot Voyage" not in r.text
    assert re.search(r'<a class="chip" href="/search\?q=ships">Example Films ', r.text)
    bad = await site.get("/search", params=[("q", "ships"), ("f.nonsense", "x")])
    assert bad.status_code == 200 and "not something results can be filtered by" in bad.text


async def test_the_filter_sheet_lists_titles_with_their_lines_and_a_total(site):
    r = await site.get("/search/filter", params={"q": "ships", "fragment": "1"})
    assert r.status_code == 200 and "<html" not in r.text
    html = r.text
    assert html.count('name="f.kind"') == 3 and ">Films<" in html and ">Shows<" in html and ">All<" in html
    rows = re.findall(r'<li data-kind="(\w+)" data-lines="(\d+)" data-name="([^"]*)"', html)
    names = {n: (k, int(c)) for k, c, n in rows}
    assert names["example show"] == ("episode", 3) and names["lost ships (2001)"] == ("movie", 1)
    totals = {k: int(v) for k, v in re.findall(r'data-totals-(\w+)="(\d+)"', html)}
    assert totals["all"] == sum(c for _, c in names.values()) and totals["all"] == totals["movie"] + totals["episode"]
    assert re.search(rf'data-show>Show {totals["all"]} lines<', html)
    assert ">Clear<" in html and 'data-unit="lines"' in html and html.count("hidden") >= 1


async def test_the_filter_sheet_follows_the_choices_in_the_address(site):
    html = (await site.get("/search/filter", params=[("q", "ships"), ("f.kind", "movie"), ("f.title", "Lost Ships (2001)"),
                                                     ("fragment", "1")])).text
    assert re.search(r'name="f.kind" value="movie" form="filter-form" checked', html)
    assert re.search(r'value="Lost Ships \(2001\)" form="filter-form" checked', html)
    assert re.search(r'<li data-kind="episode"[^>]* hidden>', html)           # the other kind is not offered
    one = re.search(r'<li data-kind="movie" data-lines="(\d+)"', html).group(1)
    assert f">Show {one} line" in html


async def test_the_filter_page_works_without_script(site):
    r = await site.get("/search/filter", params={"q": "ships"})
    assert r.status_code == 200 and "<!doctype html>" in r.text.lower()
    check_page(r.text)
    assert '<form id="filter-form" method="get" action="/search" hidden>' in r.text
    assert 'name="q" value="ships"' in r.text and 'type="submit" form="filter-form"' in r.text
    assert 'href="/search?q=ships"' in r.text                                  # the back arrow


async def test_the_filter_sheet_says_when_its_list_is_cut_and_when_it_failed(site, monkeypatch):
    from plexiac.index import search as index_search
    full = (await site.get("/search/filter", params={"q": "the", "fragment": "1"})).text
    assert "titles with the most lines" not in full and "Could not list" not in full
    monkeypatch.setattr(index_search, "TITLE_LIST_MAX", 1)
    cut = (await site.get("/search/filter", params={"q": "the", "fragment": "1"})).text
    assert "Only the 1 titles with the most lines are listed." in cut and cut.count("<li ") == 1
    monkeypatch.undo()

    def boom(*a, **k):
        raise RuntimeError("no")
    monkeypatch.setattr(site.app.state.searcher, "title_counts", boom)
    failed = (await site.get("/search/filter", params={"q": "the", "fragment": "1"})).text
    assert "Could not list the titles." in failed


async def test_the_filter_number_counts_a_chosen_title_that_ranks_below_the_cut(site, monkeypatch):
    from plexiac.index import search as index_search
    listed = (await site.get("/search/filter", params={"q": "the", "fragment": "1"})).text
    rows = re.findall(r'data-lines="(\d+)" data-name="([^"]+)"', listed)
    assert len(rows) >= 2
    last_lines, last_name = rows[-1]
    value = re.search(r'name="f\.title" value="([^"]+)"[^>]*> <span dir="auto">' + re.escape(last_name), listed, re.I).group(1)
    monkeypatch.setattr(index_search, "TITLE_LIST_MAX", 1)
    cut = (await site.get("/search/filter", params=[("q", "the"), ("f.title", value), ("fragment", "1")])).text
    assert cut.count("<li ") == 1 and f"Show {int(last_lines):,} " in cut, (last_lines, cut[-300:])


async def test_every_n_lines_link_says_which_title_it_is_for(site):
    html = (await site.get("/search", params={"q": ROBOT}, headers=HX)).text
    label = re.search(r'<span class="ttl" dir="auto">([^<]+)</span>(?:<span[^>]*>[^<]*</span>)?<a class="lk"', html).group(1)
    assert f'aria-label="3 lines in {label}"' in html and ">3 lines</a>" in html


async def test_search_output_carries_no_title_facet_but_the_title_filter_still_narrows(site):
    plain = (await site.get("/api/search", params={"q": "ships"})).json()
    shows = (await site.get("/search/filter", params={"q": "ships", "fragment": "1"})).text
    value = re.search(r'name="f\.title" value="([^"]+)"', shows).group(1)
    narrowed = (await site.get("/api/search", params=[("q", "ships"), ("f.title", value)])).json()
    assert "title" not in plain["facets"] and "title" not in narrowed["facets"]
    assert set(plain["facets"]) == set(models.FACETS) - {"title"}
    assert 0 < narrowed["total_items"] <= plain["total_items"]


async def test_titles_with_no_line_count_are_counted_as_titles(site):
    html = (await site.get("/search/filter", params={"q": "look ships", "fragment": "1"})).text
    assert 'data-unit="titles"' in html and re.search(r">Show \d+ titles?<", html)


async def test_the_filter_sheet_html_is_hostile_safe(site):
    html = (await site.get("/search/filter", params={"q": "<b>x</b>", "fragment": "1"})).text
    assert "<b>x</b>" not in html


# ---- Random and the old scene address ------------------------------------------------------------------------------

async def test_random_goes_to_a_line_of_a_searchable_title(site):
    con = site.app.state.con
    seen = set()
    for _ in range(12):
        r = await site.get("/random", follow_redirects=False)
        assert r.status_code == 302 and r.headers["cache-control"] == "no-store"
        item, t = re.fullmatch(r"/edit/(\d+)\?t=(\d+)", r.headers["location"]).groups()
        seen.add(item)
        row = con.execute("SELECT i.n_cues, i.gone, i.indexed_at FROM item i WHERE i.id = ?", (item,)).fetchone()
        assert row["n_cues"] > 0 and not row["gone"] and row["indexed_at"] is not None
        assert con.execute("SELECT 1 FROM cue WHERE item_id = ? AND start_ms <= ? AND end_ms >= ?", (item, t, t)).fetchone()
    assert len(seen) > 1


async def test_random_never_scans_the_lines_or_the_title_table(site, monkeypatch):
    statements: list[str] = []
    readers = site.app.state.readers
    real_get = readers.get

    def traced():                       # the handler reads on a worker thread, so trace the connection it is given
        con = real_get()
        con.set_trace_callback(statements.append)
        return con
    monkeypatch.setattr(readers, "get", traced)
    for _ in range(3):
        await site.get("/random", follow_redirects=False)
    monkeypatch.undo()
    con = real_get()
    con.set_trace_callback(None)
    assert statements
    for sql in {s for s in statements if re.match(r"\s*SELECT", s, re.I)}:
        if "?" in sql or "%" in sql:
            continue
        plan = " ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql).fetchall())
        assert not re.search(r"SCAN (cue|item)(?! USING)", plan), (sql, plan)


async def test_random_with_nothing_searchable_goes_to_start(site):
    con = site.app.state.con
    con.execute("UPDATE library SET enabled = 0")
    con.commit()
    r = await site.get("/random", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/" and r.headers["cache-control"] == "no-store"


async def test_the_old_scene_address_moves_to_the_editor(site):
    r = await site.get("/scene/7?t=1234", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "/edit/7?t=1234"
    assert (await site.get("/scene/7", follow_redirects=False)).headers["location"] == "/edit/7?t=0"
    for bad in ("/scene/%3Cscript%3E", f"/scene/1?t={10 ** 30}"):
        assert (await site.get(bad, follow_redirects=False)).status_code in (400, 404, 422)
    assert (await site.get("/scene/1/cues")).status_code == 404 and (await site.get("/search/facets")).status_code == 404


# ---- history ---------------------------------------------------------------------------------------------------------

async def test_the_history_snapshot_cache_is_off(site):
    html = (await site.get("/search", params={"q": "ships"})).text
    assert '"historyCacheSize":0' in html and '"refreshOnHistoryMiss":true' in html


async def test_the_first_typed_change_after_a_settled_entry_pushes_and_the_rest_replace(site):
    first = await site.get("/search", params={"q": "ship", "prefix": "1"}, headers={**SETTLED, "HX-Current-URL": "http://x/"})
    assert _where(first)[0] == "push" and _where(first)[1].endswith("/search?q=ship")
    more_typing = await site.get("/search", params={"q": "ships", "prefix": "1"}, headers=OPEN)
    assert _where(more_typing)[0] == "replace" and _where(more_typing)[1].endswith(SHIPS)


async def test_enter_settles_the_entry_it_is_on_and_adds_none(site):
    typed = await site.get("/search", params={"q": "ships"}, headers={**OPEN, **ENTER})
    assert _where(typed)[0] == "replace" and _where(typed)[1].endswith(SHIPS)


async def test_enter_on_a_settled_page_pushes_only_when_the_search_differs(site):
    other = await site.get("/search", params={"q": "ships"}, headers={**SETTLED, **ENTER, "HX-Current-URL": "http://x/"})
    assert _where(other)[0] == "push"
    same = await site.get("/search", params={"q": "ships"},
                          headers={**SETTLED, **ENTER, "HX-Current-URL": "http://x/search?q=ships"})
    assert _where(same)[0] == "replace"


async def test_a_request_without_the_history_state_is_treated_as_settled(site):
    typing = await site.get("/search", params={"q": "ship", "prefix": "1"}, headers=HX)
    assert _where(typing)[0] == "push"


async def test_a_redraw_of_the_address_the_page_is_on_never_adds_an_entry(site):
    here = {"HX-Current-URL": "http://x/search?q=ships"}
    for state in (SETTLED, OPEN):
        poll = await site.get("/search", params={"q": "ships"}, headers={**state, **here})
        assert _where(poll)[0] == "replace" and _where(poll)[1].endswith(SHIPS)
    typed = await site.get("/search", params={"q": "ships", "prefix": "1"}, headers={**SETTLED, **here})
    assert _where(typed)[0] == "replace"


async def test_the_same_search_in_another_encoding_or_order_is_still_the_same_search(site):
    cases = [
        ([("q", "*")], "http://x/search?q=*"),
        ([("q", "a b")], "http://x/search?q=a%20b"),
        ([("q", "ships")], "http://x/search?q=ships&page=1"),
        ([("q", "ships")], "http://x/search?q=ships&prefix=1"),
        ([("q", "ships"), ("f.kind", "episode")], "http://x/search?f.kind=episode&q=ships"),
    ]
    for params, current in cases:
        resp = await site.get("/search", params=params, headers={**SETTLED, **ENTER, "HX-Current-URL": current})
        assert _where(resp)[0] == "replace", current
    other = await site.get("/search", params={"q": "ships"},
                           headers={**SETTLED, **ENTER, "HX-Current-URL": "http://x/search?q=ship"})
    assert _where(other)[0] == "push"


async def test_a_filter_change_pushes_whatever_state_the_entry_is_in(site):
    for state in (SETTLED, OPEN):
        chip = await site.get("/search", params=[("q", "ships"), ("f.kind", "episode")], headers=state)
        assert _where(chip)[0] == "push" and _where(chip)[1].endswith("/search?q=ships&f.kind=episode")


async def test_show_more_puts_the_page_number_in_the_address(site, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 1)
    more = await site.get("/search", params={"q": ROBOT, "page": "2"}, headers=MORE)
    assert more.headers["hx-replace-url"].endswith("/search?q=never+trust+a+robot&page=2")
    assert "hx-push-url" not in more.headers
    assert more.text.count('class="hit"') == 1 and 'hx-swap-oob="beforeend:#wall"' in more.text


async def test_a_url_with_a_page_number_shows_every_page_up_to_it(site, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 1)
    one = await site.get("/search", params={"q": ROBOT})
    two = await site.get("/search", params={"q": ROBOT, "page": "2"})
    assert one.text.count('class="hit"') == 1 and "Show more" in one.text and "1 of 2" in one.text
    assert two.text.count('class="hit"') == 2 and "Show more" not in two.text


async def test_a_poll_or_retry_on_a_numbered_page_redraws_every_page_not_just_a_more_link(site, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 1)
    params = {"q": ROBOT, "page": "2"}
    retried = (await site.get("/search", params=params, headers=RESULTS)).text
    assert retried.count('class="hit"') == 2 and 'id="wall"' in retried
    appended = (await site.get("/search", params=params, headers=MORE)).text
    assert appended.count('class="hit"') == 1 and 'id="wall"' not in appended.replace('beforeend:#wall', "")


async def test_the_page_size_is_36(site):
    assert pages_search.PAGE_SIZE == 36


async def test_a_page_number_of_any_size_is_answered_as_a_page(site):
    for page in ("9" * 30, "-5", "1e9", str(2**63)):
        answer = await site.get("/search", params={"q": "harbor", "page": page})
        assert answer.status_code == 200, page
        fragment = await site.get("/search", params={"q": "harbor", "page": page}, headers=HX)
        assert fragment.status_code == 200, page


async def test_subtitle_text_and_titles_read_in_their_own_direction(site):
    html = (await site.get("/search", params={"q": ROBOT})).text
    assert '<span class="line" dir="auto">' in html and '<span class="ttl" dir="auto">' in html


async def test_a_hit_after_an_offset_uses_the_shifted_time(site):
    def first_cell(html):
        return cells(html)[0]
    before = (await site.get("/search", params={"q": "robot"}, headers=HX)).text
    item, mid = first_cell(before)
    frame = int(re.search(rf"api/frame\?item={item}&amp;t=(\d+)", before).group(1))
    api0 = (await site.get("/api/search", params={"q": "robot"})).json()["hits"][0]["best"]["start_ms"]
    assert (await site.put(f"/api/items/{item}/offset", json={"sub_offset_ms": 500})).status_code == 200
    after = (await site.get("/search", params={"q": "robot"}, headers=HX)).text
    item2, mid2 = first_cell(after)
    frame2 = int(re.search(rf"api/frame\?item={item}&amp;t=(\d+)", after).group(1))
    assert item2 == item and (mid2, frame2) == (mid + 500, frame + 500) and frame == mid
    assert (await site.get("/api/search", params={"q": "robot"})).json()["hits"][0]["best"]["start_ms"] == api0 + 500
    con = site.app.state.con
    for _ in range(8):                       # Random uses the shifted time too: its t lies inside a shifted cue
        loc = (await site.get("/random", follow_redirects=False)).headers["location"]
        rid, rt = (int(x) for x in re.fullmatch(r"/edit/(\d+)\?t=(\d+)", loc).groups())
        shift = con.execute("SELECT sub_offset_ms FROM item WHERE id = ?", (rid,)).fetchone()[0] or 0
        assert con.execute("SELECT 1 FROM cue WHERE item_id = ? AND start_ms + ? <= ? AND end_ms + ? >= ?",
                           (rid, shift, rt, shift, rt)).fetchone()


async def test_a_numbered_page_past_the_search_api_limit_still_draws_every_page(site, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 60)      # page 2 asks for 120 results at once; the public API stops at 100
    html = (await site.get("/search", params={"q": ROBOT, "page": "2"})).text
    assert 'role="alert"' not in html and html.count('class="hit"') == 2


async def test_a_page_number_past_the_cap_draws_that_page_alone_and_counts_from_it(site, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 1)
    monkeypatch.setattr(pages_search, "MAX_THROUGH_PAGES", 1)
    html = (await site.get("/search", params={"q": "the"})).text
    total = int(re.search(r"1 of (\d+)", html).group(1))
    assert total >= 3
    page2 = (await site.get("/search", params={"q": "the", "page": "2"})).text       # past the cap: page 2 alone, not pages 1 and 2
    assert page2.count('class="hit"') == 1 and f"2 of {total}" in page2 and "1 of" not in page2
    assert re.search(r'href="[^"]*page=3', page2)         # the no-script Show more link advances from page 2


async def test_the_search_box_keeps_the_title_a_lines_page_is_narrowed_to(site):
    base = (await site.get("/search", params={"q": ROBOT})).text
    item = re.search(r"item=(\d+)", base).group(1)
    narrowed = (await site.get("/search", params={"q": ROBOT, "item": item})).text
    assert f'<input type="hidden" name="item" value="{item}">' in narrowed
    assert 'name="item"' not in base
