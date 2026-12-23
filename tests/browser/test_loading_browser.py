# ruff: noqa: F811  (the fixtures imported below from other test modules are used by name, which ruff reads as a redefinition)
"""The waiting state of every picture box (one mechanism: aria-busy on the box, data-failed on a picture that could not
load) in a real browser. The answers are held back with page.route, so nothing here waits on the clock of a real render."""
from __future__ import annotations

import base64
import re

import pytest
from playwright.sync_api import expect

from .conftest import PHONE
from .pages_saved import base_of, clear, go, make, seed
from .search_support import wait_wall, wall_app_url  # noqa: F401  (wall_app_url is a fixture)
from .test_saved_browser import saved_app_url  # noqa: F401  (a fixture)

pytestmark = pytest.mark.browser

BACKGROUND = "(el) => getComputedStyle(el).backgroundColor"
LATE = 60_000          # a real render of the demo file can take a while on a busy machine
OPACITY = "(el) => Number(getComputedStyle(el).opacity)"


PICTURE = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAYAAACp8Z5+AAAAEklEQVR4nGM4YWPzHxkzkC4AAME4I/F4m3AdAAAAAElFTkSuQmCC")


class Hold:
    """Holds every request that matches `pattern` until `release()`, then answers it, and every later one, with a small
    picture. The answers are stand-ins on purpose: these tests are about what the page shows while it waits, so they
    must not depend on how fast a real render is on a busy machine."""

    def __init__(self, page, pattern: str, *, open: bool = False) -> None:
        self.held, self.open = [], open
        page.route(pattern, self.hold)

    def hold(self, route) -> None:
        if self.open:
            self.answer(route)
        else:
            self.held.append(route)

    @staticmethod
    def answer(route) -> None:
        route.fulfill(status=200, content_type="image/png", body=PICTURE)

    def release(self) -> None:
        self.open = True
        held, self.held = self.held, []
        for route in held:
            self.answer(route)


def wait_for_picture(page) -> None:
    """The finished picture from the server is on screen (a real render can take a while on a busy machine)."""
    page.wait_for_function(
        "() => { const i = document.getElementById('pic'); return i.src.startsWith('blob:') && i.complete && i.naturalWidth > 1; }",
        timeout=LATE)


def slow_decode(page, ms: int = 1500) -> None:
    """Picture decoding takes `ms` longer: the stage is only done once the page has decoded the picture, which a fast
    machine hides. A test that reads the stage too early then reads it still busy."""
    page.add_init_script(
        "const decode = HTMLImageElement.prototype.decode;"
        f"HTMLImageElement.prototype.decode = function () {{ return decode.call(this).then((v) => new Promise((r) => setTimeout(() => r(v), {ms}))); }};")


def open_editor(page, base: str, t: int = 5000) -> None:
    Hold(page, "**/api/meme", open=True)
    page.goto(f"{base}/edit/1?t={t}", wait_until="domcontentloaded")
    page.locator("#script button").first.wait_for(timeout=LATE)
    wait_for_picture(page)


def forgive_failed(page) -> None:
    """The requests this test made fail on purpose, and the browser logs each one as a failed load. Only those messages
    go: any other console fault the test caused stays and fails it."""
    page.guard.problems[:] = [p for p in page.guard.problems if "Failed to load resource" not in p]


def test_the_stage_shows_it_is_waiting_for_the_first_picture(page_phone, app_url):
    page = page_phone
    hold = Hold(page, "**/api/meme")
    page.goto(f"{app_url}/edit/1?t=5000", wait_until="domcontentloaded")
    figure = page.locator("figure.pic")
    expect(figure).to_have_attribute("aria-busy", "true")
    waiting = figure.evaluate(BACKGROUND)
    hold.release()
    wait_for_picture(page)
    expect(figure).not_to_have_attribute("aria-busy", "true", timeout=LATE)
    assert figure.evaluate(BACKGROUND) != waiting, "the tint is the waiting look only"


def test_the_waiting_tint_is_lighter_than_the_picture_backdrop(page_phone, app_url):
    """One case: the backdrop and the tint are the same colours in every theme."""
    page = page_phone
    hold = Hold(page, "**/api/meme")
    page.goto(f"{app_url}/edit/1?t=5000", wait_until="domcontentloaded")
    figure = page.locator("figure.pic")
    expect(figure).to_have_attribute("aria-busy", "true")
    tint = [float(v) for v in re.findall(r"[\d.]+", figure.evaluate(BACKGROUND))[:3]]
    hold.release()
    expect(figure).not_to_have_attribute("aria-busy", "true", timeout=LATE)
    backdrop = [float(v) for v in re.findall(r"[\d.]+", figure.evaluate(BACKGROUND))[:3]]
    assert sum(tint) > sum(backdrop), "the waiting tint is lighter than the picture backdrop it gives way to"


