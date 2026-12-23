# ruff: noqa: F811
"""The results page keeps its history, its pictures and its requests in order: one entry per settled search, Back and the
back/forward cache, the warming poll, at most three frames in flight, and a newer search cancelling the older one."""
from __future__ import annotations

import contextlib
import re
import threading
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from plexiac.web import pages_search

from .conftest import wait_for_items
from .search_support import MAX_FRAMES_AT_ONCE, Held, Wire, blobs_shown, tiny_frames, wait_wall, wall_app_url  # noqa: F401  (wall_app_url is a fixture)

pytestmark = pytest.mark.browser

QUERY = "are you kidding"

SHOWS = """
window.__shows = [];
addEventListener('pageshow', (e) => window.__shows.push(e.persisted));
"""


def hist(page) -> int:
    return page.evaluate("history.length")


def query(page) -> str | None:
    """The q in the address, read from location itself (page.url can lag behind pushState)."""
    return page.evaluate("new URL(location.href).searchParams.get('q')")


def at_query(page, text: str | None) -> None:
    """The address carries `text` and so does the box. Back and Forward change the address at once and load the page
    for it a moment later, so the address alone can be read while the page before it is still on screen."""
    page.wait_for_function("""(t) => new URL(location.href).searchParams.get('q') === t
                                     && (document.querySelector('#q').value.trim() || null) === t""", arg=text)
    if text:
        wait_wall(page)


def retype(page, text: str, delay: int = 0) -> None:
    """Type `text` over what the box holds. The box is never empty on the way: emptied first, a pause before the first key
    longer than the typing delay sends the page to the start page, and the words go with it."""
    page.locator("#q").select_text()
    page.keyboard.type(text, delay=delay)


@pytest.fixture
def hold_search(monkeypatch):
    """`hold_search(text)`: from then on the server answers no search for `text` until the test is over; returns the list
    the held queries are added to. Held by the server and not by page.route: under load Chromium now and then sends an
    XHR past request interception, so the route never sees it and the answer arrives."""
    release = threading.Event()
    real = pages_search._view
    held: list[str] = []

    def hold(text: str) -> list[str]:
        def view(request, q, *args, **kwargs):
            if q == text:
                held.append(q)
                release.wait(30)
            return real(request, q, *args, **kwargs)
        monkeypatch.setattr(pages_search, "_view", view)
        return held

    yield hold
    release.set()


def press_enter(page) -> None:
    """Enter, then wait until the answer to that submit (a request without `prefix`) has arrived and been swapped in."""
    page.evaluate("""() => {
      window.__entered = false;
      document.body.addEventListener('htmx:afterSettle', (e) => {
        if (!e.detail.pathInfo.finalRequestPath.includes('prefix=1')) window.__entered = true;
      });
    }""")
    page.keyboard.press("Enter")
    page.wait_for_function("() => window.__entered")
    # The page writes its history entry when it swaps the answer in. The address carrying what the box holds is the
    # proof that it has.
    page.wait_for_function("""() => (document.querySelector('#q').value.trim() || null)
                                    === new URL(location.href).searchParams.get('q')""")
    wait_wall(page)


# ---- pictures ------------------------------------------------------------------------------------------------------

def test_typing_asks_for_no_frame_of_a_list_that_is_replaced(page_wide, app_url):
    page = page_wide
    wire = Wire(page)
    tiny_frames(page)
    page.clock.install()
    page.goto(app_url + "/search?q=zzqq")
    # Frames start once the results have been still for 300 ms, and an intermediate list on a slow runner can be: the
    # page's clock is held, and moved only far enough for each search to be sent (180 ms after the last key). Held before
    # the box is emptied, or the empty box would be acted on and leave for the start page.
    page.clock.pause_at(page.evaluate("Date.now()") + 1000)
    page.locator("#q").fill("")
    lists: list[str] = []
    page.on("request", lambda r: lists.append(r.url) if re.search(r"/search\?", r.url) and "prefix=1" in r.url else None)
    for chunk, expected in (("are you k", "are you k"), ("idd", "are you kidd"), ("ing", QUERY)):
        with page.expect_response(lambda r, e=expected: "/search?" in r.url and parse_qs(urlsplit(r.url).query).get("q") == [e]):
            page.keyboard.type(chunk, delay=0)
            page.clock.run_for(200)
        page.wait_for_function("(q) => new URL(location.href).searchParams.get('q') === q", arg=expected)
    page.clock.resume()
    at_query(page, QUERY)                           # the answer is swapped in, not only received
    assert len(lists) >= 2, "the test did not search more than once"
    hrefs = page.locator("#wall .hit a.go").evaluate_all("(a) => a.map((x) => x.getAttribute('href'))")
    items_now = {re.search(r"/edit/(\d+)", h).group(1) for h in hrefs}
    items_asked = {parse_qs(urlsplit(u).query)["item"][0] for u in wire.started}
    assert items_asked <= items_now, f"frames were requested for results that are gone: {items_asked - items_now}"
    assert wire.peak <= MAX_FRAMES_AT_ONCE and wire.refused == [] and wire.failed == []
    blobs_shown(page)


