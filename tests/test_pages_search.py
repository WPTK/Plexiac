"""The search and scene pages through the ASGI client, over a small real index (invented titles, no network)."""
from __future__ import annotations

import dataclasses
import re

import httpx
import pytest

from plexiac import db, settings
from plexiac.config import Config
from plexiac.crawler.sync_all import sync_libraries
from plexiac.crawler.worker import Crawler, Deps, open_connection
from plexiac.plex import connection
from plexiac.plex.client import PlexClient
from plexiac.plex.sync import sync_library
from plexiac.web.app import create_app
from plexiac.web.pages_search import offset_words, segments, timecode
from test_integration_m1 import FakeServer, until_idle


@pytest.fixture
async def site(tmp_path):
    cfg = Config(tmp_path, tmp_path, "127.0.0.1", 0)
    server = FakeServer()
    make_client = lambda: PlexClient("http://plex.test", "token", "client", transport=httpx.MockTransport(server))  # noqa: E731
    con = db.open_database(cfg.db_path)
    settings.set(con, "index_refresh_s", 0)
    connection.save(con, "http://plex.test", "token", {})
    await sync_libraries(con, make_client(), sync_library)
    con.close()
    crawler = Crawler(cfg, lambda: open_connection(cfg), make_client, deps=Deps.default(), tick_s=0.02)
    app = create_app(cfg, crawler=crawler, client_factory=make_client)
    async with app.router.lifespan_context(app):
        await until_idle(crawler)
        app.state.con.execute("UPDATE library SET path_ok = 1")
        app.state.con.commit()
        app.state.search_ready.wait(10)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            client.app = app
            yield client


HX = {"HX-Request": "true"}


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
        assert "aria-label=" in tag or (ident and f'for="{ident.group(1)}"' in html), tag


def test_helpers():
    assert timecode(61000) == "1:01" and timecode(3723000) == "1:02:03" and timecode(None) == "0:00"
    assert segments("don't know", [(0, 5)]) == [("don't", True), (" know", False)]
    assert segments("a😀 b", [(4, 5)]) == [("a😀 ", False), ("b", True)]      # UTF-16 offsets: the emoji is 2 units
    assert segments("plain", []) == [("plain", False)]


async def test_full_page_and_fragment(site):
    full = await site.get("/search", params={"q": "ships"})
    assert full.status_code == 200 and "<!doctype html>" in full.text.lower()
    check_page(full.text)
    check_labels(full.text)
    assert 'id="search-form"' in full.text and 'role="search"' in full.text and "data-search-input" in full.text
    frag = await site.get("/search", params={"q": "ships"}, headers=HX)
    assert frag.status_code == 200 and "<html" not in frag.text and 'class="hit"' in frag.text
    assert frag.headers["vary"] == "HX-Request"
    assert frag.headers["hx-push-url"].endswith("/search?q=ships")
    assert 'id="facet-body"' in frag.text and 'hx-swap-oob="true"' in frag.text


async def test_count_marks_and_more(site):
    html = (await site.get("/search", params={"q": "never trust a robot"}, headers=HX)).text
    assert "4 lines in 2 episodes" in html
    assert "<mark>Never trust a robot</mark>" in html
    assert "+2 more in this episode" in html            # the second episode has three occurrences
    assert 'href="/scene/' in html and "/make/meme?item=" in html and "/make/clip?item=" in html
    assert 'data-src="/api/frame?item=' in html and 'loading="lazy"' in html
    assert "S01 E02" in html


async def test_user_text_is_escaped(site):
    html = (await site.get("/search", params={"q": "<script>alert(1)</script>"}, headers=HX)).text
    assert "<script>alert(1)</script>" not in html
    full = (await site.get("/search", params={"q": '"><b>x</b>'})).text
    assert "<b>x</b>" not in full and "&lt;b&gt;x&lt;/b&gt;" in full
    scene_title = await site.get("/scene/1?t=1000")
    check_page(scene_title.text)


async def test_typing_a_misspelled_word_shows_the_same_correction_notice(site):
    typing = (await site.get("/search", params={"q": "harbr", "prefix": "1"}, headers=HX)).text
    assert 'Showing results for &#34;harbor&#34;' in typing and "<h2>Nothing found</h2>" not in typing
    still_typing = (await site.get("/search", params={"q": "harb", "prefix": "1"}, headers=HX)).text
    assert "Showing results for" not in still_typing and "Nothing found" not in still_typing    # a stem is left alone
    exact = (await site.get("/search", params={"q": "harbr", "prefix": "1", "exact": "1"}, headers=HX)).text
    assert "Nothing found" in exact


