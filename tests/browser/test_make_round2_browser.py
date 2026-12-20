"""Browser checks for the scene page, the three builders and the admin pages (second UAT round).

Waits are always on something the page shows or does, never on the clock. The shared guard in conftest still fails
any test that logs a console error."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

ITEM = 2
SHORT = {"width": 640, "height": 400}

CSP_LISTENER = """
window.__csp = [];
document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(e.violatedDirective + ' ' + e.sourceFile + ':' + e.lineNumber));
"""


def box(page, selector: str) -> dict:
    return page.locator(selector).first.evaluate(
        "el => { const r = el.getBoundingClientRect(); return {top: r.top, bottom: r.bottom, left: r.left, right: r.right}; }")


def intersects(a: dict, b: dict) -> bool:
    return a["top"] < b["bottom"] and b["top"] < a["bottom"] and a["left"] < b["right"] and b["left"] < a["right"]


def settle(page) -> None:
    page.wait_for_load_state("networkidle")
    page.wait_for_function("document.getElementById('preview') ? document.getElementById('preview').complete : true")


def scroll_to(page, y: int) -> int:
    page.evaluate("y => window.scrollTo(0, y)", y)
    page.wait_for_function("y => Math.abs(window.scrollY - y) < 2 || window.scrollY >= document.documentElement.scrollHeight - innerHeight - 2", arg=y)
    return page.evaluate("window.scrollY")


# --- D1: the scene page ---------------------------------------------------------------------------------------

def test_scene_tools_never_cover_the_scrub_controls(page_wide, app_url):
    page = page_wide
    page.goto(app_url + f"/scene/{ITEM}?t=3000")
    page.wait_for_load_state("networkidle")
    page.locator("#timing summary").click()
    expect(page.locator("#timing")).to_have_attribute("open", "")
    # A real library has far more lines than the demo: copy the first line until the page scrolls well past 600 px.
    page.evaluate("""() => {
      const list = document.querySelector('#cues ol, #cues ul'); const first = list.firstElementChild;
      for (let i = 0; i < 40; i++) list.append(first.cloneNode(true));
    }""")
    reached = []
    for y in (0, 200, 400, 600):
        reached.append(scroll_to(page, y))
        frame, scrub, tools = box(page, "#frame-box"), box(page, ".scrub"), box(page, ".scene-tools")
        assert not intersects(frame, scrub), (y, frame, scrub)
        assert not intersects(frame, tools), (y, frame, tools)
        assert not intersects(scrub, tools), (y, scrub, tools)
    assert reached[-1] >= 600, f"the page must really scroll 600 px, reached {reached}"


# --- D4: the preview stays in view on wide screens --------------------------------------------------------------

def focus_last(page, selector: str) -> None:
    page.locator(selector).last.focus()


def in_view(page, selector: str) -> bool:
    return page.locator(selector).first.evaluate(
        "el => { const r = el.getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight && r.height > 0; }")


@pytest.mark.parametrize("route, field", [
    (f"/make/meme?item={ITEM}&t=3000", "[data-box] [data-text]"),
    (f"/make/strip?item={ITEM}&t=3000", "[data-ptext]"),
    (f"/make/clip?item={ITEM}&start=2000&end=5000", "#make-clip"),
])
def test_the_preview_stays_visible_while_a_field_has_focus_on_wide(page_wide, app_url, route, field):
    page = page_wide
    page.goto(app_url + route)
    settle(page)
    if "clip" in route:
        page.locator("#caption-fields summary").click()
        page.locator("[data-box] [data-text]").last.focus()
        page.wait_for_function("() => { const r = document.getElementById('stage').getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight; }")
    focus_last(page, field)
    page.wait_for_function("() => { const r = document.getElementById('stage').getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight; }")
    assert in_view(page, "#stage")


# --- D2 and D11: the focused control is never under the sticky preview -----------------------------------------

def add_panels(page, count: int) -> None:
    while page.locator("[data-panel]").count() < count:
        before = page.locator("[data-panel]").count()
        page.locator("#add-after").click()
        expect(page.locator("[data-panel]")).to_have_count(before + 1)
    expect(page.locator("#busy")).to_be_hidden()
    page.wait_for_load_state("networkidle")


def clear_of_bars(page, el_selector: str, index: int) -> None:
    """Wait until the control at `index` is fully on screen, below the sticky preview and above the bottom bar."""
    page.wait_for_function(
        """([sel, i]) => {
          const el = document.querySelectorAll(sel)[i]; if (el !== document.activeElement) return false;
          const r = el.getBoundingClientRect();
          const stage = document.querySelector('.make .stage-band');
          const top = getComputedStyle(stage).position === 'sticky' ? stage.getBoundingClientRect().bottom : 0;
          const nav = document.querySelector('.nav'); const navTop = getComputedStyle(nav).position === 'fixed' ? nav.getBoundingClientRect().top : innerHeight;
          const bar = document.querySelector('.topbar').getBoundingClientRect().bottom;
          return r.top >= Math.max(top, bar) && r.bottom <= navTop;
        }""", arg=[el_selector, index])


@pytest.mark.parametrize("panels", [2, 3, 4])
def test_strip_controls_clear_the_sticky_preview_on_phone(page_phone, app_url, panels):
    page = page_phone
    page.goto(app_url + f"/make/strip?item={ITEM}&t=3000")
    settle(page)
    add_panels(page, panels)
    for i in range(panels):
        page.locator("[data-ptext]").nth(i).focus()
        clear_of_bars(page, "[data-ptext]", i)
        assert not intersects(box(page, ":focus"), box(page, ".make .stage-band"))
    for i in range(panels):
        for kind in ("[data-up]", "[data-down]"):
            button = page.locator("[data-panel]").nth(i).locator(kind)
            button.focus()
            page.wait_for_function(
                "() => { const s = document.querySelector('.make .stage-band').getBoundingClientRect(); const r = document.activeElement.getBoundingClientRect(); return r.top >= s.bottom; }")
            assert not intersects(box(page, ":focus"), box(page, ".make .stage-band"))


@pytest.mark.parametrize("route, field", [
    (f"/make/meme?item={ITEM}&t=3000", "[data-box] [data-text]"),
    (f"/make/strip?item={ITEM}&t=3000", "[data-ptext]"),
])
def test_short_window_keeps_the_picture_small_and_the_field_visible(browser, app_url, route, field):
    context = browser.new_context(viewport=SHORT, device_scale_factor=1, color_scheme="light")
    page = context.new_page()
    page.set_default_timeout(10_000)
    try:
        page.goto(app_url + route)
        settle(page)
        assert page.locator(".make .stage").evaluate("el => getComputedStyle(el).position") != "sticky"
        height = box(page, ".make .stage")
        assert height["bottom"] - height["top"] <= SHORT["height"] / 3 + 1
        last = page.locator(field).count() - 1
        page.locator(field).nth(last).focus()
        clear_of_bars(page, field, last)
    finally:
        context.close()


# --- D6 and D7: the clip builder ----------------------------------------------------------------------------

def test_cancel_says_the_clip_below_is_the_earlier_one_and_shows_it_above_the_bar(page_phone, app_url):
    page = page_phone
    calls = {"n": 0}

    def route(r):
        calls["n"] += 1
        if calls["n"] == 1:
            r.continue_()
        # later requests are left open: the render "runs" until Cancel aborts it

    page.route("**/api/clip", route)
    page.goto(app_url + f"/make/clip?item={ITEM}&start=2000&end=3000")
    settle(page)
    page.locator(".seg label:has(input[value='gif'])").click()
    page.locator("#preset").select_option("small")
    page.locator("#make-clip").click()
    page.locator("#result").wait_for(state="visible", timeout=120_000)
    page.locator("#preset").select_option("full")
    page.locator("#make-clip").click()
    page.locator("#cancel-clip").wait_for(state="visible")
    page.locator("#cancel-clip").click()
    notice = page.locator("#make-notice")
    expect(notice).to_contain_text("Cancelled")
    expect(notice).to_contain_text("earlier")
    page.wait_for_function(
        "() => { const r = document.getElementById('make-notice').getBoundingClientRect(); return r.bottom <= document.querySelector('.nav').getBoundingClientRect().top; }")
    page.guard.problems.clear()      # the aborted request is the point of this test


def test_keep_saves_the_clip_on_screen_not_what_the_form_says_now(page_phone, app_url):
    """After a render the form can change (here a second render is started and cancelled); Keep is for the clip shown."""
    page = page_phone
    calls = {"n": 0}

    def route(r):
        calls["n"] += 1
        if calls["n"] == 1:
            r.continue_()

    page.route("**/api/clip", route)
    page.goto(app_url + f"/make/clip?item={ITEM}&start=2000&end=3000")
    settle(page)
    page.locator(".seg label:has(input[value='gif'])").click()
    page.locator("#preset").select_option("small")
    page.locator("#make-clip").click()
    page.locator("#result").wait_for(state="visible", timeout=120_000)
    page.locator(".seg label:has(input[value='mp4'])").click()
    page.locator("#preset").select_option("full")
    page.locator("#make-clip").click()
    page.locator("#cancel-clip").wait_for(state="visible")
    page.locator("#cancel-clip").click()
    expect(page.locator("#make-notice")).to_contain_text("earlier")
    with page.expect_request(lambda q: q.url.endswith("/api/saved") and q.method == "POST") as sent:
        page.locator("[data-output] [data-act='keep']").click()
    kept = sent.value.post_data_json
    assert (kept["format"], kept["preset"]) == ("gif", "small"), kept
    expect(page.locator("[data-output]")).to_contain_text("Kept")
    page.guard.problems.clear()      # the aborted request is part of the steps


def test_the_keyboard_hint_shows_only_where_there_is_a_keyboard(page_phone, page_wide, app_url):
    page_phone.goto(app_url + f"/make/clip?item={ITEM}&start=2000&end=3000")
    page_wide.goto(app_url + f"/make/clip?item={ITEM}&start=2000&end=3000")
    expect(page_phone.locator(".key-hint")).to_be_hidden()
    expect(page_wide.locator(".key-hint")).to_be_visible()


def test_the_clip_range_uses_tenths_everywhere(page_phone, app_url):
    page = page_phone
    route = app_url + f"/make/clip?item={ITEM}&start=3068&end=4401"
    # The page may move the ends to a line's own times, so read what it chose instead of assuming the request.
    html = page.request.get(route).text()
    found = re.search(r"data-range-clock>(\d+:\d\d\.\d) to (\d+:\d\d\.\d)<", html)
    assert found, "the range in the heading carries tenths in the page the server sends"
    start, end = found.groups()
    page.goto(route)
    settle(page)
    page.locator("summary", has_text="Fine tune").click()
    assert page.locator("[data-range-clock]").inner_text() == f"{start} to {end}"
    assert page.locator("[data-start-clock]").inner_text() == start
    assert page.locator("[data-end-clock]").inner_text() == end
    assert start in html.split("Fine tune")[1], "the fine-tune labels carry tenths in the page the server sends"


# --- D12: no inline style anywhere on the admin pages -------------------------------------------------------

@pytest.mark.parametrize("fixture", ["page_phone", "page_wide"])
def test_no_page_breaks_the_style_policy(request, scratch_app_url, fixture):
    """Saved, Status (while it refreshes itself), every Settings section with a refused value, and Setup step 1, each
    with the Appearance sheet opened. It saves settings, so it runs against the scratch server, never the shared one.
    No screenshots here: the tool's own screenshot call injects a style element, which the policy refuses and which
    would show up as a violation that the app did not cause."""
    page = request.getfixturevalue(fixture)
    app_url = scratch_app_url
    page.add_init_script(CSP_LISTENER)

    def appearance() -> None:
        opener = page.locator("[data-open-appearance]:visible").first
        opener.click()
        expect(page.locator("dialog[open]")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("dialog[open]")).to_have_count(0)

    page.goto(app_url + "/saved")
    page.wait_for_load_state("networkidle")
    appearance()

    page.goto(app_url + "/status")
    page.wait_for_load_state("networkidle")
    with page.expect_response(lambda r: r.url.endswith("/status/live"), timeout=15_000):
        pass                                       # the page refreshes itself every few seconds
    appearance()

    page.goto(app_url + "/settings")
    page.wait_for_load_state("networkidle")
    forms = page.locator("form[hx-post]")
    for i in range(forms.count()):
        form = page.locator("form[hx-post]").nth(i)
        for field in form.locator("input[type=text], input[type=url]").all():
            field.fill("not a valid value ::")
        for field in form.locator("input[type=number]").all():
            field.fill("99999")
        submit = form.locator("button[type=submit]").first
        if submit.count():
            with page.expect_response(lambda r: r.request.method == "POST"):
                submit.click()
            page.wait_for_load_state("networkidle")
    appearance()

    page.goto(app_url + "/setup")
    page.wait_for_load_state("networkidle")
    appearance()
    assert page.evaluate("window.__csp") == []
    # A refused value answers with a 4xx, which the browser logs; that is the app working.
    page.guard.problems[:] = [p for p in page.guard.problems if "status of 4" not in p]