def test_twelve_keys_with_no_delay_start_no_frame_before_the_list_settles(page_wide, app_url):
    page = page_wide
    wire = Wire(page)
    tiny_frames(page)
    page.goto(app_url + "/search?q=zzqq")
    retype(page, "are you kidd", delay=0)
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'are you kidd'")
    wait_wall(page)
    blobs_shown(page)
    hrefs = page.locator("#wall .hit a.go").evaluate_all("(a) => a.map((x) => x.getAttribute('href'))")
    items_now = {re.search(r"/edit/(\d+)", h).group(1) for h in hrefs}
    items_asked = {parse_qs(urlsplit(u).query)["item"][0] for u in wire.started}
    assert items_asked <= items_now
    assert len(wire.started) <= len(items_now)        # one request per final result at most, none for abandoned lists
    assert wire.peak <= MAX_FRAMES_AT_ONCE and wire.refused == [] and wire.failed == []


def test_exactly_three_frames_are_in_flight_and_a_freed_slot_starts_the_next(page_wide, wall_app_url):
    page = page_wide
    wire = Wire(page)
    held = Held(page)
    page.set_viewport_size({"width": 1280, "height": 3000})     # every frame is near the viewport, so only the limit holds them
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    assert page.locator("#wall img").count() > 3, "the test needs more pictures than slots"
    held.until(lambda: len(held.pending) >= 3, "three frames in flight")
    held.release_one()
    held.until(lambda: held.seen >= 4, "the fourth frame to start once a slot was free")
    assert wire.peak == MAX_FRAMES_AT_ONCE, wire.peak
    for _ in range(40):                      # let the rest through, one at a time, as slots free up
        held.until(lambda: held.pending or len(wire.live) == 0, "a held frame or an idle page", 10)
        if not held.pending:
            break
        held.release_one()
    assert wire.peak == MAX_FRAMES_AT_ONCE


def test_a_page_restored_from_the_cache_gives_its_frame_slots_back(page_wide, app_url):
    """A load frozen with the page may never finish; on a cache restore every slot is freed and the frames are asked for
    again. The restore is simulated with the event the browser fires for it."""
    page = page_wide
    held = Held(page)
    page.goto(app_url + "/search?q=the")
    wait_wall(page)
    held.until(lambda: len(held.pending) >= 3, "three frames in flight")
    first_round = held.seen
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
    held.until(lambda: held.seen >= first_round + 3, "the frames to be asked for again")


def test_a_refused_frame_waits_for_retry_after_then_stays_a_tinted_box(page_wide, app_url):
    page = page_wide
    count = {"n": 0}

    def busy(route):
        count["n"] += 1
        route.fulfill(status=429, headers={"Retry-After": "0"}, body="busy")

    page.route("**/api/frame*", busy)
    page.goto(app_url + "/search?q=kidding")
    wait_wall(page)
    cells = page.locator("#wall .hit").count()
    page.wait_for_function(
        "(n) => performance.getEntriesByType('resource').filter((e) => e.name.includes('/api/frame')).length >= n",
        arg=cells * 4)
    page.wait_for_load_state("networkidle")
    assert count["n"] == cells * 4          # the first try and three retries, then the placeholder stays
    assert page.locator("#wall img[src^='blob:']").count() == 0
    assert page.locator("#wall img").first.is_visible()
    problems = page.guard.problems
    assert problems and all("429" in p for p in problems), problems
    problems.clear()


# ---- history -------------------------------------------------------------------------------------------------------

