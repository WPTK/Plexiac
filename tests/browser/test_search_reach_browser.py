# ruff: noqa: F811
"""Can a person reach what the results page and its Filter sheet show? The checks read each control's box against the
window and ask what is on top at its centre, and they never scroll to it first (a click helper would, and hide the bug)."""
from __future__ import annotations

import pytest

from .conftest import shot
from .search_support import tiny_frames, wait_wall, wall_app_url  # noqa: F401  (wall_app_url is a fixture)

pytestmark = pytest.mark.browser

# Is the element wholly inside the window, and is it (or something inside it) what a finger lands on at its centre?
REACHABLE = """(el) => { const b = el.getBoundingClientRect();
  const at = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
  return { box: [Math.round(b.left), Math.round(b.top), Math.round(b.right), Math.round(b.bottom)],
           window: [innerWidth, innerHeight],
           inside: b.width > 0 && b.left >= 0 && b.top >= 0 && b.right <= innerWidth && b.bottom <= innerHeight,
           on_top: !!at && (at === el || el.contains(at) || at.contains(el)) }; }"""
SHEET_PARTS = ["#filter-sheet", "#filter-sheet [data-close-sheet]", "#filter-sheet [data-clear]", "#filter-sheet [data-show]"]


def phone(browser, width: int, height: int):
    context = browser.new_context(viewport={"width": width, "height": height}, has_touch=True, is_mobile=True,
                                  device_scale_factor=1, color_scheme="light")
    page = context.new_page()
    page.set_default_timeout(10_000)
    return context, page


def desktop(browser, width: int, height: int):
    context = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=1, color_scheme="light")
    page = context.new_page()
    page.set_default_timeout(10_000)
    return context, page


def tap(page, selector: str) -> None:
    """A tap at the centre of the control, with no scrolling first (a locator click scrolls, and so moves the page)."""
    box = page.locator(selector).bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)


def open_sheet(page) -> None:
    tap(page, "#filter-open")
    page.locator("#filter-sheet[open] [data-show]").wait_for(state="attached")
    page.wait_for_function("() => document.getAnimations().length === 0")


def assert_reachable(page, selectors) -> None:
    for sel in selectors:
        got = page.locator(sel).evaluate(REACHABLE)
        assert got["inside"], f"{sel} is not inside the window: box {got['box']} in {got['window']}"
        assert got["on_top"], f"{sel} is covered at its centre: box {got['box']}"


# ---- S1 and S2: the sheet is inside the window, with Close and both buttons showing -----------------------------------

@pytest.mark.parametrize("width, height, touch", [(740, 340, True), (700, 500, False), (899, 600, False), (1280, 800, False)],
                         ids=["740x340", "700x500", "899x600", "1280x800"])
def test_the_filter_sheet_sits_wholly_inside_the_window_from_700_px_up(browser, wall_app_url, width, height, touch):
    context, page = (phone if touch else desktop)(browser, width, height)
    try:
        tiny_frames(page)
        page.goto(wall_app_url + "/search?q=the")
        wait_wall(page)
        open_sheet(page)
        shot(page, f"s1-sheet-{width}x{height}")
        assert_reachable(page, SHEET_PARTS)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        context.close()


@pytest.mark.parametrize("width, height", [(375, 300), (390, 360), (740, 340)], ids=["375x300", "390x360", "740x340"])
def test_in_a_short_window_only_the_list_of_choices_scrolls(browser, wall_app_url, width, height):
    context, page = phone(browser, width, height)
    try:
        tiny_frames(page)
        page.goto(wall_app_url + "/search?q=the")
        wait_wall(page)
        open_sheet(page)
        shot(page, f"s2-sheet-{width}x{height}")
        assert_reachable(page, SHEET_PARTS)
        assert page.locator("#filter-sheet").evaluate("el => el.scrollHeight <= el.clientHeight + 1"), "the sheet itself scrolls"
        assert page.locator("#filter-sheet .picks li:not([hidden])").count() > 3, "the list has choices to scroll"
        assert page.locator("#filter-sheet").evaluate(
            "el => [...el.querySelectorAll('*')].some((n) => n.scrollHeight > n.clientHeight + 1 && getComputedStyle(n).overflowY !== 'visible')"), \
            "something in the sheet scrolls"
    finally:
        context.close()