async def test_notices(site):
    corrected = (await site.get("/search", params={"q": "harbr"}, headers=HX)).text
    assert 'Showing results for &#34;harbor&#34;' in corrected and "Nothing found for &#34;harbr&#34;" in corrected
    assert "exact=1" in corrected
    exact = (await site.get("/search", params={"q": "harbr", "exact": "1"}, headers=HX)).text
    assert "Nothing found" in exact and "<li class=\"hit\"" not in exact
    near = (await site.get("/search", params={"q": "look ships"}, headers=HX)).text
    assert "close together" in near
    long_query = (await site.get("/search", params={"q": "ships " * 40}, headers=HX)).text
    assert "cut short" in long_query


async def test_filters_round_trip(site):
    r = await site.get("/search", params=[("q", "ships"), ("f.library", "Example Films")])
    html = r.text
    assert re.search(r'name="f\.library" value="Example Films" checked', html)
    assert re.search(r'name="f\.library" value="Example Shows"(?! checked)', html)
    assert "Lost Ships" in html and "Pilot Voyage" not in html
    assert "Library: Example Films" in html and "Clear all" in html
    assert re.search(r'id="filter-count"[^>]*>1<', html)
    facets = await site.get("/search/facets", params=[("q", "ships"), ("f.library", "Example Films")])
    assert facets.status_code == 200 and "<html" not in facets.text
    assert re.search(r'name="f\.library" value="Example Shows"[^>]*>\s*<span class="facet-name">Example Shows</span>\s*<em class="chip-count facet-count">2<', facets.text)
    bad = await site.get("/search", params=[("q", "ships"), ("f.nonsense", "x")])
    assert bad.status_code == 200 and "not something results can be filtered by" in bad.text


async def test_states(site):
    invite = await site.get("/search")
    assert "Find a line, send the picture" in invite.text and "episodes" in invite.text
    check_page(invite.text)
    none = (await site.get("/search", params={"q": "qqqqzzzz"}, headers=HX)).text
    assert "Nothing found" in none
    none_f = (await site.get("/search", params=[("q", "qqqqzzzz"), ("f.library", "Example Films")], headers=HX)).text
    assert "Remove all filters" in none_f
    paged = await site.get("/search", params={"q": "ships", "page": "1"}, headers=HX)
    assert 'id="more"' in paged.text


async def test_files_step_notice_and_not_connected(site):
    site.app.state.con.execute("UPDATE library SET path_ok = NULL")
    site.app.state.con.commit()
    html = (await site.get("/search")).text
    assert "cannot read your files" in html and 'href="/setup"' in html
    site.app.state.cfg = dataclasses.replace(site.app.state.cfg)
    r = await site.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/setup"


async def test_scene_and_cues(site):
    found = (await site.get("/search", params={"q": "never trust a robot"}, headers=HX)).text
    item = re.search(r"/scene/(\d+)\?t=", found).group(1)       # the top result is the second episode
    r = await site.get(f"/scene/{item}?t=70500")
    assert r.status_code == 200
    check_page(r.text)
    assert "Rust Never Sleeps" in r.text and "S01 E02" in r.text and "1:10" in r.text
    assert re.search(rf'<a href="/scene/{item}\?t=\d+" aria-current="true">', r.text)
    assert f"/api/frame?item={item}&amp;t=70500&amp;h=720" in r.text
    assert 'data-line="1"' in r.text and 'data-scrub="-1000"' in r.text
    frag = await site.get(f"/scene/{item}/cues", params={"t": 5000})
    assert "<html" not in frag.text and "Never trust a robot." in frag.text
    assert (await site.get("/scene/9999")).status_code == 404


def test_offset_words():
    assert [offset_words(n) for n in (0, None, 300, -100, 1000, -1500, 2250)] == [
        "No adjustment", "No adjustment", "Subtitles shown 300 ms later", "Subtitles shown 100 ms earlier",
        "Subtitles shown 1 s later", "Subtitles shown 1.5 s earlier", "Subtitles shown 2.25 s later"]


async def test_timing_control_shows_and_follows_the_saved_offset(site):
    found = (await site.get("/search", params={"q": "robot"}, headers=HX)).text
    item = re.search(r"/scene/(\d+)\?t=", found).group(1)
    page = (await site.get(f"/scene/{item}?t=5000")).text
    assert "Subtitles early or late?" in page and "No adjustment" in page
    for label in ("100 ms earlier", "100 ms later", "1 s earlier", "1 s later", "Reset"):
        assert f">{label}</button>" in page
    assert f'data-url="/api/items/{item}/offset"' in page and "this episode only and is remembered" in page
    before = [int(x) for x in re.findall(r'<li data-seq="\d+" data-start="(\d+)"', page)]
    assert (await site.put(f"/api/items/{item}/offset", json={"sub_offset_ms": 300})).status_code == 200
    after_page = (await site.get(f"/scene/{item}?t=5000")).text
    assert "Subtitles shown 300 ms later" in after_page and 'data-offset="300"' in after_page
    shifted = [int(x) for x in re.findall(r'<li data-seq="\d+" data-start="(\d+)"', after_page)]
    assert shifted and len(shifted) <= len(before) + 1
    assert (await site.put(f"/api/items/{item}/offset", json={"sub_offset_ms": 700_000})).status_code == 422
    assert "Subtitles shown 300 ms later" in (await site.get(f"/scene/{item}")).text


