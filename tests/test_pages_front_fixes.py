# ruff: noqa: F811
"""Route-level checks for the front-end fixes of milestone 3: history headers, page numbers, text direction, the
saved gallery's source line, the no-script Save link and the wording that must read the same on every page."""
from __future__ import annotations

import re

from plexiac.web import pages_make, pages_search
from test_pages_make import _add_item, _keep, env  # noqa: F401  (env is a fixture)
from test_pages_search import HX, site  # noqa: F401  (site is a fixture)

MORE = {**HX, "HX-Target": "more"}          # what htmx sends for the "More results" button (hx-target="#more")
RESULTS = {**HX, "HX-Target": "results"}    # the warming poll, "Try again", the search field and the filter chips

ARABIC = "مرحبا بالعالم"


# ---- F1, F2, F7: history -----------------------------------------------------------------------------------------

async def test_the_history_snapshot_cache_is_off(site):
    html = (await site.get("/search")).text
    assert '"historyCacheSize":0' in html and '"refreshOnHistoryMiss":true' in html


SETTLED = {**RESULTS, "Plexiac-Entry": "settled"}   # the current history entry is a search the person settled on
OPEN = {**RESULTS, "Plexiac-Entry": "open"}         # the current entry was made by typing and is still being edited
ENTER = {"Plexiac-Submit": "1"}
SHIPS = "/search?q=ships"


def _where(response):
    """("push" | "replace", address) from the history header the server chose, or ("none", "")."""
    for header, how in (("hx-push-url", "push"), ("hx-replace-url", "replace")):
        if header in response.headers:
            assert ("hx-replace-url" if how == "push" else "hx-push-url") not in response.headers
            return how, response.headers[header]
    return "none", ""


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
    blank = await site.get("/search", headers={**SETTLED, **ENTER, "HX-Current-URL": "http://x/"})
    assert _where(blank)[0] == "replace"


async def test_a_filter_or_chip_change_pushes_whatever_state_the_entry_is_in(site):
    for state in (SETTLED, OPEN):
        chip = await site.get("/search", params=[("q", "ships"), ("f.kind", "episode")], headers=state)
        assert _where(chip)[0] == "push" and _where(chip)[1].endswith("/search?q=ships&f.kind=episode")


async def test_a_request_without_the_history_state_is_treated_as_settled(site):
    typing = await site.get("/search", params={"q": "ship", "prefix": "1"}, headers=HX)
    assert _where(typing)[0] == "push"


async def test_more_results_put_the_page_number_in_the_address(site, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 1)
    more = await site.get("/search", params={"q": "never trust a robot", "page": "2"}, headers=MORE)
    assert more.headers["hx-replace-url"].endswith("/search?q=never+trust+a+robot&page=2")
    assert "hx-push-url" not in more.headers
    assert more.text.count('class="hit"') == 1


async def test_a_url_with_a_page_number_shows_every_page_up_to_it(site, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 1)
    one = await site.get("/search", params={"q": "never trust a robot"})
    two = await site.get("/search", params={"q": "never trust a robot", "page": "2"})
    assert one.text.count('class="hit"') == 1 and "More results" in one.text
    assert two.text.count('class="hit"') == 2 and "Earlier results" not in two.text


async def test_a_poll_or_retry_on_a_numbered_page_redraws_every_page_not_just_a_more_button(site, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 1)
    params = {"q": "never trust a robot", "page": "2"}
    retried = (await site.get("/search", params=params, headers=RESULTS)).text
    assert retried.count('class="hit"') == 2 and 'id="hit-list"' in retried and 'id="summary"' in retried
    appended = (await site.get("/search", params=params, headers=MORE)).text
    assert appended.count('class="hit"') == 1 and 'id="summary"' not in appended


# ---- D5, D9: the empty state and the way past the filters --------------------------------------------------------

async def test_an_empty_search_says_nothing_found_once_and_has_no_apply_button(site):
    for params in ({"q": "zzzqqq"}, {"q": "zzzqqq", "exact": "1"}, {"q": "harbr", "exact": "1"}):
        for html in ((await site.get("/search", params=params, headers=RESULTS)).text,
                     (await site.get("/search", params=params)).text):
            visible = re.sub(r"<noscript>.*?</noscript>", "", html, flags=re.S)
            assert visible.count("Nothing found") == 1, params
            assert "Apply filters" not in visible
    exact = (await site.get("/search", params={"q": "harbr", "exact": "1"}, headers=RESULTS)).text
    assert "Show close matches instead" in exact


async def test_the_search_page_starts_its_results_with_a_skip_link_before_the_filters(site):
    html = (await site.get("/search", params={"q": "harbor"})).text
    assert html.index('href="#results"') < html.index('id="facet-rail"')
    assert 'id="results"' in html and "Skip to results" in html


# ---- F8: text direction ------------------------------------------------------------------------------------------

