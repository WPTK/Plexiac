# ruff: noqa: F811
"""The waiting state of every picture box (one mechanism: aria-busy on the box, data-failed on a picture that could not
load) in a real browser. The answers are held back with page.route, so nothing here waits on the clock of a real render."""
from __future__ import annotations

import base64
import re

import pytest
from playwright.sync_api import expect

from .conftest import PHONE
from .pages_saved import base_of, clear, go, make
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


def open_editor(page, base: str, t: int = 5000) -> None:
    Hold(page, "**/api/meme", open=True)
    page.goto(f"{base}/edit/1?t={t}", wait_until="domcontentloaded")
    page.locator("#script button").first.wait_for(timeout=LATE)
    wait_for_picture(page)


def forgive_failed(page) -> None:
    """The requests this test made fail on purpose, and the browser logs each one."""
    page.guard.problems.clear()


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


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_waiting_tint_is_lighter_than_the_picture_backdrop_in_both_modes(browser, app_url, scheme):
    context = browser.new_context(viewport=PHONE, color_scheme=scheme)
    page = context.new_page()
    try:
        hold = Hold(page, "**/api/meme")
        page.goto(f"{app_url}/edit/1?t=5000", wait_until="domcontentloaded")
        figure = page.locator("figure.pic")
        expect(figure).to_have_attribute("aria-busy", "true")
        channels = [float(v) for v in re.findall(r"[\d.]+", figure.evaluate(BACKGROUND))[:3]]
        assert min(channels) > 0, "black is the backdrop: a tint that stays black shows nothing"
        hold.release()
    finally:
        context.close()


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
        hold = Hold(page, "**/api/meme")
        page.goto(f"{app_url}/edit/1?t=5000", wait_until="domcontentloaded")
        figure = page.locator("figure.pic")
        expect(figure).to_have_attribute("aria-busy", "true")
        assert figure.evaluate("(el) => getComputedStyle(el).outlineStyle") == "dashed"
        hold.release()
        wait_for_picture(page)
        assert figure.evaluate("(el) => getComputedStyle(el).outlineStyle") == "none"
    finally:
        context.close()


def test_the_pulse_starts_only_after_a_pause(page_phone, app_url):
    page = page_phone
    hold = Hold(page, "**/api/meme")
    page.goto(f"{app_url}/edit/1?t=5000", wait_until="domcontentloaded")
    figure = page.locator("figure.pic")
    expect(figure).to_have_attribute("aria-busy", "true")
    assert figure.evaluate("(el) => getComputedStyle(el).animationDelay") == "0.4s"
    assert figure.evaluate("(el) => getComputedStyle(el).animationName") != "none"
    hold.release()
    wait_for_picture(page)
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
    page.wait_for_function("() => document.querySelector('#wall img').dataset.src !== undefined", timeout=LATE)
    waiting = first.evaluate(BACKGROUND)
    assert first.evaluate("(i) => getComputedStyle(i).animationName") != "none"
    hold.release()
    page.wait_for_function("() => document.querySelector('#wall img').src.startsWith('blob:')", timeout=60_000)
    assert first.evaluate(BACKGROUND) != waiting
    assert first.evaluate("(i) => i.getAnimations().length") == 0


def test_a_saved_thumbnail_that_fails_leaves_the_box_only(page_phone, saved_app_url):
    page = page_phone
    base = saved_app_url
    if True:
        page.goto(base + "/", wait_until="domcontentloaded")
        clear(page)
        make(page)
        page.route("**/api/saved/*/thumb", lambda route: route.abort())
        go(page, "/saved")
        box = page.locator("#wall .hit .pic").first
        page.wait_for_function("() => document.querySelector('#wall .hit img').hasAttribute('data-failed')", timeout=LATE)
        expect(box).not_to_have_attribute("aria-busy", "true")
        assert page.locator("#wall .hit img").first.evaluate("(i) => getComputedStyle(i).visibility") == "hidden"
        forgive_failed(page)


def test_a_saved_thumbnail_waits_in_a_tinted_box(page_phone, saved_app_url):
    page = page_phone
    base = saved_app_url
    if True:
        page.goto(base + "/", wait_until="domcontentloaded")
        clear(page)
        make(page)
        hold = Hold(page, "**/api/saved/*/thumb")
        page.goto(base + "/saved", wait_until="domcontentloaded")
        box = page.locator("#wall .hit .pic").first
        expect(box).to_have_attribute("aria-busy", "true")
        hold.release()
        expect(box).not_to_have_attribute("aria-busy", "true")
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