# ---- S3: opening and closing the sheet leaves the page where it was ------------------------------------------------------

def scrolled_results(page, url: str) -> int:
    tiny_frames(page)
    page.goto(url + "/search?q=the")
    wait_wall(page)
    page.evaluate("document.getElementById('wall').style.setProperty('min-height', '3000px')")
    page.evaluate("window.scrollTo(0, 500)")
    page.wait_for_function("() => scrollY === 500")
    return 500


@pytest.mark.parametrize("how", ["close", "escape", "outside"])
def test_closing_the_filter_sheet_leaves_the_page_where_it_was(browser, wall_app_url, how):
    context, page = phone(browser, 390, 844)
    try:
        before = scrolled_results(page, wall_app_url)
        open_sheet(page)
        if how == "close":
            tap(page, "#filter-sheet [data-close-sheet]")
        elif how == "escape":
            page.keyboard.press("Escape")
        else:
            page.mouse.click(200, 120)
        page.wait_for_function("() => !document.getElementById('filter-sheet').open")
        page.wait_for_function("() => document.activeElement?.id === 'filter-open'")      # the close handler's turn has run
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        assert page.evaluate("scrollY") == before, "the page moved"
    finally:
        context.close()


def test_opened_by_keyboard_and_closed_with_escape_the_page_stays_where_it_was(browser, wall_app_url):
    """The Filter link holds the focus when the sheet opens this way, and the browser gives it back by itself when
    Escape closes the sheet. WebKit then scrolled the link into view from its place in the page."""
    context, page = phone(browser, 390, 844)
    try:
        before = scrolled_results(page, wall_app_url)
        page.locator("#filter-open").evaluate("link => link.focus({ preventScroll: true })")
        assert page.evaluate("scrollY") == before
        page.keyboard.press("Enter")
        page.locator("#filter-sheet[open] [data-show]").wait_for(state="attached")
        page.wait_for_function("() => document.getAnimations().length === 0")
        page.keyboard.press("Escape")
        page.wait_for_function("() => !document.getElementById('filter-sheet').open")
        page.wait_for_function("() => document.activeElement?.id === 'filter-open'")
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        assert page.evaluate("scrollY") == before, "the page moved"
    finally:
        context.close()


# ---- S4: Back from a result opened out of a "Show more" batch ------------------------------------------------------------

def test_back_from_a_result_in_the_show_more_batch_shows_the_same_wall_at_the_same_place(browser, wall_app_url, monkeypatch):
    from plexiac.web import pages_search
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 5)
    context, page = phone(browser, 390, 844)
    try:
        tiny_frames(page)
        page.goto(wall_app_url + "/search?q=you")
        wait_wall(page)
        start = page.evaluate("history.length")
        for want in (10, 15):
            page.evaluate("document.querySelector('#more a').scrollIntoView({ block: 'center' })")
            tap(page, "#more a")
            page.wait_for_function("(n) => document.querySelectorAll('#wall .hit').length === n", arg=want)
            # Show more moves focus to the first new tile once the swap has settled, and that scrolls
            page.wait_for_function("(i) => document.activeElement === document.querySelectorAll('#wall .hit')[i].querySelector('a.go')", arg=want - 5)
        page.wait_for_function("() => location.search.includes('page=3')")
        assert page.evaluate("history.length") == start, "Show more adds no history entry"
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
        page.evaluate("document.querySelectorAll('#wall .hit a.go')[14].scrollIntoView({ block: 'center' })")
        scroll = page.evaluate("scrollY")
        tap(page, "#wall .hit:nth-child(15) a.go")
        page.wait_for_function("() => location.pathname.startsWith('/edit/')")
        page.go_back()
        page.wait_for_function("() => document.querySelectorAll('#wall .hit').length === 15")      # the page for page=3 is drawn whole
        page.wait_for_function("(s) => Math.abs(scrollY - s) <= 4", arg=scroll)                  # the browser puts the scroll back
        assert page.evaluate("document.querySelectorAll('#wall .hit').length") == 15, "the wall came back shorter"
        assert abs(page.evaluate("scrollY") - scroll) <= 4, f"the page came back at {page.evaluate('scrollY')}, not {scroll}"
        assert page.locator("#wall .hit:nth-child(15) a.go").evaluate(REACHABLE)["inside"], "the tile left is not in view"
    finally:
        context.close()


