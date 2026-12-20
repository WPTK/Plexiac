"""Search page, round two: thumbnails wait for the results to settle, one Enter is one history entry, the empty state
says it once and a keyboard user can skip the filters."""
from __future__ import annotations

import re
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.browser

QUERY = "are you kidding"
MAX_FRAMES_AT_ONCE = 3      # thumbs.js MAX_IN_FLIGHT
TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360f8ffff3f0005fe02fea7"
    "35816a0000000049454e44ae426082")


def tiny_frames(page) -> None:
    """Answer every /api/frame with a fixed one-pixel picture: a test about scheduling must not wait for real renders."""
    page.route("**/api/frame*", lambda route: route.fulfill(status=200, content_type="image/png", body=TINY_PNG))


def blobs_shown(page, minimum: int = 1) -> None:
    page.wait_for_function(
        "(n) => document.querySelectorAll('#results img[src^=\"blob:\"]').length >= n", arg=minimum, timeout=60_000)


class Wire:
    """Watches /api/frame as the browser sends it: every request, the most at one time, refusals and real failures
    (a request the page cancelled itself is not a failure)."""

    def __init__(self, page) -> None:
        self.started: list[str] = []
        self.live: set[str] = set()
        self.peak = 0
        self.refused: list[str] = []
        self.failed: list[str] = []
        page.on("request", self._start)
        page.on("requestfinished", self._end)
        page.on("requestfailed", self._fail)
        page.on("response", self._response)

    def _start(self, request) -> None:
        if "/api/frame" in request.url:
            self.started.append(request.url)
            self.live.add(request.url)
            self.peak = max(self.peak, len(self.live))

    def _end(self, request) -> None:
        self.live.discard(request.url)

    def _fail(self, request) -> None:
        self.live.discard(request.url)
        if "ERR_ABORTED" not in (request.failure or "") and "/api/frame" in request.url:
            self.failed.append(f"{request.url}: {request.failure}")

    def _response(self, response) -> None:
        if response.status >= 400:
            self.refused.append(f"{response.status} {response.url}")


def wait_list(page) -> None:
    page.locator("#results li.hit").first.wait_for(state="visible")


def frame_keys(urls) -> set[str]:
    out = set()
    for u in urls:
        q = parse_qs(urlsplit(u).query)
        out.add(f"{q['item'][0]}@{q['t'][0]}")
    return out


def test_typing_asks_for_no_thumbnail_of_a_list_that_is_replaced(page_wide, app_url):
    page = page_wide
    wire = Wire(page)
    tiny_frames(page)
    page.goto(app_url + "/search")
    page.locator("#q").click()
    lists: list[str] = []
    page.on("request", lambda r: lists.append(r.url) if re.search(r"/search\?", r.url) and "prefix=1" in r.url else None)
    # three bursts with no delay between keys; each list is swapped in before the next burst starts
    for chunk, expected in (("are you k", "are you k"), ("idd", "are you kidd"), ("ing", QUERY)):
        with page.expect_response(lambda r, e=expected: "/search?" in r.url and parse_qs(urlsplit(r.url).query).get("q") == [e]):
            page.keyboard.type(chunk, delay=0)
    wait_list(page)
    assert len(lists) >= 2, "the test did not search more than once"
    final = page.locator("#results img").evaluate_all("(imgs) => imgs.map((i) => i.currentSrc || i.getAttribute('data-src'))")
    # shown pictures are blobs once loaded; the requests that went out must all be for the final list's items
    hits = page.locator("#results li.hit").evaluate_all(
        "(l) => l.map((h) => (h.querySelector('[data-hit-link]').href))")
    items_now = {re.search(r"/scene/(\d+)", h).group(1) for h in hits}
    items_asked = {parse_qs(urlsplit(u).query)["item"][0] for u in wire.started}
    assert items_asked <= items_now, f"pictures were requested for results that are gone: {items_asked - items_now}"
    assert wire.peak <= MAX_FRAMES_AT_ONCE
    assert wire.refused == [] and wire.failed == []
    assert final
    blobs_shown(page)


def test_twelve_keys_with_no_delay_start_no_thumbnail_before_the_list_settles(page_wide, app_url):
    page = page_wide
    wire = Wire(page)
    tiny_frames(page)
    page.goto(app_url + "/search")
    page.locator("#q").click()
    page.keyboard.type("are you kidd", delay=0)       # twelve keys, one at a time, no pause
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'are you kidd'")
    wait_list(page)
    blobs_shown(page)
    items_now = {re.search(r"/scene/(\d+)", h).group(1) for h in page.locator("#results li.hit [data-hit-link]").evaluate_all("(a) => a.map((x) => x.href)")}
    items_asked = {parse_qs(urlsplit(u).query)["item"][0] for u in wire.started}
    assert items_asked <= items_now
    assert len(wire.started) <= len(items_now)        # one request per final result at most, none for abandoned lists
    assert wire.peak <= MAX_FRAMES_AT_ONCE and wire.refused == [] and wire.failed == []