def test_a_step_dims_the_old_frame_until_the_new_one_arrives(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    figure, picture = page.locator("figure.pic"), page.locator("#pic")
    hold = Hold(page, "**/api/meme")
    page.locator("[data-step='1']").first.click()
    expect(figure).to_have_attribute("aria-busy", "true")
    page.wait_for_function("() => Number(getComputedStyle(document.getElementById('pic')).opacity) < 1", timeout=LATE)
    hold.release()
    expect(figure).not_to_have_attribute("aria-busy", "true", timeout=LATE)
    page.wait_for_function("() => Number(getComputedStyle(document.getElementById('pic')).opacity) === 1", timeout=LATE)
    assert picture.evaluate(OPACITY) == 1


def test_a_caption_change_marks_the_stage_busy_until_the_new_picture(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    figure = page.locator("figure.pic")
    hold = Hold(page, "**/api/meme")
    page.locator("#caption").fill("something else")
    expect(figure).to_have_attribute("aria-busy", "true")
    hold.release()
    expect(figure).not_to_have_attribute("aria-busy", "true", timeout=LATE)


def test_the_waiting_box_is_still_under_reduced_motion(browser, app_url):
    context = browser.new_context(viewport=PHONE, reduced_motion="reduce")
    page = context.new_page()
    try:
        hold = Hold(page, "**/api/meme")
        page.goto(f"{app_url}/edit/1?t=5000", wait_until="domcontentloaded")
        figure = page.locator("figure.pic")
        expect(figure).to_have_attribute("aria-busy", "true")
        assert figure.evaluate("(el) => getComputedStyle(el).animationName") == "none"
        assert figure.evaluate("(el) => el.getAnimations().length") == 0
        hold.release()
    finally:
        context.close()


def test_without_script_the_stage_is_never_marked_busy(browser, app_url):
    context = browser.new_context(viewport=PHONE, java_script_enabled=False)
    page = context.new_page()
    try:
        page.goto(f"{app_url}/edit/1?t=5000", wait_until="domcontentloaded")
        assert page.locator("figure.pic[aria-busy]").count() == 0, "nothing would ever clear it for a screen reader"
    finally:
        context.close()


def test_a_step_does_not_dim_the_old_frame_under_reduced_motion(browser, app_url):
    context = browser.new_context(viewport=PHONE, reduced_motion="reduce")
    page = context.new_page()
    try:
        open_editor(page, app_url)
        hold = Hold(page, "**/api/meme")
        page.locator("[data-step='1']").first.click()
        figure = page.locator("figure.pic")
        expect(figure).to_have_attribute("aria-busy", "true")
        assert page.locator("#pic").evaluate(OPACITY) == 1, "the dim is a delayed fade: with no delay every quick answer would flash"
        hold.release()
        expect(figure).not_to_have_attribute("aria-busy", "true", timeout=LATE)
    finally:
        context.close()


def test_a_waiting_box_is_an_outline_in_forced_colours(browser, app_url):
    context = browser.new_context(viewport=PHONE, forced_colors="active")
    page = context.new_page()
    try:
        slow_decode(page)
        hold = Hold(page, "**/api/meme")
        page.goto(f"{app_url}/edit/1?t=5000", wait_until="domcontentloaded")
        figure = page.locator("figure.pic")
        expect(figure).to_have_attribute("aria-busy", "true")
        assert figure.evaluate("(el) => getComputedStyle(el).outlineStyle") == "dashed"
        hold.release()
        expect(figure).not_to_have_attribute("aria-busy", "true", timeout=LATE)    # the page has settled
        assert figure.evaluate("(el) => getComputedStyle(el).outlineStyle") == "none"
    finally:
        context.close()


def test_the_pulse_starts_only_after_a_pause(page_phone, app_url):
    page = page_phone
    slow_decode(page)
    hold = Hold(page, "**/api/meme")
    page.goto(f"{app_url}/edit/1?t=5000", wait_until="domcontentloaded")
    figure = page.locator("figure.pic")
    expect(figure).to_have_attribute("aria-busy", "true")
    assert figure.evaluate("(el) => getComputedStyle(el).animationDelay") == "0.4s"
    assert figure.evaluate("(el) => getComputedStyle(el).animationName") != "none"
    hold.release()
    expect(figure).not_to_have_attribute("aria-busy", "true", timeout=LATE)        # the page has settled
    assert figure.evaluate("(el) => el.getAnimations().length") == 0


def test_scrubber_frames_appear_only_when_loaded(page_phone, app_url):
    page = page_phone
    page.route("**/api/frame*", lambda route: route.abort())
    open_editor(page, app_url)
    page.wait_for_function("() => document.querySelectorAll('#thumbs img').length > 0", timeout=LATE)
    page.wait_for_function("() => !document.getElementById('thumbs').hasAttribute('aria-busy')", timeout=LATE)
    shown = page.evaluate("() => [...document.querySelectorAll('#thumbs img')].filter((i) => getComputedStyle(i).visibility !== 'hidden').length")
    assert shown == 0, "a picture that failed shows nothing, not the browser's broken mark"
    forgive_failed(page)


def test_the_strip_is_busy_while_its_frames_load(page_phone, app_url):
    page = page_phone
    hold = Hold(page, "**/api/frame*")
    open_editor(page, app_url)
    page.wait_for_function("() => document.querySelectorAll('#thumbs img').length > 0", timeout=LATE)
    expect(page.locator("#thumbs")).to_have_attribute("aria-busy", "true")
    hold.release()
    page.wait_for_function("() => !document.getElementById('thumbs').hasAttribute('aria-busy')", timeout=LATE)
    assert page.evaluate("() => [...document.querySelectorAll('#thumbs img')].every((i) => i.hasAttribute('data-ready'))")


def test_a_result_picture_that_fails_leaves_a_plain_box(page_phone, wall_app_url):
    page = page_phone
    page.route("**/api/frame*", lambda route: route.fulfill(status=500, content_type="application/json", body='{"error":"x"}'))
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    first = page.locator("#wall img").first
    page.wait_for_function("() => document.querySelector('#wall img').hasAttribute('data-failed')", timeout=LATE)
    assert not first.evaluate("(i) => i.hasAttribute('src')"), "it never had an address, so the browser draws no broken mark"
    assert first.evaluate(BACKGROUND) == "rgb(0, 0, 0)", "the plain box stays, no longer tinted as waiting"
    assert first.evaluate("(i) => i.getAnimations().length") == 0
    forgive_failed(page)


def test_a_result_picture_that_is_slow_shows_the_waiting_tint(page_phone, wall_app_url):
    page = page_phone
    hold = Hold(page, "**/api/frame*")
    page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    first = page.locator("#wall img").first
    page.wait_for_function("() => document.querySelector('#wall img').dataset.due !== undefined", timeout=LATE)
    waiting = first.evaluate(BACKGROUND)
    assert first.evaluate("(i) => getComputedStyle(i).animationName") != "none"
    hold.release()
    page.wait_for_function("() => document.querySelector('#wall img').src.startsWith('blob:')", timeout=60_000)
    assert first.evaluate(BACKGROUND) != waiting
    assert first.evaluate("(i) => i.getAnimations().length") == 0


def test_a_result_picture_that_was_never_asked_for_does_not_pulse(page_phone, wall_app_url):
    """Pictures far below the screen are not fetched until scrolled to, so once those in reach have arrived nothing moves."""
    page = page_phone
    Hold(page, "**/api/frame*", open=True)
    page.goto(wall_app_url + "/search?q=the")
    wait_wall(page)
    page.wait_for_function("() => document.querySelector('#wall img').src.startsWith('blob:')", timeout=LATE)
    assert page.locator("#wall img[data-src]").count() > 0, "the wall must hold pictures too far down to be asked for"
    page.wait_for_function("() => document.getAnimations().length === 0", timeout=LATE)


def test_a_saved_thumbnail_that_fails_leaves_the_box_only(page_phone, saved_app_url):
    page = page_phone
    base = saved_app_url
    page.goto(base + "/", wait_until="domcontentloaded")
    clear(page)
    make(page)
    page.route("**/api/saved/*/thumb", lambda route: route.abort())
    go(page, "/saved")
    box = page.locator("#wall .hit .pic").first
    page.wait_for_function("() => document.querySelector('#wall .hit img').hasAttribute('data-failed')", timeout=LATE)
    expect(box).not_to_have_attribute("data-waiting", "")
    assert page.locator("#wall .hit img").first.evaluate("(i) => getComputedStyle(i).visibility") == "hidden"
    forgive_failed(page)


def test_a_saved_thumbnail_waits_in_a_tinted_box(page_phone, saved_app_url):
    page = page_phone
    base = saved_app_url
    page.goto(base + "/", wait_until="domcontentloaded")
    clear(page)
    make(page)
    hold = Hold(page, "**/api/saved/*/thumb")
    page.goto(base + "/saved", wait_until="domcontentloaded")
    box = page.locator("#wall .hit .pic").first
    expect(box).to_have_attribute("data-waiting", "")
    waiting = box.evaluate(BACKGROUND)
    assert box.get_attribute("aria-busy") is None, "a lazy picture that may not have started is never announced as busy"
    hold.release()
    expect(box).not_to_have_attribute("data-waiting", "")
    assert waiting != box.evaluate(BACKGROUND) == "rgb(0, 0, 0)", "the tile was tinted while it waited, plain once loaded"
    assert base_of(page) == base


def test_a_made_gif_clears_the_stage_busy_mark(page_wide, scratch_app_url):
    page = page_wide
    gif = "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
    page.route("**/api/clip", lambda route: route.fulfill(status=200, content_type="image/gif", body=base64.b64decode(gif)))
    Hold(page, "**/api/meme", open=True)
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached", timeout=LATE)
    wait_for_picture(page)
    hold = Hold(page, "**/api/meme")
    page.locator("#caption").fill("held on purpose")
    figure = page.locator("figure.pic")
    expect(figure).to_have_attribute("aria-busy", "true")
    page.locator("#make-gif").click()
    expect(page.locator("#kind")).to_be_visible()
    expect(figure).not_to_have_attribute("aria-busy", "true", timeout=LATE)
    hold.release()


def test_tiles_below_the_fold_are_not_marked_busy_and_keep_their_description(page_phone, saved_app_url):
    """A lazy picture the browser has not started to fetch is not loading: no tile is marked busy for it, and each
    tile's description is reachable by its name whether or not it has been scrolled to."""
    page = page_phone
    # How far ahead a browser starts a lazy picture differs by engine and platform (thousands of pixels). Tall tiles put the
    # last ones further down than any of them reaches, so some pictures are certainly never started.
    def tall(route):
        response = route.fetch()
        route.fulfill(response=response, body=response.text() + "\n.p-saved #wall .hit { min-height: 700px; }")
    page.route("**/saved.css*", tall)
    page.goto(saved_app_url + "/", wait_until="domcontentloaded")
    seed(page, pieces=59)
    go(page, "/saved?page=2")                                  # two loads: sixty tiles, a wall several screens long
    tiles = page.locator("#wall .hit .pic")
    page.wait_for_function("() => document.querySelectorAll('#wall .hit').length > 50")
    height = page.viewport_size["height"]
    below = page.evaluate("(h) => [...document.querySelectorAll('#wall .hit .pic')].filter((el) => el.getBoundingClientRect().top > h * 2).length", height)
    assert below > 0, "the wall must hold tiles well below the screen"
    assert page.evaluate("() => [...document.querySelectorAll('#wall .hit img')].some((i) => !i.complete)"), "some pictures have not started"
    assert page.locator("#wall .pic[aria-busy]").count() == 0
    page.wait_for_function("() => document.getAnimations().length === 0", timeout=LATE)    # nor does it pulse for ever
    last = page.locator("#wall .hit").last
    alt = last.locator("img").get_attribute("alt")
    assert alt
    assert tiles.count() > below
    assert last.get_by_role("img", name=alt).count() == 1, "the picture's description is in the accessibility tree"


def test_a_picture_load_that_was_cancelled_is_not_marked_failed(page_phone, wall_app_url):
    """Cancelling a load (a page restored from the back/forward cache cancels the ones in flight) is not a failure."""
    page = page_phone
    Hold(page, "**/api/frame*")
    with page.expect_request("**/api/frame*", timeout=LATE):       # a load is in flight, and is held
        page.goto(wall_app_url + "/search?q=you")
    wait_wall(page)
    started = page.evaluate("""async () => {
      window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
      await new Promise((resolve) => setTimeout(resolve, 100));
      return document.querySelectorAll('#wall img[data-failed]').length;
    }""")
    assert started == 0, "an aborted load is not a failed picture"
    forgive_failed(page)


def test_a_failed_content_image_keeps_its_description(page_phone, saved_app_url):
    """Only picture boxes hide a failed picture; a content image outside them stays in the accessibility tree."""
    page = page_phone
    page.goto(saved_app_url + "/", wait_until="domcontentloaded")
    clear(page)
    entry = make(page)
    hold = Hold(page, "**/api/saved/*/file")
    page.goto(f"{base_of(page)}/saved/{entry}", wait_until="domcontentloaded")      # the scripts have run: they hear the failure
    image = page.locator("figure.stage img")
    for route in hold.held:
        route.abort()
    page.wait_for_function("() => document.querySelector('figure.stage img').hasAttribute('data-failed')", timeout=LATE)
    alt = image.get_attribute("alt")
    assert alt
    assert page.get_by_role("img", name=alt).count() == 1
    forgive_failed(page)