async def test_subtitle_text_and_titles_read_in_their_own_direction(site):
    html = (await site.get("/search", params={"q": "never trust a robot"})).text
    assert '<p class="hit-line" dir="auto">' in html and 'class="source-title" dir="auto"' in html
    assert re.search(r'<li><a href="[^"]+"><span class="tc">[^<]*</span><span dir="auto">', html)


async def test_an_arabic_line_is_marked_in_the_scene_cues_and_the_clip_lines(env):
    client, app, _, _ = env
    item = _add_item(app.state.con, "Arabic Harbor", cues=[(1000, 3000, ARABIC)])
    scene = (await client.get(f"/scene/{item}?t=1500")).text
    assert f'<span class="cue-text" dir="auto">{ARABIC}</span>' in scene
    assert '<h1 dir="auto">' in scene
    clip = (await client.get(f"/make/clip?item={item}&start=1000&end=3000")).text
    assert f'<span dir="auto">{ARABIC}</span>' in clip


# ---- F6: Save without script -------------------------------------------------------------------------------------

async def test_save_without_script_downloads_the_captioned_picture(env, monkeypatch):
    client, _, ids, _ = env

    async def fake(request, kind, *args, **kwargs):
        return {"src": "data:image/jpeg;base64,AAAA", "name": f"{kind}.jpg"}
    monkeypatch.setattr(pages_make, "_render_posted", fake)
    meme = await client.post("/make/meme", data={"item": ids["episode"], "t": "3300", "text-1": "hello", "pos-1": "bottom"})
    assert re.search(r'data-act="save" href="data:image/jpeg;base64,AAAA" download="meme.jpg"', meme.text)
    strip = await client.post("/make/strip", data={"item": ids["episode"], "t": "3300", "pt-0": "3300", "ptext-0": "hi",
                                                    "pt-1": "5600", "ptext-1": "there"})
    assert re.search(r'data-act="save" href="data:image/jpeg;base64,AAAA" download="strip.jpg"', strip.text)


# ---- D5: a saved item says where it came from --------------------------------------------------------------------

async def test_a_saved_item_names_show_season_episode_and_moment(env):
    client, app, _, cfg = env
    ids = _keep(app, cfg, 1)
    grid = (await client.get("/saved")).text
    assert "S02 E05" in grid and '<span class="tc">0:03</span>' in grid
    page = (await client.get(f"/saved/{ids[0]}")).text
    assert "S02 E05" in page and '<span class="tc">0:03</span>' in page


# ---- D4, D6: one wording ----------------------------------------------------------------------------------------

async def test_the_empty_correction_and_exact_states_share_one_wording(site):
    empty = (await site.get("/search", params={"q": "zzzqqq", "exact": "1"}, headers=HX)).text
    assert "<h2>Nothing found</h2>" in empty and "No line has exactly \"zzzqqq\"" in empty
    corrected = (await site.get("/search", params={"q": "harbr"}, headers=HX)).text
    assert "Nothing found for &#34;harbr&#34;." in corrected
    exact = (await site.get("/search", params={"q": "harbr", "exact": "1"}, headers=HX)).text
    assert "<h2>Nothing found</h2>" in exact and "No line has exactly \"harbr\"" in exact
    assert "Nothing was found" not in corrected


async def test_the_make_buttons_are_named_the_same_way(env):
    client, _, ids, _ = env
    meme = (await client.get(f"/make/meme?item={ids['episode']}&t=3300")).text
    strip = (await client.get(f"/make/strip?item={ids['episode']}&t=3300")).text
    clip = (await client.get(f"/make/clip?item={ids['episode']}&start=3200&end=5000")).text
    assert ">Make meme</button>" in meme and ">Make strip</button>" in strip and "<span>Make clip</span>" in clip
    assert "Make the picture" not in meme + strip and "Make the clip" not in clip.split('id="make-status">')[0]


# ---- F4 and the small template fixes -----------------------------------------------------------------------------

async def test_appearance_has_the_shortcuts_switch_and_the_help_says_where_it_is(site):
    html = (await site.get("/search")).text
    assert re.search(r'name="shortcuts" checked', html) and "Keyboard shortcuts</span>" in html
    assert "switch off Keyboard shortcuts" in html


async def test_copy_link_has_a_link_icon_and_the_timing_note_is_only_for_no_script(env):
    client, _, ids, _ = env
    scene = (await client.get(f"/scene/{ids['episode']}?t=1500")).text
    assert re.search(r'data-act="link">\s*<svg[^>]*><use href="#i-link"', scene)
    assert 'id="i-link"' in scene
    assert "<noscript> The buttons need scripts.</noscript>" in scene
    assert re.search(r'download="[^":]*\.jpg"', scene)           # the first file name has no colon


# ---- W2, W3: never push the address the page is already on ---------------------------------------------------------

async def test_a_redraw_of_the_address_the_page_is_on_never_adds_an_entry(site):
    """The warming poll and "Try again" ask for the page's own address: the answer must replace, not push."""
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