class Held:
    """Holds every /api/frame request until the test lets it go, so how many are open at once is the page's own choice."""

    def __init__(self, page) -> None:
        self.page = page
        self.pending: list = []
        self.seen = 0
        page.route("**/api/frame*", self._hold)

    def _hold(self, route) -> None:
        self.seen += 1
        self.pending.append(route)

    def until(self, condition, what: str, seconds: float = 30) -> None:
        """Let the page run until `condition()` holds (a poll of the event loop, not a fixed wait)."""
        deadline = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < deadline, f"timed out waiting for {what}: seen {self.seen}, held {len(self.pending)}"
            self.page.wait_for_timeout(20)

    def release_one(self) -> None:
        self.pending.pop(0).fulfill(status=200, content_type="image/png", body=TINY_PNG)


def test_exactly_three_thumbnails_are_in_flight_and_a_freed_slot_starts_the_next(page_wide, app_url):
    page = page_wide
    wire = Wire(page)
    held = Held(page)
    page.set_viewport_size({"width": 1280, "height": 3000})     # every picture is near the viewport, so only the limit holds them
    page.goto(app_url + "/search?q=the")
    wait_list(page)
    assert page.locator("#results img").count() > 3, "the test needs more pictures than slots"
    held.until(lambda: len(held.pending) >= 3, "three pictures in flight")
    held.release_one()
    held.until(lambda: held.seen >= 4, "the fourth picture to start once a slot was free")
    assert wire.peak == MAX_FRAMES_AT_ONCE, wire.peak
    for _ in range(40):                      # let the rest through, one at a time, as slots free up
        held.until(lambda: held.pending or len(wire.live) == 0, "a held picture or an idle page", 10)
        if not held.pending:
            break
        held.release_one()
    assert wire.peak == MAX_FRAMES_AT_ONCE


def test_a_page_restored_from_the_cache_gives_its_picture_slots_back(page_wide, app_url):
    """A load frozen with the page may never finish; on a cache restore every slot is freed and the pictures are
    asked for again. The restore is simulated with the event the browser fires for it."""
    page = page_wide
    held = Held(page)
    page.goto(app_url + "/search?q=the")
    wait_list(page)
    held.until(lambda: len(held.pending) >= 3, "three pictures in flight")
    first_round = held.seen
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
    held.until(lambda: held.seen >= first_round + 3, "the pictures to be asked for again")


def test_a_refused_thumbnail_waits_for_retry_after_then_leaves_the_placeholder(page_wide, app_url):
    page = page_wide
    count = {"n": 0}

    def busy(route):
        count["n"] += 1
        route.fulfill(status=429, headers={"Retry-After": "0"}, body="busy")

    page.route("**/api/frame*", busy)
    page.goto(app_url + "/search?q=kidding")
    page.locator("#results li.hit").first.wait_for(state="visible")
    hits = page.locator("#results li.hit").count()
    # every picture is tried four times at most (the first try and three retries), then it stays a placeholder
    page.wait_for_function(
        "(n) => performance.getEntriesByType('resource').filter((e) => e.name.includes('/api/frame')).length >= n",
        arg=hits * 4)
    page.wait_for_load_state("networkidle")
    assert count["n"] == hits * 4
    assert page.locator("#results img[src^='blob:']").count() == 0
    assert page.locator("#results img").first.is_visible()
    problems = page.guard.problems
    assert problems and all("429" in p for p in problems), problems     # the refusals the test arranged, nothing else
    problems.clear()


def hist(page) -> int:
    return page.evaluate("history.length")


def press_enter(page) -> None:
    """Enter, then wait until the answer to that submit (a request without `prefix`) has arrived and been swapped in."""
    with page.expect_response(lambda r: "/search?" in r.url and "prefix=1" not in r.url and r.request.method == "GET"):
        page.keyboard.press("Enter")
    wait_list(page)


def at_query(page, text: str) -> None:
    page.wait_for_function("(t) => new URL(location.href).searchParams.get('q') === t", arg=text)
    wait_list(page)


