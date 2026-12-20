"""The shared shell in a real browser: appearance, shortcuts, navigation and every theme."""
from __future__ import annotations

import pytest

from plexiac.web.themes import THEMES

from .conftest import shot

pytestmark = pytest.mark.browser

ROUTES = ["/", "/search?q=are+you+kidding", "/scene/1?t=5000", "/make/meme", "/make/strip", "/make/clip", "/saved", "/status",
          "/settings", "/setup", "/setup/connect", "/_kit"]

# Runs before any page script: remembers the look at "interactive", which is after parsing and before module scripts.
EARLY = """window.__early = null;
document.addEventListener('readystatechange', () => {
  if (document.readyState === 'interactive') window.__early = {
    theme: document.documentElement.dataset.theme, layout: document.documentElement.dataset.layout,
    scheme: document.querySelector('meta[name="color-scheme"]').content };
});"""


def opener(page):
    return page.locator("[data-open-appearance]:visible").first


@pytest.mark.parametrize("route", ROUTES)
def test_routes_load_clean(page_phone, app_url, route):
    response = page_phone.goto(app_url + route)
    assert response.status < 400
    page_phone.wait_for_load_state("networkidle")


def test_look_survives_reload_without_flash(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/status")
    opener(page).click()
    sheet = page.locator("#appearance")
    sheet.wait_for(state="visible")
    sheet.locator("label.theme-swatch[data-theme='cobalt']").click()
    sheet.locator(".seg label", has_text="Dark").click()
    sheet.locator(".seg label", has_text="Cards").click()
    shot(page, "shell-appearance-cobalt-cards-dark-phone")
    page.add_init_script(EARLY)
    page.reload()
    assert page.evaluate("window.__early") == {"theme": "cobalt", "layout": "cards", "scheme": "dark"}
    assert page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches") is False   # the choice, not the system
    assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "dark"


def test_sheet_closes_on_escape_and_returns_focus(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/status")
    opener(page).focus()
    page.keyboard.press("Enter")
    page.locator("#appearance").wait_for(state="visible")
    assert page.evaluate("document.activeElement.closest('#appearance') !== null")
    page.keyboard.press("Escape")
    page.locator("#appearance").wait_for(state="hidden")
    assert page.evaluate("document.activeElement.hasAttribute('data-open-appearance')")


def test_question_mark_opens_shortcuts_and_g_t_goes_to_status(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/saved")
    page.keyboard.press("?")
    page.locator("#shortcuts").wait_for(state="visible")
    shot(page, "shell-shortcuts-wide")
    page.keyboard.press("Escape")
    page.locator("#shortcuts").wait_for(state="hidden")
    page.keyboard.press("g")
    page.keyboard.press("t")
    page.wait_for_url("**/status")


def test_bottom_bar_on_phone(page_phone, app_url):
    page_phone.goto(app_url + "/")
    box = page_phone.locator("nav.nav").bounding_box()
    assert box["width"] >= 380 and box["y"] > 600 and box["y"] + box["height"] <= 845


def test_rail_on_wide(page_wide, app_url):
    page_wide.goto(app_url + "/")
    box = page_wide.locator("nav.nav").bounding_box()
    assert box["x"] == 0 and box["width"] < 300 and box["height"] > 400


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_every_theme_renders_the_kit(page_wide, app_url, scheme):
    page = page_wide
    page.emulate_media(color_scheme=scheme)
    page.goto(app_url + "/_kit")
    for theme in THEMES:
        page.evaluate("t => { document.documentElement.dataset.theme = t }", theme.id)
        bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
        assert bg and bg != "rgba(0, 0, 0, 0)", theme.id
        page.wait_for_timeout(20)
    shot(page, f"shell-kit-{THEMES[-1].id}-{scheme}-wide")
