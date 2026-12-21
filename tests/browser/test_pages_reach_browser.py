# ruff: noqa: F811  (the two fixtures below are imported and then named as arguments)
"""Reach on Status and Saved: a button stays where the finger is, the empty page leads somewhere, and in a short, wide
window every button of a saved piece is on the screen without scrolling. The checks read the boxes against the window
and never scroll to an element first."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .pages_saved import clear, go, make
from .test_admin_browser import waiting_app_url  # noqa: F401  (the fixture: two titles still waiting)
from .test_saved_browser import saved_app_url  # noqa: F401  (the fixture: a saved store of its own)

pytestmark = pytest.mark.browser

PHONES = [(390, 664), (375, 553)]
SHORT = [(740, 340), (667, 375)]
INSIDE = """(el) => { const b = el.getBoundingClientRect();
  const at = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
  return !!at && (at === el || el.contains(at) || at.contains(el))
    && b.x >= 0 && b.right <= innerWidth && b.y >= 0 && b.bottom <= innerHeight; }"""


def new_page(browser, size, *, touch: bool):
    context = browser.new_context(viewport={"width": size[0], "height": size[1]}, has_touch=touch, is_mobile=touch,
                                  device_scale_factor=1, color_scheme="light")
    return context, context.new_page()


def top(page) -> float:
    return page.locator("#btn-pause").evaluate("el => el.getBoundingClientRect().top")


# 195 px is a 390 px phone at 200 % zoom: the sentence above the button then wraps to many lines, and a reserved height
# in lines would not hold. The button must not depend on any sentence that changes.
@pytest.mark.parametrize("size", [*PHONES, (195, 400), (240, 500)], ids=lambda s: f"{s[0]}x{s[1]}")
def test_pause_and_resume_do_not_move_the_button(browser, waiting_app_url, size):
    context, page = new_page(browser, size, touch=True)
    try:
        page.goto(waiting_app_url + "/status")
        button = page.locator("#btn-pause")
        if button.inner_text() == "Resume":  # the server is shared by the sizes: begin from the running state
            button.click()
        expect(button).to_have_text("Pause")
        start = top(page)
        button.click()
        expect(button).to_have_text("Resume")
        expect(page.locator("#status-live .note")).to_have_text("Paused.")
        assert top(page) == start, f"Pause moved the button from {start} to {top(page)}"
        button.click()
        expect(button).to_have_text("Pause")
        expect(page.locator("#status-live .note")).to_have_text("Reading again.")
        assert top(page) == start, f"Resume moved the button from {start} to {top(page)}"
    finally:
        context.close()


def test_the_empty_saved_page_leads_to_the_start_page(browser, saved_app_url):
    context, page = new_page(browser, (390, 664), touch=True)
    try:
        page.goto(saved_app_url + "/", wait_until="domcontentloaded")
        clear(page)
        go(page, "/saved")
        way = page.locator("main a")
        expect(way).to_have_count(1)
        expect(way).to_have_text("Search")
        assert way.get_attribute("href").rstrip("/") == "", way.get_attribute("href")
        assert way.evaluate(INSIDE), "the link is not on the screen"
        with page.expect_navigation():
            way.click()
        assert page.locator("input[type=search]").count() == 1
    finally:
        context.close()


@pytest.mark.parametrize("size", SHORT, ids=lambda s: f"{s[0]}x{s[1]}")
def test_in_a_short_window_save_edit_and_remove_are_on_the_screen(browser, saved_app_url, size):
    context, page = new_page(browser, size, touch=False)
    try:
        page.goto(saved_app_url + "/", wait_until="domcontentloaded")
        clear(page)
        piece = make(page)
        go(page, f"/saved/{piece}")
        page.locator(".piece .stage").wait_for()
        for name, selector in [("Save", ".acts .btn:has-text('Save')"), ("Edit", "a.btn:has-text('Edit')"),
                               ("Remove", "a[data-open-sheet=remove]")]:
            button = page.locator(selector).first
            assert button.evaluate(INSIDE), f"{name} is outside the window or covered: {button.bounding_box()}"
    finally:
        context.close()


def test_the_portrait_piece_keeps_its_layout(browser, saved_app_url):
    context, page = new_page(browser, (390, 844), touch=True)
    try:
        page.goto(saved_app_url + "/", wait_until="domcontentloaded")
        clear(page)
        go(page, f"/saved/{make(page)}")
        stage = page.locator(".stage").bounding_box()
        assert abs(stage["width"] / stage["height"] - 16 / 9) < 0.05 or stage["height"] <= 0.34 * 844 + 1
        assert page.locator("a[data-open-sheet=remove]").evaluate(INSIDE)
    finally:
        context.close()


def test_back_from_a_piece_of_the_second_load_shows_both_loads_again(browser, saved_app_url):
    context, page = new_page(browser, (1100, 800), touch=False)
    try:
        page.goto(saved_app_url + "/", wait_until="domcontentloaded")
        clear(page)
        ids = [make(page, title=f"P{i}", caption=f"C{i}") for i in range(40)]
        go(page, "/saved")
        assert page.locator("#wall .hit").count() == 36
        page.locator("#more").click()
        page.wait_for_function("() => document.querySelectorAll('#wall .hit').length === 40")
        assert page.url.endswith("/saved?page=2"), page.url      # the entry was replaced, not added
        page.locator(f"#wall a[href$='/saved/{ids[0]}']").evaluate("el => el.click()")   # a piece of the second load
        page.wait_for_url(f"**/saved/{ids[0]}")
        page.go_back()
        page.wait_for_url("**/saved?page=2")
        page.wait_for_function("() => document.querySelectorAll('#wall .hit').length === 40")
        assert page.locator("#more").count() == 0
        page.go_back()                                           # one entry for the whole Saved visit
        assert page.url.rstrip("/") == saved_app_url, page.url
    finally:
        context.close()


def test_a_numbered_saved_address_draws_every_load_up_to_it_and_keeps_the_rest_behind_show_more(browser, saved_app_url):
    context, page = new_page(browser, (1100, 800), touch=False)
    try:
        page.goto(saved_app_url + "/", wait_until="domcontentloaded")
        clear(page)
        for i in range(80):
            make(page, title=f"P{i}", caption=f"C{i}")
        go(page, "/saved?page=2")
        assert page.locator("#wall .hit").count() == 72
        expect(page.locator("#more")).to_have_count(1)
        page.locator("#more").click()
        page.wait_for_function("() => document.querySelectorAll('#wall .hit').length === 80")
        assert page.url.endswith("/saved?page=3"), page.url
    finally:
        context.close()