def query(page) -> str | None:
    """The q in the address, read from location itself (page.url can lag behind pushState)."""
    return page.evaluate("new URL(location.href).searchParams.get('q')")


def at_address(page, text: str | None) -> None:
    """Wait until the address holds `text` as its query (None: no query), then until that page's results are drawn."""
    page.wait_for_function("(t) => new URL(location.href).searchParams.get('q') === t", arg=text)
    if text:
        wait_list(page)
        assert page.locator("#q").input_value() == text


def test_a_settled_search_is_one_entry_and_back_steps_over_searches(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/")
    start = hist(page)
    page.locator("#q").click()
    page.keyboard.type("harbor", delay=20)
    at_query(page, "harbor")
    assert hist(page) == start + 1, "the first typed change after a load is one new entry"
    press_enter(page)
    assert hist(page) == start + 1, "Enter settles the entry it is on"
    page.locator("#q").fill("")
    page.keyboard.type("glove", delay=20)
    at_query(page, "glove")
    assert hist(page) == start + 2
    press_enter(page)
    assert hist(page) == start + 2
    page.go_back()
    at_address(page, "harbor")
    page.go_back()
    page.wait_for_function("() => !new URL(location.href).searchParams.get('q')")
    assert page.locator("#q").input_value() == ""
    page.go_forward()
    at_address(page, "harbor")
    assert hist(page) == start + 2


def test_enter_before_the_results_arrive_is_one_entry_and_back_shows_the_page_before(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/")
    start = hist(page)
    page.locator("#q").click()
    page.keyboard.type("harbor", delay=0)
    press_enter(page)
    assert hist(page) == start + 1
    assert query(page) == "harbor"
    page.go_back()
    page.wait_for_function("() => !new URL(location.href).searchParams.get('q')")
    assert page.locator("#q").input_value() == ""


def test_enter_on_a_settled_identical_search_adds_nothing(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=harbor")
    wait_list(page)
    start = hist(page)
    page.locator("#q").click()
    press_enter(page)
    assert hist(page) == start
    assert query(page) == "harbor"


def test_a_filter_then_one_more_letter_gives_two_steps_back(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    wait_list(page)
    page.evaluate("document.querySelector('#facet-rail details[data-facet=\"show\"]').open = true")
    unfiltered = page.locator("#results li.hit").count()
    page.locator("#facet-rail label.facet-option[data-label='second shift']").click()
    page.wait_for_function("() => location.search.includes('f.show=')")
    expect(page.locator("#results li.hit")).to_have_count(1)
    start = hist(page)
    page.locator("#q").click()
    page.keyboard.press("End")
    page.keyboard.type("s", delay=0)
    at_query(page, "kiddings")
    assert hist(page) == start + 1, "a change after a filter is a new entry"
    page.go_back()
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'kidding' && location.search.includes('f.show=')")
    expect(page.locator("#results li.hit")).to_have_count(1)
    page.go_back()
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'kidding' && !location.search.includes('f.show=')")
    expect(page.locator("#results li.hit")).to_have_count(unfiltered)


def test_back_after_a_quick_submit_returns_to_the_page_before_it(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    wait_list(page)
    start = hist(page)
    page.locator("#q").fill("")
    page.locator("#q").press_sequentially("harbor", delay=0)
    press_enter(page)                                 # pressed before the live search could rewrite the address
    assert hist(page) == start + 1
    assert parse_qs(urlsplit(page.url).query).get("q") == ["harbor"]
    page.go_back()
    page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'kidding'")
    wait_list(page)
    assert page.locator("#q").input_value() == "kidding"


def test_a_keyboard_user_can_skip_the_filters_and_land_on_the_results(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    wait_list(page)
    page.locator(".search-submit").focus()
    page.keyboard.press("Tab")                         # the very next stop after the search button
    link = page.locator("a.skip-link", has_text="Skip to results")
    expect(link).to_be_focused()
    assert link.bounding_box()["y"] >= 0                # on screen while it has focus
    page.keyboard.press("Enter")
    expect(page.locator("#results")).to_be_focused()
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.closest('#results') !== null")


def test_an_empty_search_says_nothing_found_once_and_offers_no_apply_button(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=zzqxv+blorptangle")
    page.locator("#results .empty").wait_for(state="visible")
    page.locator("#q").focus()
    page.keyboard.type("x")                            # a swap of the facet panel must not bring the button back
    page.wait_for_load_state("networkidle")
    page.locator("#results .empty").wait_for(state="visible")
    assert page.get_by_text("Nothing found").count() == 1
    expect(page.get_by_role("button", name="Apply filters")).to_have_count(0)
