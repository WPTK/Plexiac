"""The shared shell in a real browser: the household theme, the one shortcut, the bottom sheet helper, the style policy."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from plexiac.web.themes import THEMES

from .conftest import shot

pytestmark = pytest.mark.browser

ROUTES = ["/", "/search?q=are+you+kidding", "/edit/1?t=5000", "/saved",
          "/status", "/settings", "/setup", "/setup/connect"]

CSP_LISTENER = """
window.__csp = [];
document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(e.violatedDirective + ' ' + e.sourceFile + ':' + e.lineNumber));
"""

# A sheet like the ones the page lanes will write, put into the page by the test (DOM insertion, so no script is needed).
SHEET = """() => {
  document.querySelector('main').insertAdjacentHTML('beforeend',
    '<button id="opener" type="button" data-open-sheet="demo">Open</button>' +
    '<dialog id="demo" class="sheet" aria-label="Demo"><header><h2>Demo</h2>' +
    '<button class="icon" type="button" data-close-sheet aria-label="Close">x</button></header>' +
    '<button class="btn main" type="button">Inside</button></dialog>');
}"""


@pytest.mark.parametrize("route", ROUTES)
def test_routes_load_clean(page_phone, app_url, route):
    response = page_phone.goto(app_url + route)
    assert response.status < 400
    page_phone.wait_for_load_state("networkidle")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_page_follows_the_device_and_the_server_sets_the_theme(page_wide, app_url, scheme):
    page = page_wide
    page.emulate_media(color_scheme=scheme)
    page.goto(app_url + "/saved")
    assert page.evaluate("document.documentElement.dataset.theme") == "amber"
    assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "light dark"
    bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
    assert bg == ("rgb(247, 246, 243)" if scheme == "light" else "rgb(14, 14, 15)")
    assert page.evaluate("[localStorage.getItem('plexiac.theme'), localStorage.getItem('color-scheme')]") == [None, None]


def test_every_theme_gives_the_page_a_background(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/saved")
    for theme in THEMES:
        page.evaluate("t => { document.documentElement.dataset.theme = t }", theme.id)
        bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
        assert bg and bg != "rgba(0, 0, 0, 0)", theme.id
    shot(page, "shell-last-theme-wide")


def test_slash_focuses_the_search_box_but_not_while_typing(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search")
    page.locator("body").click(position={"x": 5, "y": 400})
    page.keyboard.press("/")
    assert page.evaluate("document.activeElement.type") == "search"
    page.keyboard.type("a/b")
    assert page.locator("input[type=search]").first.input_value() == "a/b"
    page.keyboard.press("Escape")
    assert page.evaluate("document.activeElement === document.body")


def test_the_old_shortcuts_are_gone(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/saved")
    page.keyboard.press("?")
    assert page.locator("dialog[open]").count() == 0
    page.keyboard.press("g")
    page.keyboard.press("t")
    assert page.url.endswith("/saved")


def test_a_sheet_opens_and_closes_by_button_escape_and_backdrop_and_focus_returns(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/saved")
    page.evaluate(SHEET)
    sheet, opener = page.locator("#demo"), page.locator("#opener")
    expect(sheet).to_be_hidden()
    for how in ("button", "escape", "backdrop"):
        opener.click()
        expect(sheet).to_be_visible()
        if how == "button":
            page.locator("#demo [data-close-sheet]").click()
        elif how == "escape":
            page.keyboard.press("Escape")
        else:
            page.mouse.click(5, 5)      # the sheet is a panel at the right on a wide screen; (5, 5) is the backdrop
        expect(sheet).to_be_hidden()
        expect(opener).to_be_focused()      # the app's close handler gives it back, a task after the sheet is hidden


def test_a_sheet_is_a_bottom_sheet_on_a_phone(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/saved")
    page.evaluate(SHEET)
    page.locator("#opener").click()
    box = page.locator("#demo").bounding_box()
    assert box["x"] == 0 and box["width"] >= 389 and box["y"] + box["height"] >= 843


@pytest.mark.parametrize("fixture", ["page_phone", "page_wide"])
def test_no_page_breaks_the_style_policy(request, app_url, fixture):
    """No inline style or style element anywhere in the pages the server sends: the policy has no unsafe-inline, so a
    breach shows up as a securitypolicyviolation event. (Screenshots inject a style element themselves, so none here.)"""
    page = request.getfixturevalue(fixture)
    page.add_init_script(CSP_LISTENER)
    for route in ("/saved", "/status", "/settings", "/setup", "/search?q=kidding", "/nowhere-at-all"):
        response = page.goto(app_url + route)
        page.wait_for_load_state("load")        # not "networkidle": it never comes while frames or polls are in flight
        # lazy thumbnails start only once scrolled near: bring each pending one into view, then wait until none is pending
        page.evaluate("document.querySelectorAll('img[data-src]').forEach((img) => img.scrollIntoView({ block: 'center' }))")
        page.wait_for_function("() => !document.querySelector('img[data-src]')", timeout=45_000)
        page.wait_for_function("() => [...document.images].every((img) => img.complete)", timeout=20_000)
        assert page.evaluate("window.__csp") == [], route
        if response.status == 404:
            page.guard.expect_document_404(response)


def test_the_shared_modules_run_once(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search")
    page.wait_for_load_state("networkidle")
    loaded = page.evaluate("performance.getEntriesByType('resource').map((e) => new URL(e.name).pathname)")
    for name in ("keys.js", "ui.js"):
        assert loaded.count(f"/static/js/{name}") == 1, (name, loaded)


def test_motion_is_off_when_the_device_asks_for_less(browser, app_url):
    context = browser.new_context(reduced_motion="reduce", viewport={"width": 1280, "height": 800})
    try:
        page = context.new_page()
        page.goto(app_url + "/")
        page.evaluate("document.body.insertAdjacentHTML('beforeend', '<button id=\"probe\" class=\"btn\">x</button>')")
        durations = page.evaluate("(() => { const s = getComputedStyle(document.getElementById('probe')); return [s.transitionDuration, s.animationName]; })()")
        assert durations == ["0s", "none"], durations
    finally:
        context.close()


def test_in_forced_colours_the_mode_tabs_have_borders_and_the_pressed_one_differs(browser, app_url):
    """A tab with no border is only text; the pressed one has to differ by more than an underline."""
    context = browser.new_context(viewport={"width": 390, "height": 664}, forced_colors="active", device_scale_factor=1)
    page = context.new_page()
    try:
        page.goto(f"{app_url}/edit/2?t=5000", wait_until="domcontentloaded")
        page.locator(".tabs button").first.wait_for()
        seen = page.evaluate("""() => [...document.querySelectorAll('.bar.edit .tabs button')].map((b) => {
          const s = getComputedStyle(b);
          return { name: b.textContent.trim(), pressed: b.getAttribute('aria-pressed') === 'true', border: s.borderTopWidth,
                   colour: s.borderTopColor, outline: s.outlineStyle };
        })""")
        assert len(seen) == 3 and all(t["border"] != "0px" for t in seen), seen
        pressed = [t for t in seen if t["pressed"]]
        others = [t for t in seen if not t["pressed"]]
        assert len(pressed) == 1 and all(pressed[0]["colour"] != t["colour"] or pressed[0]["outline"] != t["outline"] for t in others), seen
    finally:
        context.close()