# ---- S5: emptying the box goes back to the start page ------------------------------------------------------------------

@pytest.mark.parametrize("width, height, mobile", [(390, 844, True), (1280, 800, False)], ids=["phone", "wide"])
def test_emptying_the_search_box_returns_to_the_start_page_without_a_new_entry(browser, wall_app_url, width, height, mobile):
    context, page = (phone if mobile else desktop)(browser, width, height)
    try:
        tiny_frames(page)
        page.goto(wall_app_url + "/search?q=the")
        wait_wall(page)
        start = page.evaluate("history.length")
        asked = []
        page.on("request", lambda r: asked.append(r.url) if "prefix" in r.url else None)
        page.locator("#q").fill("")
        page.wait_for_function("() => location.pathname === '/'")
        assert "prefix" not in page.url and "q=" not in page.url, page.url
        assert not asked, f"a request with the internal parameter was sent: {asked}"
        page.locator(".start h1").wait_for(state="visible")
        assert page.locator("#q").count() == 1
        assert page.evaluate("history.length") <= start, "the empty box added a history entry"
        shot(page, f"s5-start-{width}x{height}")
    finally:
        context.close()


def test_emptying_the_box_keeps_the_filters_when_there_are_some(browser, wall_app_url):
    context, page = desktop(browser, 1280, 800)
    try:
        tiny_frames(page)
        page.goto(wall_app_url + "/search?q=the&f.kind=episode")
        wait_wall(page)
        page.locator("#q").fill("")
        page.wait_for_function("() => document.querySelector('#q').value === ''")
        page.wait_for_timeout(600)
        assert page.evaluate("location.pathname") == "/search" and "f.kind=episode" in page.url
        assert "prefix" not in page.url, page.url
    finally:
        context.close()


# ---- S6: a long word with no spaces wraps -------------------------------------------------------------------------------

@pytest.mark.parametrize("width, height, mobile", [(390, 844, True), (1280, 800, False)], ids=["phone", "wide"])
def test_nothing_for_a_very_long_word_stays_inside_the_window(browser, wall_app_url, width, height, mobile):
    context, page = (phone if mobile else desktop)(browser, width, height)
    try:
        page.goto(wall_app_url + "/search?q=" + "x" * 200)
        page.locator(".none").first.wait_for(state="visible")
        shot(page, f"s6-nothing-{width}x{height}")
        got = page.locator(".none").first.evaluate(REACHABLE)
        assert got["inside"], f"the message runs outside the window: box {got['box']} in {got['window']}"
    finally:
        context.close()


# ---- results are not tappable while the next answer is on its way ----------------------------------------------------------

def test_results_cannot_be_tapped_while_the_next_answer_is_awaited(browser, wall_app_url):
    context, page = desktop(browser, 1280, 800)
    try:
        tiny_frames(page)
        page.goto(wall_app_url + "/search?q=the")
        wait_wall(page)
        held: list = []
        page.route("**/search?*prefix=1*", lambda route: held.append(route))      # the answer to a typed letter, kept back
        page.locator("#q").press_sequentially("r", delay=0)
        page.wait_for_function("() => document.getElementById('results-region').getAttribute('aria-busy') === 'true'")
        for _ in range(100):
            if held:
                break
            page.wait_for_timeout(50)
        assert held, "the typed letter asked for an answer"
        region = page.locator("#results-region")
        assert region.evaluate("(el) => getComputedStyle(el).pointerEvents") == "none"
        card = page.locator("#wall .hit a.go").first
        box = card.bounding_box()
        before = page.url
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.wait_for_timeout(400)
        assert page.url == before, "a tap on an old result went to its page while a new answer was awaited"
        page.unroute("**/search?*prefix=1*")
        held[-1].continue_()
        page.wait_for_function("() => document.getElementById('results-region').getAttribute('aria-busy') !== 'true'")
        wait_wall(page)
        assert region.evaluate("(el) => getComputedStyle(el).pointerEvents") != "none"
        box = page.locator("#wall .hit a.go").first.bounding_box()
        with page.expect_navigation():
            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        assert "/edit/" in page.url
    finally:
        context.close()
