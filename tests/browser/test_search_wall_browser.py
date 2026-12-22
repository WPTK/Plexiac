# ruff: noqa: F811
"""Start, the wall of results, "N lines", the Filter sheet, Random and the page without script, in a real browser.

The counts in the design rules are pinned here: frames above the fold, filled buttons, main choices, interface words,
touch targets, no helper sentence under a control and no disabled button. Waits are on what the page shows."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from plexiac.web import pages_search

from .conftest import PHONE, Guard, shot
from .search_support import blobs_shown, tiny_frames, wait_wall, wall_app_url  # noqa: F401  (wall_app_url is a fixture)

pytestmark = pytest.mark.browser

DESKTOP = {"width": 1440, "height": 900}

# The words people read on a screen: the text outside the wall (its lines, titles and "N lines" links come from the
# subtitles and the library), outside visually hidden text and closed dialogs, plus the placeholder of a search box.
INTERFACE_WORDS = """() => {
  const skip = (el) => el.closest('.wall, .vh, [hidden], dialog:not([open]), svg, script, noscript, style');
  const words = [];
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    if (skip(n.parentElement)) continue;
    const r = document.createRange(); r.selectNodeContents(n);
    if (!r.getClientRects().length) continue;
    words.push(...n.textContent.split(/\\s+/).filter(Boolean));
  }
  for (const i of document.querySelectorAll('input[placeholder]')) {
    if (!i.closest('[hidden]') && i.getClientRects().length) words.push(...i.placeholder.split(/\\s+/));
  }
  return words;
}"""

# What a person could press: visible links, buttons and fields outside the wall and the dialog that is not open.
CONTROLS = """() => [...document.querySelectorAll('a[href], button, input:not([type=hidden]), select, textarea, summary')]
  .filter((el) => el.getClientRects().length && !el.closest('.wall, [hidden], dialog:not([open]), .skip-link, .vh')
                  && getComputedStyle(el).visibility !== 'hidden')
  .map((el) => (el.innerText || el.getAttribute('aria-label') || el.placeholder || '').trim())"""

TARGETS = """() => [...document.querySelectorAll('a[href], button, input:not([type=hidden]), select, textarea, summary')]
  .filter((el) => el.getClientRects().length && !el.closest('[hidden], dialog:not([open]), .skip-link, .vh')
                  && getComputedStyle(el).visibility !== 'hidden' && !el.matches('.seg input, .picks input'))
  .map((el) => { const r = el.getBoundingClientRect();
    return {name: el.tagName.toLowerCase() + ' ' + (el.innerText || el.getAttribute('aria-label') || el.placeholder || el.name || '').trim().slice(0, 24),
            w: Math.round(r.width), h: Math.round(r.height)}; })
  .filter((t) => t.w < 44 || t.h < 44)"""


def counts(page) -> dict:
    return {
        "filled": page.locator(".btn.main:visible").count(),
        "disabled": page.locator("[disabled]:visible, [aria-disabled='true']:visible").count(),
        "controls": page.evaluate(CONTROLS),
        "words": page.evaluate(INTERFACE_WORDS),
    }


def desktop(browser):
    context = browser.new_context(viewport=DESKTOP, device_scale_factor=1, color_scheme="light")
    page = context.new_page()
    page.set_default_timeout(10_000)
    page.guard = Guard(page)
    return context, page


# ---- Start ---------------------------------------------------------------------------------------------------------

def test_start_has_the_name_one_box_random_and_a_quiet_foot_row(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/")
    expect(page.get_by_role("heading", name="Plexiac")).to_be_visible()
    expect(page.get_by_role("searchbox", name="Search every line")).to_be_visible()
    expect(page.get_by_role("link", name="Random")).to_be_visible()
    expect(page.get_by_role("link", name="Saved")).to_be_visible()
    expect(page.get_by_role("link", name="Settings")).to_be_visible()
    seen = counts(page)
    assert len(seen["words"]) <= 30, seen["words"]
    assert seen["filled"] == 0 and seen["disabled"] == 0
    assert len(seen["controls"]) <= 5, seen["controls"]
    assert page.locator("img").count() == 0
    assert page.evaluate(TARGETS) == []
    shot(page, "search-start-phone")


def test_start_searches_on_enter_and_random_is_a_link(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/")
    page.keyboard.press("/")
    expect(page.locator("#q")).to_be_focused()
    page.keyboard.type("harbor")
    page.keyboard.press("Enter")
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'harbor'")
    wait_wall(page)
    assert page.get_by_role("link", name="Random").first.get_attribute("href") == "/random"


def test_random_answers_a_redirect_to_a_line_of_the_editor_and_is_never_cached(page_wide, app_url):
    answer = page_wide.request.get(app_url + "/random", max_redirects=0)
    assert answer.status == 302 and answer.headers["cache-control"] == "no-store"
    assert re.fullmatch(r"/edit/\d+\?t=\d+", answer.headers["location"])


# ---- results -------------------------------------------------------------------------------------------------------

def above_the_fold(page) -> int:
    return page.evaluate("""() => [...document.querySelectorAll('#wall .hit')].filter((h) => {
      const img = h.querySelector('img').getBoundingClientRect();
      const src = h.querySelector('.src').getBoundingClientRect();
      return img.top >= 0 && src.bottom <= innerHeight;
    }).length""")


def test_at_least_six_frames_are_above_the_fold_on_a_phone(page_phone, wall_app_url):
    tiny_frames(page_phone)
    page_phone.goto(wall_app_url + "/search?q=you")
    wait_wall(page_phone)
    assert page_phone.viewport_size == PHONE
    assert above_the_fold(page_phone) >= 6
    cols = page_phone.evaluate("getComputedStyle(document.querySelector('#wall')).gridTemplateColumns.split(' ').length")
    assert cols == 2


def test_at_least_twelve_frames_are_above_the_fold_on_a_desktop(browser, wall_app_url):
    context, page = desktop(browser)
    try:
        tiny_frames(page)
        page.goto(wall_app_url + "/search?q=you")
        wait_wall(page)
        assert above_the_fold(page) >= 12
        assert page.evaluate("getComputedStyle(document.querySelector('#wall')).gridTemplateColumns.split(' ').length") == 4
        page.guard.check()
    finally:
        context.close()


def test_every_cell_reserves_a_sixteen_by_nine_box_so_nothing_moves_when_a_frame_arrives(page_phone, wall_app_url):
    page = page_phone
    page.route("**/api/frame*", lambda route: None)         # no frame ever arrives: the boxes alone are measured
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    boxes = page.evaluate("""() => [...document.querySelectorAll('#wall .hit img')].map((i) => {
      const r = i.getBoundingClientRect(); return [r.width, r.height]; })""")
    assert boxes and all(abs(w / h - 16 / 9) < 0.02 for w, h in boxes)
    before = page.evaluate("document.querySelector('#wall').getBoundingClientRect().height")
    page.unroute("**/api/frame*")
    tiny_frames(page)
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")   # ask for the pictures again
    page.wait_for_function("() => document.querySelectorAll('#wall img[src^=\"blob:\"]').length > 0")
    assert page.evaluate("document.querySelector('#wall').getBoundingClientRect().height") == before


def test_a_frame_that_fails_stays_a_tinted_box_with_no_broken_image(page_phone, wall_app_url):
    page = page_phone
    page.route("**/api/frame*", lambda route: route.fulfill(status=500, content_type="application/json", body='{"error":"x"}'))
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    page.wait_for_load_state("networkidle")
    first = page.locator("#wall img").first
    assert first.get_attribute("src") is None and first.evaluate("(i) => i.naturalWidth") == 0
    assert first.evaluate("(i) => getComputedStyle(i).backgroundColor") != "rgba(0, 0, 0, 0)"
    assert first.bounding_box()["height"] > 50
    page.guard.problems.clear()          # the 500s were arranged


def test_a_frame_that_leaves_the_page_as_it_arrives_is_released_only_once_the_browser_has_read_it(page_wide, wall_app_url):
    """Results can be swapped out at the very moment a picture is put in. Its blob address must not be withdrawn while
    the browser is still reading it: WebKit reports that as a failed load."""
    page = page_wide
    tiny_frames(page)
    page.add_init_script("""(() => {
      window.__early = []; window.__released = 0;
      const read = new WeakSet();            // pictures the browser has finished with (loaded or failed)
      const shown = new Map();               // blob address -> the picture it was given to
      const src = Object.getOwnPropertyDescriptor(HTMLImageElement.prototype, 'src');
      Object.defineProperty(HTMLImageElement.prototype, 'src', { ...src, set(value) {
        src.set.call(this, value);
        if (!String(value).startsWith('blob:')) return;
        for (const type of ['load', 'error']) this.addEventListener(type, () => read.add(this), { once: true, capture: true });
        shown.set(value, this);
        if (shown.size === 1) this.closest('.hit')?.remove();      // the first picture leaves the page as it arrives
      } });
      const revoke = URL.revokeObjectURL.bind(URL);
      URL.revokeObjectURL = (url) => {
        const img = shown.get(url);
        if (img) { window.__released += 1; if (!read.has(img)) window.__early.push(url); }
        revoke(url);
      };
    })()""")
    page.goto(wall_app_url + "/search?q=you")
    blobs_shown(page, 3)
    page.wait_for_function("() => window.__released >= 1")
    assert page.evaluate("window.__early") == []


def test_the_counts_of_the_results_screen_hold(page_phone, wall_app_url):
    page = page_phone
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    seen = counts(page)
    assert seen["filled"] == 0, "no filled button until the sheet is open"
    assert seen["disabled"] == 0
    assert len(seen["controls"]) <= 5, seen["controls"]
    assert len(seen["words"]) <= 15, seen["words"]
    assert page.evaluate(TARGETS) == []
    assert page.locator("#wall .hit").count() <= 36
    shot(page, "search-results-phone")


def test_a_cell_shows_the_marked_line_title_and_an_n_lines_link_and_opens_the_editor(page_wide, wall_app_url):
    page = page_wide
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=kidding")
    wait_wall(page)
    cell = page.locator("#wall .hit").first
    assert cell.locator("mark").count() >= 1
    rows = cell.locator(".line").evaluate("(l) => getComputedStyle(l).webkitLineClamp")
    assert rows == "4"
    assert re.search(r"\S+ · S\d+ E\d+|· \d{4}", cell.locator(".ttl").inner_text())
    link = cell.locator("a.lk")
    expect(link).to_have_text(re.compile(r"\d+ lines"))
    assert re.fullmatch(r"/edit/\d+\?t=\d+", cell.locator("a.go").get_attribute("href"))
    assert "item=" in link.get_attribute("href")
    underline = link.evaluate("(a) => getComputedStyle(a).textDecorationLine")
    assert underline == "underline"


def test_n_lines_opens_that_title_with_a_chip_that_removes_it(page_wide, wall_app_url):
    page = page_wide
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    first = page.locator("#wall .hit").first
    n = int(re.match(r"\d+", first.locator("a.lk").inner_text()).group())
    item = re.search(r"item=(\d+)", first.locator("a.lk").get_attribute("href")).group(1)
    first.locator("a.lk").click()
    page.wait_for_function("() => new URL(location.href).searchParams.has('item')")
    wait_wall(page)
    cells = page.locator("#wall .hit")
    assert cells.count() == n
    hrefs = cells.locator("a.go").evaluate_all("(a) => a.map((x) => x.getAttribute('href'))")
    assert all(re.fullmatch(rf"/edit/{item}\?t=\d+", h) for h in hrefs)
    assert page.locator("#wall a.lk").count() == 0
    chip = page.locator(".chips .chip")
    expect(chip).to_have_count(1)
    chip.click()
    page.wait_for_function("() => !new URL(location.href).searchParams.has('item')")
    wait_wall(page)
    assert page.locator("#wall .hit").count() > 1
    page.go_back()
    page.wait_for_function("() => new URL(location.href).searchParams.has('item')")
    expect(page.locator("#wall .hit")).to_have_count(n)             # Back reloads the page: the address comes first
    expect(page.locator(".chips .chip")).to_have_count(1)
    shot(page, "search-lines-wide")


def test_nothing_found_is_one_plain_line_and_random(page_phone, wall_app_url):
    page = page_phone
    page.goto(wall_app_url + "/search?q=flurbington")
    expect(page.locator(".none")).to_have_text("Nothing for “flurbington”")
    expect(page.get_by_role("link", name="Random").last).to_be_visible()
    assert page.locator(".wall").count() == 0 and page.locator(".empty p").count() == 1
    seen = counts(page)
    assert seen["filled"] == 0 and len(seen["words"]) <= 15, seen["words"]
    assert page.evaluate(TARGETS) == []
    shot(page, "search-none-phone")


def test_a_corrected_search_says_so_in_one_line_above_the_wall(page_phone, wall_app_url):
    page = page_phone
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=kiding")
    wait_wall(page)
    note = page.locator(".aside")
    expect(note).to_have_count(1)
    assert note.inner_text().startswith("Results for “kidding”")
    assert page.evaluate(TARGETS) == []
    note.get_by_role("link").click()
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === '\"kiding\"'")
    expect(page.locator(".none")).to_contain_text("Nothing for")


def test_show_more_appends_the_next_page_and_shows_the_count(page_wide, wall_app_url, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 5)
    page = page_wide
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    assert page.locator("#wall .hit").count() == 5
    expect(page.locator(".more .count")).to_have_text("5 of 17")
    page.get_by_role("link", name="Show more").click()
    expect(page.locator("#wall .hit")).to_have_count(10)
    expect(page.locator(".more .count")).to_have_text("10 of 17")
    page.wait_for_function("() => document.activeElement === document.querySelectorAll('#wall .hit')[5].querySelector('a.go')")
    page.get_by_role("link", name="Show more").click()
    expect(page.locator("#wall .hit")).to_have_count(15)            # the link is the new one only when the answer is in
    page.get_by_role("link", name="Show more").click()
    expect(page.locator("#wall .hit")).to_have_count(17)
    expect(page.locator(".more a")).to_have_count(0)


# ---- the Filter sheet ----------------------------------------------------------------------------------------------

def open_sheet(page):
    opener = page.get_by_role("link", name="Filter")
    opener.click()
    sheet = page.locator("#filter-sheet")
    expect(sheet).to_be_visible()
    return opener, sheet


def test_the_sheet_opens_traps_focus_closes_on_escape_and_returns_focus(page_phone, wall_app_url):
    page = page_phone
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    opener, sheet = open_sheet(page)
    assert sheet.evaluate("(d) => d.tagName") == "DIALOG" and sheet.get_attribute("aria-label") == "Filter"
    inside = [page.evaluate("document.activeElement.closest('dialog') !== null")]
    for _ in range(5):
        page.keyboard.press("Tab")
        inside.append(page.evaluate("document.activeElement.closest('dialog') !== null"))
    assert all(inside), "focus left the sheet"
    seen = counts(page)
    assert seen["filled"] == 1, "one main button in the sheet"
    assert page.evaluate(TARGETS) == []
    shot(page, "search-filter-phone")
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    expect(opener).to_be_focused()
    opener.click()
    sheet.get_by_role("button", name="Close").click()
    expect(sheet).to_be_hidden()
    expect(opener).to_be_focused()


def shown(page) -> int:
    return int(re.search(r"Show ([\d,]+)", page.locator("#filter-sheet [data-show]").inner_text()).group(1).replace(",", ""))


def test_the_number_on_the_main_button_follows_the_choices_before_the_sheet_closes(page_wide, wall_app_url):
    page = page_wide
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    _, sheet = open_sheet(page)
    everything = shown(page)
    sheet.locator("label", has_text="Films").click()
    films = shown(page)
    sheet.locator("label", has_text="Shows").click()
    shows = shown(page)
    assert films + shows == everything and films > 0 and shows > 0
    titles = sheet.locator(".picks li:visible")
    assert titles.count() == 3 and all("(" not in t for t in titles.all_inner_texts())   # only shows are listed
    first = titles.first
    lines = int(first.locator(".n").inner_text())
    first.locator("label").click()
    assert shown(page) == lines
    expect(sheet.locator("[data-show]")).to_have_text(f"Show {lines} lines")
    sheet.locator("[data-find] input").fill("second")
    assert sheet.locator(".picks li:visible").count() == 1
    sheet.locator("label", has_text="Films").click()
    assert sheet.locator(".picks li:visible").count() == 0     # no film has "second" in its name
    sheet.get_by_role("link", name="Clear").click()
    assert shown(page) == everything and sheet.locator(".picks input:checked").count() == 0
    expect(sheet.locator("input[name='f.kind'][value='']")).to_be_checked()


def test_applying_a_filter_shows_a_chip_and_the_number_matches_the_lines_on_the_wall(page_wide, wall_app_url):
    page = page_wide
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    _, sheet = open_sheet(page)
    sheet.locator("label", has_text="Shows").click()
    pick = sheet.locator(".picks li:visible").first
    name = pick.locator("span").first.inner_text()
    pick.locator("label").click()
    promised = shown(page)
    sheet.locator("[data-show]").click()
    page.wait_for_function("() => new URL(location.href).searchParams.has('f.title')")
    wait_wall(page)
    query = page.evaluate("[...new URL(location.href).searchParams].map(([k, v]) => k + '=' + v)")
    assert sorted(query) == sorted(["q=you", "f.kind=episode", f"f.title={name}"]), query
    lines = sum(int(t.split()[0]) for t in page.locator("#wall a.lk").all_inner_texts())
    assert lines == promised, "the sheet promised a number of lines the wall does not hold"
    chips = page.locator(".chips .chip")
    assert sorted(c.split(chr(10))[0].strip() for c in chips.all_inner_texts()) == sorted([name, "Shows"])
    chips.filter(has_text=name).click()
    page.wait_for_function("() => !new URL(location.href).searchParams.has('f.title')")
    wait_wall(page)
    page.go_back()
    page.wait_for_function("() => new URL(location.href).searchParams.has('f.title')")
    page.go_forward()


def test_a_film_can_be_picked_by_its_title(page_wide, wall_app_url):
    page = page_wide
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    _, sheet = open_sheet(page)
    sheet.locator("label", has_text="Films").click()
    pick = sheet.locator(".picks li:visible").first
    name = pick.locator("span").first.inner_text()
    assert re.search(r"\(\d{4}\)$", name)
    pick.locator("label").click()
    sheet.locator("[data-show]").click()
    page.wait_for_function("() => new URL(location.href).searchParams.has('f.title')")
    wait_wall(page)
    assert page.locator("#wall .hit").count() == 1
    assert name.split(" (")[0] in page.locator("#wall .ttl").inner_text()


def test_the_sheet_keeps_the_typed_words_not_yet_searched(page_wide, wall_app_url):
    page = page_wide
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    page.locator("#q").fill("kidding")
    _, sheet = open_sheet(page)
    page.wait_for_function("() => document.querySelectorAll('#filter-sheet .picks li').length > 0")
    sheet.locator("[data-show]").click()
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'kidding'")


def test_a_picture_keeps_its_address_while_it_is_on_the_page_and_gives_it_back_when_it_has_left(page_wide, wall_app_url):
    """Open or Save from the browser's own menu reads the picture's address again, so it must work for as long as the
    picture is shown; and the address must not outlive the picture, or a long session keeps every picture it ever drew."""
    page = page_wide
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    blobs_shown(page)
    # read each address again the way the browser's own Open and Save do: as a picture (the page's policy forbids fetch)
    reads = """(urls) => Promise.all(urls.map((u) => new Promise((done) => {
      const again = new Image();
      again.onload = () => done(true);
      again.onerror = () => done(false);
      again.src = u;
    })))"""
    shown = page.locator("#wall img[src^='blob:']").evaluate_all("(imgs) => imgs.filter((i) => i.complete).map((i) => i.src)")
    assert shown, "no picture was drawn"
    assert all(page.evaluate(reads, shown)), "a picture on the page has an address that no longer works"
    page.locator("#q").fill("kidding")
    page.wait_for_function("(old) => ![...document.querySelectorAll('#wall img')].some((i) => old.includes(i.src))", arg=shown)
    assert not any(page.evaluate(reads, shown)), "the address of a picture that left the page still works"
    problems = page.guard.problems           # each read of a withdrawn address is a failed load in the console: expected here
    assert problems and all("Failed to load resource" in text for text in problems), problems
    problems.clear()


def test_adding_a_search_to_history_makes_no_copy_of_the_page(page_wide, wall_app_url):
    """htmx copies the whole page when it adds an entry to history, unless the page says it keeps none. A copy holds a
    copy of every picture, and each one is read again from its address: wasted work, and a failed load in the console
    whenever the address has just been given back."""
    page = page_wide
    tiny_frames(page)
    page.add_init_script("""
      window.__copies = 0;
      const plain = Node.prototype.cloneNode;
      Node.prototype.cloneNode = function (deep) {
        if (this === document.body) window.__copies += 1;
        return plain.call(this, deep);
      };
    """)
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    blobs_shown(page)
    entries = page.evaluate("history.length")
    page.locator("#q").fill("kidding")
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'kidding'")
    wait_wall(page)
    assert page.evaluate("history.length") == entries + 1, "the typed search was not added to history, so nothing was tried"
    assert page.evaluate("window.__copies") == 0


def test_leaving_the_page_while_a_typed_search_is_still_on_its_way_reports_no_failed_request(page_wide, wall_app_url):
    """Show in the sheet loads a new page. A typed search that has not been answered yet is ended by that, and some
    browsers then report it to the page as a request that failed: the page must end it itself first, so that its own
    "Could not reach the server." answer never runs for a request the person walked away from. The fixture fails the
    test on any console error, which is how a failed request shows."""
    page = page_wide
    tiny_frames(page)
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    held = []
    page.route(re.compile(r"/search\?.*prefix=1"), held.append)          # the typed search is never answered
    with page.expect_request(lambda r: "/search?" in r.url and "prefix=1" in r.url):
        page.locator("#q").fill("kidding")
    _, sheet = open_sheet(page)
    page.wait_for_function("() => document.querySelectorAll('#filter-sheet .picks li').length > 0")
    with page.expect_navigation():
        sheet.locator("[data-show]").click()
    wait_wall(page)
    assert held and page.locator("#q").input_value() == "kidding"
    assert page.locator("#results [role=alert]").count() == 0


# ---- without script ------------------------------------------------------------------------------------------------

@pytest.fixture
def no_script(browser):
    context = browser.new_context(viewport=PHONE, java_script_enabled=False)
    page = context.new_page()
    page.set_default_timeout(10_000)
    yield page
    context.close()


def test_without_script_the_form_submits_and_the_wall_draws(no_script, wall_app_url):
    page = no_script
    page.route("**/api/frame*", lambda route: route.abort())        # the pictures are not the subject here
    page.goto(wall_app_url + "/")
    page.locator("#q").fill("kidding")
    page.keyboard.press("Enter")
    page.wait_for_url(re.compile(r"/search\?q=kidding"), wait_until="commit")
    wait_wall(page)      # the address changes when the answer starts to arrive; the wall is in it a moment later
    assert page.locator("#wall .hit").count() >= 1
    assert page.locator("#wall img[src]").count() == page.locator("#wall .hit").count()      # the noscript picture, one each
    assert page.locator("#wall img[data-src]:visible").count() == 0, "the empty placeholder would sit above the picture"


def test_without_script_filter_is_a_plain_page_and_show_more_is_a_link(no_script, wall_app_url, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 5)
    page = no_script
    page.route("**/api/frame*", lambda route: route.abort())
    page.goto(wall_app_url + "/search?q=you")
    assert page.locator("#wall .hit").count() == 5
    page.get_by_role("link", name="Show more").click()
    page.wait_for_url(re.compile(r"page=2"), wait_until="commit")
    expect(page.locator("#wall .hit")).to_have_count(10)            # the address is committed before the wall is there
    page.get_by_role("link", name="Filter").click()
    page.wait_for_url(re.compile(r"/search/filter\?q=you"), wait_until="commit")
    page.locator("label", has_text="Shows").click()
    page.locator(".picks li label").first.click()
    page.get_by_role("button", name=re.compile(r"Show \d+")).click()
    page.wait_for_url(re.compile(r"/search\?"), wait_until="commit")
    assert "f.title=" in page.url and "f.kind=episode" in page.url
    expect(page.locator(".chips .chip")).to_have_count(2)
    expect(page.locator("#wall .hit")).not_to_have_count(0)


ROW_BOTTOMS = """() => {
  const rows = new Map();
  for (const hit of document.querySelectorAll('#wall .hit')) {
    const top = Math.round(hit.getBoundingClientRect().top);
    const bottoms = rows.get(top) || [];
    bottoms.push(Math.round(hit.querySelector('.src').getBoundingClientRect().bottom));
    rows.set(top, bottoms);
  }
  return [...rows.values()];
}"""


@pytest.mark.parametrize("size", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_title_rows_of_a_row_of_cards_end_at_the_same_height(browser, wall_app_url, size):
    """A card with a short line must not leave its title higher than its neighbour's: the title row sits at the foot."""
    context = browser.new_context(viewport=size)
    try:
        page = context.new_page()
        tiny_frames(page)
        page.goto(wall_app_url + "/search?q=you")
        wait_wall(page)
        blobs_shown(page)
        rows = page.evaluate(ROW_BOTTOMS)
        assert any(len(r) > 1 for r in rows), rows
        for bottoms in rows:
            assert len(set(bottoms)) == 1, rows
    finally:
        context.close()
