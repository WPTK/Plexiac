"""Browser checks for the front-end fixes of milestone 3: history, focus, the shortcuts switch, sharing, the sticky
preview and the keys. Waits are always on something the page shows or does, never on the clock."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from plexiac.web import pages_search

from .conftest import shot

pytestmark = pytest.mark.browser

ITEM = 2
FOLLOW_TAP = """
window.__inClick = false;
document.addEventListener('click', () => { window.__inClick = true; setTimeout(() => { window.__inClick = false; }); }, true);
"""
SHARING = FOLLOW_TAP + """
Object.defineProperty(window, 'isSecureContext', {value: true, configurable: true});
window.ClipboardItem = function ClipboardItem(items) { this.items = items; };
window.__share = {calls: 0, sync: [], names: []};
window.__copy = {calls: 0, sync: []};
Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {
  writeText: async () => {},
  write: async (items) => {
    window.__copy.calls += 1; window.__copy.sync.push(window.__inClick);
    if (window.__copy.calls === 1) throw new DOMException('used up', 'NotAllowedError');
  }}});
navigator.canShare = () => true;
navigator.share = async (data) => {
  window.__share.calls += 1; window.__share.sync.push(window.__inClick); window.__share.names.push(data.files[0].name);
  if (window.__share.calls === 1) throw new DOMException('used up', 'NotAllowedError');
};
"""


def hit_lines(page) -> list[str]:
    return page.locator("#results li.hit .hit-line").all_inner_texts()


def type_query(page, text: str) -> None:
    field = page.locator("#q")
    field.fill("")
    with page.expect_response(lambda r: "/search" in r.url and parse_qs(urlsplit(r.url).query).get("q") == [text]):
        field.press_sequentially(text, delay=15)
    expect(page.locator("#results-region")).not_to_have_attribute("aria-busy", "true")
    page.locator("#results li.hit").first.wait_for()
    page.wait_for_load_state("networkidle")


def wait_url(page, text: str) -> None:
    """Wait until the address contains `text`. Reads location itself, because page.url can lag behind pushState."""
    page.wait_for_function("t => location.href.includes(t)", arg=text)


def search_for(page, app_url: str, text: str) -> None:
    """A search made by address, as a bookmark or a submitted form is: one new history entry."""
    page.goto(f"{app_url}/search?q={text}")
    page.locator("#results li.hit").first.wait_for()


# ---- F1, F2: history ---------------------------------------------------------------------------------------------

def test_back_and_forward_restore_the_box_the_results_and_the_working_page(page_wide, app_url):
    page = page_wide
    search_for(page, app_url, "kidding")
    search_for(page, app_url, "seat")
    assert all("seat" in line.lower() for line in hit_lines(page))
    page.go_back()
    page.wait_for_url(re.compile(r"q=kidding"))
    page.locator("#results li.hit").first.wait_for()
    assert page.locator("#q").input_value() == "kidding"
    assert hit_lines(page) and all("kidding" in line.lower() for line in hit_lines(page))
    # nothing is stranded: typing finishes (no stuck busy state), the Appearance sheet and the facets still work
    type_query(page, "kidding me")
    assert page.locator("#q").input_value() == "kidding me"
    page.locator("[data-open-appearance]:visible").first.click()
    expect(page.locator("#appearance")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#appearance")).to_be_hidden()
    page.locator("#facet-rail details[data-facet='kind'] label.facet-option").first.click()
    wait_url(page, "f.kind=")
    expect(page.locator("#facet-rail input[type=checkbox]:checked")).to_have_count(1)
    page.go_back()                                           # the facet change was one entry; the typed words were none
    page.wait_for_function("() => location.search.endsWith('q=kidding+me')")
    page.locator("#results li.hit").first.wait_for()
    assert page.locator("#q").input_value() == "kidding me"
    assert hit_lines(page) and all("kidding" in line.lower() for line in hit_lines(page))
    expect(page.locator("#facet-rail input[type=checkbox]:checked")).to_have_count(0)


def test_back_after_a_filter_change_restores_the_filters(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search")
    type_query(page, "kidding")
    before = page.locator("#results li.hit").count()
    page.evaluate("document.querySelector('#facet-rail details[data-facet=\"show\"]').open = true")
    page.locator("#facet-rail label.facet-option[data-label='second shift']").click()
    expect(page.locator("#results li.hit")).to_have_count(1)
    page.go_back()
    page.wait_for_load_state("networkidle")
    assert page.locator("#q").input_value() == "kidding"
    expect(page.locator("#results li.hit")).to_have_count(before)
    expect(page.locator("#facet-rail input[type=checkbox]:checked")).to_have_count(0)
    page.go_forward()
    expect(page.locator("#results li.hit")).to_have_count(1)
    expect(page.locator("#facet-rail input[type=checkbox]:checked")).to_have_count(1)


def test_typing_adds_one_entry_not_one_per_letter(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search")
    start = page.evaluate("history.length")
    type_query(page, "kidding")
    assert page.evaluate("history.length") == start + 1, "a typed word is one entry, however many letters"
    assert parse_qs(urlsplit(page.url).query)["q"] == ["kidding"]
    page.evaluate("document.querySelector('#facet-rail details[data-facet=\"show\"]').open = true")
    page.locator("#facet-rail label.facet-option[data-label='second shift']").click()
    expect(page.locator("#results li.hit")).to_have_count(1)
    assert page.evaluate("history.length") == start + 2, "a filter change adds one entry"


def test_more_results_keep_the_page_in_the_address_and_move_focus_to_the_first_new_result(page_wide, app_url, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 1)
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    page.locator("#results li.hit").first.wait_for()
    start = page.evaluate("history.length")
    assert page.locator("#results li.hit").count() == 1
    page.locator("#more a").focus()
    page.keyboard.press("Enter")
    expect(page.locator("#results li.hit")).to_have_count(2)
    wait_url(page, "page=2")
    assert page.evaluate("history.length") == start
    page.wait_for_function("() => document.activeElement === document.querySelectorAll('#hit-list > .hit')[1].querySelector('[data-hit-link]')")
    page.goto(page.url)                                      # loading the address shows pages 1 and 2
    page.locator("#results li.hit").first.wait_for()
    assert page.locator("#results li.hit").count() == 2


# ---- F3: focus ---------------------------------------------------------------------------------------------------

def test_timing_button_keeps_focus_after_saving(page_wide, app_url):
    page = page_wide
    page.goto(app_url + f"/scene/{ITEM}?t=3000")
    page.locator("#timing summary").click()
    later = page.get_by_role("button", name="100 ms later")
    try:
        later.focus()
        with page.expect_response(lambda r: r.url.endswith("/offset")):
            page.keyboard.press("Enter")
        expect(page.locator("#timing-state")).to_have_text("Subtitles shown 100 ms later")
        assert later.evaluate("el => el === document.activeElement")
    finally:
        page.get_by_role("button", name="Reset").click()
        expect(page.locator("#timing-state")).to_have_text("No adjustment")


def test_removing_a_filter_chip_moves_focus_to_the_results(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding&f.show=Second+Shift")
    page.locator("#results li.hit").first.wait_for()
    chip = page.locator(".active-filters a.chip").first
    chip.focus()
    with page.expect_response(lambda r: "/search" in r.url):
        page.keyboard.press("Enter")
    expect(page.locator(".active-filters")).to_have_count(0)
    expect(page.locator("#results")).to_be_focused()


# ---- F4: the shortcuts switch ------------------------------------------------------------------------------------

def set_shortcuts(page, on: bool) -> None:
    page.locator("[data-open-appearance]:visible").first.click()
    switch = page.locator("#appearance input[name=shortcuts]")
    expect(page.locator("#appearance")).to_be_visible()
    if switch.is_checked() != on:
        page.locator("#appearance label.switch:has(input[name=shortcuts])").click()
    assert switch.is_checked() == on
    page.keyboard.press("Escape")
    expect(page.locator("#appearance")).to_be_hidden()


def check_keys(page, on: bool) -> None:
    page.locator("body").click(position={"x": 5, "y": 400})
    page.keyboard.press("j")
    assert page.evaluate("!!document.activeElement.closest('.hit')") is on
    page.keyboard.press("?")
    if on:
        expect(page.locator("#shortcuts")).to_be_visible()
        page.keyboard.press("Escape")
    expect(page.locator("#shortcuts")).to_be_hidden()
    page.locator("body").click(position={"x": 5, "y": 400})
    page.keyboard.press("/")
    assert (page.evaluate("document.activeElement.id") == "q") is on
    page.keyboard.press("Escape")


def test_single_key_shortcuts_can_be_turned_off_and_stay_off(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    page.locator("#results li.hit").first.wait_for()
    check_keys(page, True)
    set_shortcuts(page, False)
    check_keys(page, False)
    page.reload()
    page.locator("#results li.hit").first.wait_for()
    check_keys(page, False)
    set_shortcuts(page, True)
    check_keys(page, True)


def test_the_switch_works_when_storage_is_blocked(page_wide, app_url):
    page = page_wide
    page.add_init_script("""
      const refuse = () => { throw new DOMException('blocked', 'SecurityError'); };
      Storage.prototype.getItem = refuse; Storage.prototype.setItem = refuse; Storage.prototype.removeItem = refuse;""")
    page.goto(app_url + "/search?q=kidding")
    page.locator("#results li.hit").first.wait_for()
    check_keys(page, True)
    set_shortcuts(page, False)
    check_keys(page, False)


# ---- F9: keys on results, "/", "?" and Escape ------------------------------------------------------------------

def test_result_keys(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    page.locator("#results li.hit").first.wait_for()
    hits = page.locator("#hit-list > .hit")
    page.locator("body").click(position={"x": 5, "y": 400})
    page.keyboard.press("j")
    assert hits.nth(0).locator("[data-hit-link]").evaluate("el => el === document.activeElement")
    page.keyboard.press("j")
    assert hits.nth(1).locator("[data-hit-link]").evaluate("el => el === document.activeElement")
    page.keyboard.press("k")
    assert hits.nth(0).locator("[data-hit-link]").evaluate("el => el === document.activeElement")
    for key, route in (("m", "/make/meme"), ("s", "/make/strip"), ("c", "/make/clip")):
        page.keyboard.press(key)
        page.wait_for_url(re.compile(re.escape(route) + r"\?"))
        page.go_back()
        page.locator("#results li.hit").first.wait_for()
        page.locator("body").click(position={"x": 5, "y": 400})
        page.keyboard.press("j")
    page.keyboard.press("Enter")
    page.wait_for_url(re.compile(r"/scene/\d+\?t=\d+"))


def test_slash_question_mark_and_escape(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/saved")
    page.keyboard.press("?")
    expect(page.locator("#shortcuts")).to_be_visible()
    assert "Appearance" in page.locator("#shortcuts").inner_text()      # the list says where the switch is
    page.keyboard.press("Escape")
    expect(page.locator("#shortcuts")).to_be_hidden()
    page.goto(app_url + "/search")
    page.locator("body").click(position={"x": 5, "y": 400})
    page.keyboard.press("/")
    assert page.evaluate("document.activeElement.id") == "q"
    page.keyboard.type("j?m")                                # typing in the field never triggers a shortcut
    expect(page.locator("#shortcuts")).to_be_hidden()
    assert page.locator("#q").input_value() == "j?m"
    page.keyboard.press("Escape")
    assert page.evaluate("document.activeElement === document.body")


# ---- F9: no flash of the wrong theme -----------------------------------------------------------------------------

BEFORE_PAINT = """window.__first = null;
document.addEventListener('readystatechange', () => {
  if (document.readyState === 'interactive' && !window.__first) {
    const cs = getComputedStyle(document.body);
    window.__first = {theme: document.documentElement.dataset.theme, bg: cs.backgroundColor,
      scheme: getComputedStyle(document.documentElement).colorScheme};
  }
});"""


def test_a_reload_paints_the_chosen_look_from_the_first_frame(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/status")
    default_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
    page.locator("[data-open-appearance]:visible").first.click()
    sheet = page.locator("#appearance")
    sheet.locator("label.theme-swatch[data-theme='cobalt']").click()
    sheet.locator(".seg label", has_text="Dark").click()
    page.keyboard.press("Escape")
    page.add_init_script(BEFORE_PAINT)
    page.reload()
    page.wait_for_load_state("load")
    first = page.evaluate("window.__first")
    assert first["theme"] == "cobalt" and first["scheme"] == "dark"
    assert first["bg"] != default_bg, "the first computed background was the default look"
    assert first["bg"] == page.evaluate("getComputedStyle(document.body).backgroundColor"), "the look changed after first paint"


# ---- F5, F10: sharing --------------------------------------------------------------------------------------------

def test_share_waits_for_the_frame_and_asks_for_a_second_tap_when_the_first_is_used_up(page_wide, app_url):
    page = page_wide
    page.add_init_script(SHARING)
    held: list = []
    exports: list[str] = []

    def hold_the_export(route):
        if "h=" not in route.request.url:
            exports.append(route.request.url)
            held.append(route)                    # the full frame is slow
        else:
            route.continue_()

    page.route(re.compile(r".*/api/frame\?.*"), hold_the_export)
    page.goto(app_url + f"/scene/{ITEM}?t=3000")
    page.locator("#frame").wait_for()
    share = page.locator("[data-act='share']")
    share.click()
    assert page.evaluate("window.__share.calls") == 0, "Share must wait for the picture"
    held[0].continue_()
    expect(share.locator("[data-label]")).to_have_text("Ready. Tap Share again.")
    share.click()
    expect(share.locator("[data-label]")).to_have_text("Shared")
    calls = page.evaluate("window.__share")
    assert calls["calls"] == 2 and calls["sync"][1] is True, "once the picture is ready the tap calls share straight away"
    assert all(":" not in name and name.endswith(".jpg") for name in calls["names"]), calls["names"]
    assert len(set(exports)) == 1 and "h=" not in exports[0], "one full frame for the moment, shared by every action"


def test_a_ready_picture_is_shared_and_copied_inside_the_tap(page_wide, app_url):
    page = page_wide
    page.add_init_script(SHARING)
    page.goto(app_url + f"/make/meme?item={ITEM}&t=3000")
    expect(page.locator("#busy")).to_be_hidden()
    page.wait_for_load_state("networkidle")
    share = page.locator("[data-act='share']")
    share.click()
    expect(share.locator("[data-label]")).to_have_text("Could not share")      # refused once, though the picture was ready
    share.click()
    expect(share.locator("[data-label]")).to_have_text("Shared")
    copy = page.locator("[data-act='copy']")
    copy.click()
    expect(copy.locator("[data-label]")).to_have_text("Could not copy")
    copy.click()
    expect(copy.locator("[data-label]")).to_have_text("Copied")
    state = page.evaluate("[window.__share.sync, window.__copy.sync]")
    assert state == [[True, True], [True, True]], state


def test_save_has_its_link_ready_before_the_tap(page_wide, app_url):
    page = page_wide
    page.goto(app_url + f"/make/meme?item={ITEM}&t=3000")
    expect(page.locator("#busy")).to_be_hidden()
    save = page.locator("[data-act='save']")
    expect(save).to_have_attribute("href", re.compile(r"^blob:"))
    assert re.fullmatch(r"[^:]+\.jpg", save.get_attribute("download")), save.get_attribute("download")
    page.locator("#text-1").fill("changed words")           # an edit makes the picture out of date until it is rendered again
    with page.expect_download() as download:
        save.click()
    assert download.value.suggested_filename.endswith(".jpg")


# ---- D2: the sticky preview --------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", [(390, 844), (390, 508), (320, 568), (320, 298)])
@pytest.mark.parametrize("route, field", [
    (f"/make/meme?item={ITEM}&t=3000", "[data-style='outline']"),
    (f"/make/strip?item={ITEM}&t=3000", "[data-style='outline']"),
    (f"/make/clip?item={ITEM}&start=2000&end=5000", "#make-clip"),
])
def test_the_preview_stays_in_view_and_nothing_focused_hides_under_it(browser, app_url, size, route, field):
    context = browser.new_context(viewport={"width": size[0], "height": size[1]}, has_touch=True, is_mobile=True)
    page = context.new_page()
    try:
        page.goto(app_url + route)
        page.wait_for_load_state("networkidle")
        stage = page.locator("#stage")
        top = stage.bounding_box()
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
        page.evaluate("(sel) => document.querySelector(sel).focus()", field)
        stuck = stage.bounding_box()
        assert stuck["height"] == pytest.approx(top["height"], abs=1), "the picture must not change size"
        if size[1] <= 500:
            # a window this short has no room for a sticky picture: it scrolls with the page, stays small, and the
            # focused field is fully in view
            assert stage.evaluate("el => getComputedStyle(el).position") != "sticky"
            assert top["height"] <= size[1] / 3 + 1, top
            field_box = page.evaluate("(() => { const r = document.activeElement.getBoundingClientRect(); return {y: r.y, h: r.height}; })()")
            nav = page.locator("nav.nav").bounding_box()
            assert field_box["y"] >= 0 and field_box["y"] + field_box["h"] <= nav["y"] + 1, field_box
            return
        assert 0 <= stuck["y"] <= 80 and stuck["y"] + stuck["height"] <= size[1] * 0.6, stuck
        assert stuck["height"] <= size[1] * 0.4 + 1, "the preview must leave room for the controls"
        focused = page.evaluate("(() => { const r = document.activeElement.getBoundingClientRect(); return {y: r.y, h: r.height}; })()")
        nav = page.locator("nav.nav").bounding_box()
        assert focused["y"] >= stuck["y"] + stuck["height"] - 1, "the focused control is under the preview"
        assert focused["y"] + focused["h"] <= nav["y"] + 1, "the focused control is under the bottom bar"
    finally:
        context.close()


def test_screens_of_the_fixes(page_phone, page_wide, app_url):
    """Pictures for the report (written only when PLEXIAC_SHOTS is set)."""
    page_phone.goto(app_url + "/search?q=kidding")
    page_phone.locator("#results li.hit").first.wait_for()
    shot(page_phone, "fix-search-phone")
    page_wide.goto(app_url + "/search?q=zzzqqq&exact=1")
    shot(page_wide, "fix-nothing-wide")