def test_a_settled_search_is_one_entry_and_back_steps_over_searches(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=zzqq")
    page.goto(app_url + "/")
    start = hist(page)
    page.locator("#q").click()
    page.keyboard.type("harbor", delay=20)
    page.keyboard.press("Enter")
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'harbor'")
    wait_wall(page)
    assert hist(page) == start + 1, "the Enter on the start page is one new entry"
    retype(page, "glove", delay=20)
    at_query(page, "glove")
    assert hist(page) == start + 2, "the first typed change after a load is one new entry"
    press_enter(page)
    assert hist(page) == start + 2, "Enter settles the entry it is on"
    page.go_back()
    at_query(page, "harbor")
    assert page.locator("#q").input_value() == "harbor"
    page.go_back()
    at_query(page, None)
    assert page.evaluate("location.pathname") == "/" and page.locator("#q").input_value() == ""
    page.go_forward()
    at_query(page, "harbor")
    assert hist(page) == start + 2


def search_from_start(page, app_url: str, text: str = "harbor") -> int:
    """A page before the start page, the start page, then a search by Enter. Returns the history length on the start page."""
    page.goto(app_url + "/search?q=kidding")
    page.goto(app_url + "/")
    start = hist(page)
    page.locator("#q").click()
    page.keyboard.type(text, delay=0)
    page.keyboard.press("Enter")
    at_query(page, text)                              # the results page is loaded and drawn, not only addressed
    return start


def empty_the_box(page) -> None:
    page.locator("#q").fill("")
    page.wait_for_function("() => location.pathname === '/' && document.querySelector('#q').value === ''")
    page.locator(".start h1").wait_for(state="visible")


def test_emptying_the_box_after_a_search_from_start_needs_one_back(page_wide, app_url):
    page = page_wide
    start = search_from_start(page, app_url)
    empty_the_box(page)
    assert hist(page) == start + 1, "the start page is the entry below; going back to it is not a new entry"
    page.go_back()
    at_query(page, "kidding")                            # one press of Back leaves the start page for the page before it


def test_after_a_reload_of_a_later_search_emptying_the_box_lands_on_start(page_wide, app_url):
    """Some browsers keep the start page as the referrer across a reload, but the entry below a later search is an older
    search. The referrer is pinned here so every engine proves that case."""
    page = page_wide
    search_from_start(page, app_url)
    retype(page, "glove", delay=20)
    at_query(page, "glove")
    page.add_init_script("Object.defineProperty(Document.prototype, 'referrer', { get: () => location.origin + '/' });")
    page.reload()
    at_query(page, "glove")
    empty_the_box(page)                                  # waits for the start page, not for "harbor"
    page.go_back()
    at_query(page, "harbor")


@pytest.mark.parametrize("how", ["reload", "typed-then-back"])
def test_the_first_search_still_knows_the_start_page_is_below_it(page_wide, app_url, how):
    page = page_wide
    search_from_start(page, app_url)
    if how == "reload":
        page.reload()
    else:
        retype(page, "glove", delay=20)
        at_query(page, "glove")
        page.go_back()
    at_query(page, "harbor")
    empty_the_box(page)
    page.go_back()
    at_query(page, "kidding")                            # not a second copy of the start page


def test_emptying_the_box_after_typing_more_replaces_the_entry_as_before(page_wide, app_url):
    """Once the person has typed on the results page a new entry sits above the first one: the page below is a search,
    not the start page, so it must not be walked back to."""
    page = page_wide
    start = search_from_start(page, app_url)
    retype(page, "glove", delay=20)
    at_query(page, "glove")
    assert hist(page) == start + 2
    empty_the_box(page)
    assert hist(page) == start + 2, "the typed entry was replaced by the start page"
    page.go_back()
    at_query(page, "harbor")


def test_emptying_the_box_on_a_results_page_with_no_start_below_lands_on_start(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    page.goto(app_url + "/search?q=harbor")           # a bookmarked or shared results page: what is below is another search
    at_query(page, "harbor")
    start = hist(page)
    empty_the_box(page)
    assert hist(page) == start, "the entry was replaced, none added"
    page.go_back()
    at_query(page, "kidding")


# What htmx says about its requests, and any error box, told to the console so it is heard from a page that is being left.
REPORTS = """
addEventListener('DOMContentLoaded', () => {
  for (const name of ['sendError', 'sendAbort']) document.body.addEventListener('htmx:' + name, () => console.log('saw ' + name));
  new MutationObserver(() => { if (document.querySelector('#results [role=alert]')) console.log('saw errorbox'); })
    .observe(document.body, {childList: true, subtree: true});
});
"""


def test_back_while_a_search_loads_ends_the_request_and_shows_no_error(page_wide, app_url, hold_search):
    """Each search is a history entry in one document and Back loads the page again. The request still in flight must be
    ended by the page (an abort): left to the browser, WebKit reports it as a failure and the page being left shows
    "Could not reach the server"."""
    page = page_wide
    page.add_init_script(REPORTS)
    saw: list[str] = []
    page.on("console", lambda m: saw.append(m.text) if m.text.startswith("saw ") else None)
    page.goto(app_url + "/")
    page.locator("#q").click()
    page.keyboard.type("harbor", delay=20)
    page.keyboard.press("Enter")
    at_query(page, "harbor")
    retype(page, "glove", delay=20)
    at_query(page, "glove")
    held = hold_search("glove")
    page.keyboard.press("Enter")
    wait_for_items(page, held)
    saw.clear()                                  # typing replaces its own requests; only what Back does counts
    page.go_back()
    at_query(page, "harbor")
    wait_for_items(page, saw)
    assert saw == ["saw sendAbort"], saw


# As the page goes, what is on it: the error box, and whether any result is shown. Kept in sessionStorage for the next page
# to read: what a page says while it is being unloaded does not reach the test from every engine.
LEFT_WITH = """
addEventListener('pagehide', () => sessionStorage.setItem('left',
  'box=' + !!document.querySelector('#results [role=alert]')
  + ' results=' + ([...document.querySelectorAll('#wall .hit')].some((e) => e.offsetParent) ? 'shown' : 'gone')));
"""


@pytest.mark.parametrize("step", ["back", "forward"])
def test_back_or_forward_to_another_page_while_a_search_loads_leaves_no_error_box(page_wide, app_url, step, hold_search):
    """Back and Forward to another document give the page no moment to end its request first, and WebKit reports the
    request it then ends itself as a network failure. The page being left must not keep "Could not reach the server"."""
    page = page_wide
    tiny_frames(page)
    page.add_init_script(LEFT_WITH)
    page.goto(app_url + "/search?q=harbor")
    wait_wall(page)
    page.goto(app_url + "/search?q=kidding")
    wait_wall(page)
    if step == "forward":
        page.go_back()
        at_query(page, "harbor")
    held = hold_search("glove")
    page.locator("#q").fill("glove")
    wait_for_items(page, held)
    page.evaluate("sessionStorage.removeItem('left')")
    if step == "back":
        page.go_back()
        at_query(page, "harbor")
    else:
        page.go_forward()
        at_query(page, "kidding")
    assert page.evaluate("sessionStorage.getItem('left')") == "box=false results=shown"
    # WebKit's htmx logs the request it could not send; that line is the browser ending it, and nothing else is let by.
    page.guard.problems[:] = [p for p in page.guard.problems if "htmx:sendError" not in p]


def test_a_new_search_with_the_same_count_is_still_announced(page_wide, app_url):
    """"the" and "THE" are two searches (two addresses) with the same words on the screen; the second answer must reach
    the live region too."""
    page = page_wide
    tiny_frames(page)
    page.goto(app_url + "/search?q=the")
    wait_wall(page)
    said = page.locator("#results [data-announce]").first.inner_text()
    assert re.fullmatch(r"[\d,]+ titles", said), said
    page.evaluate("""() => {
      window.__live = [];
      const live = document.getElementById('live');
      new MutationObserver(() => { if (live.textContent) window.__live.push(live.textContent); })
        .observe(live, {childList: true, characterData: true, subtree: true});
    }""")
    for text in ("THE", "the", "The"):
        page.evaluate("window.__live.length = 0")
        page.locator("#q").fill(text)
        press_enter(page)
        page.wait_for_function("(t) => window.__live.includes(t)", arg=said, timeout=5000)


def test_enter_before_the_results_arrive_is_one_entry_and_back_shows_the_page_before(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    wait_wall(page)
    start = hist(page)
    retype(page, "harbor", delay=0)
    press_enter(page)
    assert hist(page) == start + 1 and query(page) == "harbor"
    page.go_back()
    at_query(page, "kidding")
    assert page.locator("#q").input_value() == "kidding"


def test_enter_on_a_settled_identical_search_adds_nothing(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=harbor")
    wait_wall(page)
    start = hist(page)
    page.locator("#q").click()
    press_enter(page)
    assert hist(page) == start and query(page) == "harbor"


def test_typing_adds_one_entry_not_one_per_letter(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=harbor")
    wait_wall(page)
    start = hist(page)
    retype(page, "kidding", delay=15)
    at_query(page, "kidding")
    assert hist(page) == start + 1, "a typed word is one entry, however many letters"


def test_a_filter_then_one_more_letter_gives_two_steps_back(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding&f.kind=episode")
    wait_wall(page)
    start = hist(page)
    page.locator("#q").click()
    page.keyboard.press("End")
    page.keyboard.type("s", delay=0)
    at_query(page, "kiddings")
    assert hist(page) == start + 1, "a change after a filter is a new entry"
    page.go_back()
    page.wait_for_function("() => location.search.includes('f.kind=')")
    at_query(page, "kidding")                       # Back reloads the page: the one on screen is the one being left
    expect(page.locator(".chips .chip")).to_have_count(1)
    assert page.locator('#search-form input[name="f.kind"]').count() == 1, "typing keeps the filter"


def test_back_after_a_quick_submit_returns_to_the_page_before_it(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    wait_wall(page)
    start = hist(page)
    page.locator("#q").select_text()
    page.locator("#q").press_sequentially("harbor", delay=0)
    press_enter(page)                                 # pressed before the live search could rewrite the address
    assert hist(page) == start + 1
    assert query(page) == "harbor"
    page.go_back()
    at_query(page, "kidding")
    assert page.locator("#q").input_value() == "kidding"


def test_back_and_forward_redraw_the_box_and_the_results(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    wait_wall(page)
    page.goto(app_url + "/search?q=seat")
    wait_wall(page)
    assert all("seat" in t.lower() for t in page.locator("#wall .line").all_inner_texts())
    page.go_back()
    at_query(page, "kidding")
    assert page.locator("#q").input_value() == "kidding"
    assert all("kidding" in t.lower() for t in page.locator("#wall .line").all_inner_texts())
    page.go_forward()
    at_query(page, "seat")


def test_a_filter_chip_removal_is_one_entry_and_back_restores_the_filter(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    wait_wall(page)
    unfiltered = page.locator("#wall .hit").count()
    page.goto(app_url + "/search?q=kidding&f.kind=episode")
    wait_wall(page)
    page.locator(".chips .chip").click()
    page.wait_for_function("() => !location.search.includes('f.kind')")
    expect(page.locator("#wall .hit")).to_have_count(unfiltered)
    page.go_back()
    page.wait_for_function("() => location.search.includes('f.kind=episode')")
    expect(page.locator(".chips .chip")).to_have_count(1)


def test_show_more_keeps_the_page_in_the_address_and_a_reload_redraws_every_page(page_wide, app_url, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 2)
    page = page_wide
    tiny_frames(page)
    page.goto(app_url + "/search?q=the")
    wait_wall(page)
    start = hist(page)
    assert page.locator("#wall .hit").count() == 2
    page.get_by_role("link", name="Show more").focus()
    page.keyboard.press("Enter")
    expect(page.locator("#wall .hit")).to_have_count(4)
    page.wait_for_function("() => location.search.includes('page=2')")
    assert hist(page) == start, "Show more rewrites the entry it is on"
    page.wait_for_function("() => document.activeElement === document.querySelectorAll('#wall .hit')[2].querySelector('a.go')")
    page.reload()
    wait_wall(page)
    assert page.locator("#wall .hit").count() == 4
    page.go_back()                       # to the entry before the search
    page.go_forward()
    wait_wall(page)
    assert page.locator("#wall .hit").count() == 4


# ---- the back/forward cache, the warming poll, cancellation -----------------------------------------------------------

def test_typing_after_back_from_the_editor_keeps_the_search_entry_the_person_left(bfcache_browser, app_url):
    """With the back/forward cache on, the page comes back with its module state; the entry it returns to is settled,
    so the next typed letter adds an entry instead of rewriting the one the person left."""
    context = bfcache_browser.new_context(viewport={"width": 1280, "height": 800})
    context.add_init_script(SHOWS)
    context.route("**/edit/**", lambda route: route.fulfill(status=200, content_type="text/html", body="<!doctype html><title>x</title>editor"))
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        page.goto(app_url + "/")
        page.locator("#q").click()
        page.keyboard.type("harbor", delay=10)
        page.keyboard.press("Enter")
        page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'harbor'")
        wait_wall(page)
        page.evaluate("window.__marker = 1")        # a restored page keeps it, a page loaded again has lost it
        page.locator("#wall .hit a.go").first.click()
        page.wait_for_function("() => location.pathname.startsWith('/edit/')")
        page.go_back(wait_until="commit")
        page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'harbor'")
        # the page is back (restored, or loaded again) once its pageshow has run; a restore says so with persisted
        page.wait_for_function("() => document.readyState === 'complete' && window.__shows.length > 0 && (!window.__marker || window.__shows.at(-1) === true)")
        left = "harbor"
        page.locator("#q").click()
        page.keyboard.press("End")
        if page.evaluate("window.__shows").pop() is not True:
            # This browser loaded the page again instead of restoring it. Put the page where a restore leaves it, an
            # entry still open from typing, then fire the event a restore fires.
            page.keyboard.type("x", delay=0)
            left = "harborx"
            page.wait_for_function("(q) => new URL(location.href).searchParams.get('q') === q", arg=left)
            page.evaluate("() => { dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true })); }")
        page.keyboard.type("s", delay=0)
        page.wait_for_function("(q) => new URL(location.href).searchParams.get('q') === q", arg=left + "s")
        page.go_back(wait_until="commit")
        page.wait_for_function("(q) => new URL(location.href).searchParams.get('q') === q", arg=left)
    finally:
        context.close()


def test_the_warming_poll_adds_no_history_entries(browser, warming_app_url):
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        page.goto(warming_app_url + "/search?q=harbor")
        expect(page.get_by_text("Starting the search")).to_be_visible()
        start = hist(page)
        page.wait_for_function(
            "(n) => performance.getEntriesByType('resource').filter((e) => e.name.includes('/search?q=harbor')).length >= n",
            arg=3, timeout=30_000)
        assert hist(page) == start
        assert page.locator("#wall").count() == 0
    finally:
        context.close()


def test_a_newer_search_cancels_the_older_request(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=harbor")
    wait_wall(page)
    held: list = []
    # htmx tells the page when it sends a request and when it cancels one. That is the same in every engine; the
    # browser's own report of a cancelled request is not (WebKit names no ERR_ABORTED for it), so the page keeps the
    # log: the address of each request sent, and the word "abort" each time one is cancelled.
    page.evaluate("""() => {
        window.__sent = [];
        document.body.addEventListener("htmx:beforeSend", (e) => {
            const info = e.detail.pathInfo || {};
            window.__sent.push(String(info.finalRequestPath || info.requestPath || "?"));
        });
        document.body.addEventListener("htmx:xhr:abort", () => window.__sent.push("abort"));
    }""")
    page.route("**/search?*prefix=1*", lambda route: held.append(route))
    retype(page, "ki", delay=0)
    deadline = 40
    while not held and deadline:
        page.wait_for_timeout(50)
        deadline -= 1
    assert held, "the first search never went out"
    page.keyboard.type("dd", delay=0)
    page.wait_for_function("() => window.__sent.includes('abort')")
    log = page.evaluate("() => window.__sent")
    assert "abort" in log, log
    before = [u for u in log[:log.index("abort")] if u != "abort"]
    # the request in flight when the first cancellation came was the search for "ki": the newer search replaced it
    assert before and re.search(r"[?&]q=ki(&|$)", before[-1]), log
    page.unroute("**/search?*prefix=1*")
    for route in held[1:]:
        with contextlib.suppress(Exception):        # a request the page already cancelled has no answer to give
            route.continue_()
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'kidd'")
    page.guard.problems.clear()


def test_a_show_more_answer_that_arrives_after_a_newer_search_is_not_drawn(page_wide, app_url, monkeypatch):
    monkeypatch.setattr(pages_search, "PAGE_SIZE", 2)
    page = page_wide
    tiny_frames(page)
    page.goto(app_url + "/search?q=the")
    wait_wall(page)
    held: list = []
    page.route("**/search?*page=2*", lambda route: held.append(route))
    page.get_by_role("link", name="Show more").click()
    deadline = 100
    while not held and deadline:
        page.wait_for_timeout(50)
        deadline -= 1
    assert held, "Show more never went out"
    hrefs = lambda: page.eval_on_selector_all("#wall .hit a.go", "(a) => a.map((x) => x.getAttribute('href'))")  # noqa: E731
    older = hrefs()
    retype(page, "harbor", delay=0)
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'harbor'")
    wait_wall(page)
    harbor = hrefs()
    page.unroute("**/search?*page=2*")
    for route in held:
        with contextlib.suppress(Exception):        # a request the page already cancelled has no answer to give
            route.continue_()
    page.wait_for_timeout(500)
    assert page.locator("#wall .hit").count() <= 2, "the older search's cells were drawn into the newer wall"
    assert hrefs() == harbor, "the wall changed after the held answer was released"
    assert not (set(older) - set(harbor)) & set(hrefs()), "a cell of the old answer is present"
    page.guard.problems.clear()


def test_a_failing_search_request_says_so_and_offers_try_again(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=harbor")
    wait_wall(page)
    page.route("**/search?*prefix=1*", lambda route: route.fulfill(status=500, body="no"))
    retype(page, "kidding", delay=0)
    expect(page.locator(".empty .none")).to_have_text("The search failed.")
    page.unroute("**/search?*prefix=1*")
    page.get_by_role("button", name="Try again").click()
    wait_wall(page)
    page.guard.problems.clear()          # the 500 was arranged


def test_there_are_no_console_errors_on_start_results_and_the_sheet(page_wide, app_url):
    page = page_wide
    tiny_frames(page)
    for path in ("/", "/search?q=kidding", "/search?q=flurbington", "/search?q=kidding&item=1"):
        page.goto(app_url + path)
        page.wait_for_load_state("networkidle")
    page.goto(app_url + "/search?q=kidding")
    wait_wall(page)
    page.get_by_role("link", name="Filter").click()
    expect(page.locator("#filter-sheet")).to_be_visible()
    page.keyboard.press("Escape")


# ---- a request that fails on the network ---------------------------------------------------------------------------

UNREACHABLE = "Could not reach the server."


def leave_and_restore(page, *events: str) -> None:
    """The events a browser fires around the back/forward cache, sent by hand: not every engine here keeps the page."""
    for name in events:
        page.evaluate("(n) => window.dispatchEvent(new PageTransitionEvent(n, { persisted: true }))", name)


def cut(page, text: str) -> str:
    """Make the search for `text` fail on the network; returns the pattern, to unroute it."""
    pattern = re.compile(rf"/search\?.*q={text}(&|$)")
    page.route(pattern, lambda route: route.abort())
    return pattern


def answer(page, text: str, html: str) -> None:
    """The search for `text` is answered with `html` in place of the results."""
    page.route(re.compile(rf"/search\?.*q={text}(&|$)"), lambda route: route.fulfill(content_type="text/html", body=html))


def only_network_errors(page) -> None:
    """What the browser and htmx log for a request cut on purpose; anything else still fails the test."""
    page.guard.problems[:] = [p for p in page.guard.problems
                              if not any(s in p for s in ("htmx:sendError", "Failed to load resource", "access control checks"))]


def search_page(page, app_url: str) -> None:
    tiny_frames(page)
    page.goto(app_url + "/search?q=harbor")
    wait_wall(page)


def test_a_network_failure_says_so_and_try_again_works(page_wide, app_url):
    page = page_wide
    search_page(page, app_url)
    pattern = cut(page, "glove")
    page.locator("#q").fill("glove")
    expect(page.locator("#results [role=alert]")).to_contain_text(UNREACHABLE)
    expect(page.locator("#wall")).to_be_hidden()
    page.unroute(pattern)
    page.get_by_role("button", name="Try again").click()
    at_query(page, "glove")
    expect(page.locator("#results [role=alert]")).to_have_count(0)
    only_network_errors(page)


def test_a_navigation_that_only_starts_leaves_the_error_up(page_wide, app_url):
    """beforeunload is not leaving: a navigation can be cancelled, or answered with no page."""
    page = page_wide
    search_page(page, app_url)
    cut(page, "glove")
    page.locator("#q").fill("glove")
    expect(page.locator("#results [role=alert]")).to_contain_text(UNREACHABLE)
    page.evaluate("window.dispatchEvent(new Event('beforeunload', { cancelable: true }))")
    expect(page.locator("#results [role=alert]")).to_contain_text(UNREACHABLE)
    only_network_errors(page)


def test_a_page_restored_after_a_failed_search_shows_its_own_query_and_asks_for_nothing(page_wide, app_url):
    """Once the error is taken back the results are the earlier ones, so the box goes back to their query. A new search
    here would drop the Forward history and replace what "Show more" had added."""
    page = page_wide
    search_page(page, app_url)
    pattern = cut(page, "glove")
    page.locator("#q").fill("glove")
    expect(page.locator("#results [role=alert]")).to_contain_text(UNREACHABLE)
    page.unroute(pattern)
    searches: list[str] = []
    page.on("request", lambda r: searches.append(r.url) if "/search?" in r.url else None)
    leave_and_restore(page, "pagehide", "pageshow")
    expect(page.locator("#q")).to_have_value("harbor")
    expect(page.locator("#results [role=alert]")).to_have_count(0)
    page.wait_for_timeout(600)                       # past the typing delay
    assert searches == []
    page.locator("#q").fill("glove")                 # the words that failed, typed again, are a new search
    at_query(page, "glove")
    only_network_errors(page)


def test_taking_the_error_back_keeps_the_servers_own_error(page_wide, app_url):
    page = page_wide
    search_page(page, app_url)
    answer(page, "kidding", '<div class="empty" role="alert"><p class="none">The server says no</p></div>')
    page.locator("#q").fill("kidding")
    expect(page.locator("#results [role=alert]")).to_contain_text("The server says no")
    cut(page, "glove")
    page.locator("#q").fill("glove")
    expect(page.locator("#results [role=alert]:visible")).to_contain_text(UNREACHABLE)
    leave_and_restore(page, "pagehide")
    expect(page.locator("#results [role=alert]:visible")).to_contain_text("The server says no")
    only_network_errors(page)


def test_the_warming_poll_does_not_overwrite_the_error_and_resumes_when_it_is_taken_back(page_wide, app_url):
    page = page_wide
    search_page(page, app_url)
    answer(page, "kidding", '<div class="empty" role="status" hx-get="/search?q=the" hx-trigger="load delay:2s" '
                            'hx-target="#results"><p class="none">Starting the search</p></div>')
    polls: list[str] = []
    page.on("request", lambda r: polls.append(r.url) if r.url.endswith("/search?q=the") else None)
    page.locator("#q").fill("kidding")
    expect(page.get_by_text("Starting the search")).to_be_visible()
    cut(page, "glove")
    page.locator("#q").fill("glove")
    expect(page.locator("#results [role=alert]")).to_contain_text(UNREACHABLE)
    page.wait_for_timeout(2500)                      # past the poll's delay
    assert polls == []
    expect(page.locator("#results [role=alert]")).to_contain_text(UNREACHABLE)
    leave_and_restore(page, "pagehide")              # taken back, not restored: the poll is all that can run
    wait_for_items(page, polls)
    only_network_errors(page)


def test_a_warming_poll_already_on_its_way_does_not_overwrite_the_error(page_wide, app_url):
    page = page_wide
    search_page(page, app_url)
    answer(page, "kidding", '<div class="empty" role="status" hx-get="/search?q=the" hx-trigger="load" '
                            'hx-target="#results"><p class="none">Starting the search</p></div>')
    held: list = []
    page.route(lambda u: u.endswith("/search?q=the"), held.append)
    page.locator("#q").fill("kidding")
    wait_for_items(page, held)
    cut(page, "glove")
    page.locator("#q").fill("glove")
    expect(page.locator("#results [role=alert]")).to_contain_text(UNREACHABLE)
    with contextlib.suppress(Exception):             # an ended request may refuse its answer
        held[0].fulfill(content_type="text/html", body='<p class="none">Late answer</p>')
    page.wait_for_timeout(500)
    expect(page.locator("#results [role=alert]")).to_contain_text(UNREACHABLE)
    only_network_errors(page)