async def test_a_hit_after_an_offset_uses_the_shifted_time_everywhere(site):
    """Search results, the scene's frame and the builders' default time all come from shifted cue times."""
    def first_hit(html):
        mid = int(re.search(r"/scene/\d+\?t=(\d+)\" data-hit-link", html).group(1))
        item = re.search(r"/scene/(\d+)\?t=\d+\" data-hit-link", html).group(1)
        meme = int(re.search(rf"/make/meme\?item={item}&amp;t=(\d+)", html).group(1))
        frame = int(re.search(rf"api/frame\?item={item}&amp;t=(\d+)", html).group(1))
        return item, mid, meme, frame
    before = (await site.get("/search", params={"q": "robot"}, headers=HX)).text
    item, mid, meme, frame = first_hit(before)
    api0 = (await site.get("/api/search", params={"q": "robot"})).json()["hits"][0]["best"]["start_ms"]
    assert (await site.put(f"/api/items/{item}/offset", json={"sub_offset_ms": 500})).status_code == 200
    after = (await site.get("/search", params={"q": "robot"}, headers=HX)).text
    item2, mid2, meme2, frame2 = first_hit(after)
    assert item2 == item and (mid2, meme2, frame2) == (mid + 500, meme + 500, frame + 500)
    api1 = (await site.get("/api/search", params={"q": "robot"})).json()["hits"][0]["best"]["start_ms"]
    assert api1 == api0 + 500
    builder = (await site.get(f"/make/meme?item={item}&t={meme2}")).text
    assert f"/api/frame?item={item}&amp;t={meme2}" in builder or f"/api/frame?item={item}&t={meme2}" in builder


def _with_extras(site, **extras):
    """Make the real searcher answer as usual but carry the given suggestion or lower-bound fields."""
    searcher = site.app.state.searcher
    real = searcher.search

    def search(*args, **kwargs):
        return dataclasses.replace(real(*args, **kwargs), **extras)
    searcher.search = search


async def test_suggestion_line_links_to_the_search_and_keeps_filters(site):
    _with_extras(site, suggestion={"text": "harbor <b>", "changes": [{"from": "harbr", "to": "harbor"}],
                                   "total_items": 60})
    html = (await site.get("/search", params=[("q", "ships"), ("f.library", "Example Films")], headers=HX)).text
    assert "Did you mean <a href=" in html and "(60 episodes and films)" in html
    assert "harbor &lt;b&gt;</a>" in html
    link = re.search(r'Did you mean <a href="([^"]+)"', html).group(1)
    assert "q=harbor+%3Cb%3E" in link and "f.library=Example+Films" in link and "exact" not in link
    assert 'id="suggestion" data-announce' in html


async def test_suggestion_leads_the_empty_state_and_works_without_script(site):
    _with_extras(site, suggestion={"text": "harbor", "changes": [], "total_items": 1})
    none = (await site.get("/search", params={"q": "zzzzqq"}, headers=HX)).text
    assert "Nothing found" in none and none.index("Did you mean") < none.index("Nothing found")
    assert "(1 episode or film)" in none
    plain = (await site.get("/search", params={"q": "zzzzqq"})).text
    assert 'Did you mean <a href="' in plain


async def test_a_page_number_of_any_size_is_answered_as_a_page(site):
    for page in ("9" * 30, "-5", "1e9", str(2**63)):
        answer = await site.get("/search", params={"q": "harbor", "page": page})
        assert answer.status_code == 200, page
        fragment = await site.get("/search", params={"q": "harbor", "page": page}, headers=HX)
        assert fragment.status_code == 200, page


async def test_only_work_that_is_really_waiting_is_reported_as_still_indexing(site):
    con = site.app.state.con
    assert con.execute("SELECT COUNT(*) FROM job WHERE state = 'done'").fetchone()[0] > 0
    page = await site.get("/search", params={"q": "ships"})
    assert page.status_code == 200 and "Still indexing" not in page.text          # finished jobs are not waiting
    library = con.execute("SELECT library_id FROM item LIMIT 1").fetchone()[0]
    site.app.state.crawler.pause()             # so the jobs put back below stay waiting
    con.execute("UPDATE job SET state = 'pending' WHERE item_id IN (SELECT id FROM item WHERE library_id = ?)", (library,))
    con.execute("UPDATE library SET enabled = 0 WHERE id = ?", (library,))
    con.commit()
    assert "Still indexing" not in (await site.get("/search", params={"q": "ships"})).text   # nor is a library switched off
    con.execute("UPDATE library SET enabled = 1 WHERE id = ?", (library,))
    con.commit()
    assert "Still indexing" in (await site.get("/search", params={"q": "ships"})).text
