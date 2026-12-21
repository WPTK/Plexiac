"""Tab and Shift+Tab inside an open sheet or dialog never reach the page behind it (the skip link, the search box, a link).

Focus may rest on an element of the dialog or on <body> itself, the browser's own step to its toolbar; it is never on
an element outside the open dialog. Each test goes round the dialog twice in both directions and records every stop."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from plexiac import demo

from .conftest import PHONE, serve
from .pages_saved import seed
from .search_support import tiny_frames, wait_wall
from .test_editor_browser import open_editor

pytestmark = pytest.mark.browser

STOP = """() => {
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) return { where: 'body' };
  const dialog = el.closest('dialog[open]');
  return { where: dialog ? 'dialog:' + dialog.id : 'outside', tag: el.tagName.toLowerCase(), cls: el.className || '', text: (el.textContent || '').trim().slice(0, 20) };
}"""


def go_round(page, dialog_id: str, presses: int = 40) -> list[dict]:
    stops = []
    for key in ("Tab", "Shift+Tab"):
        for _ in range(presses):
            page.keyboard.press(key)
            stops.append(page.evaluate(STOP))
    outside = [s for s in stops if s["where"] == "outside"]
    assert not outside, f"focus left the open dialog: {outside[:3]}"
    inside = [s for s in stops if s["where"] == f"dialog:{dialog_id}"]
    assert len(inside) > 2, "Tab does move through the dialog's own controls"
    return stops


@pytest.fixture(scope="module")
def own_app_url(tmp_path_factory):
    data = tmp_path_factory.mktemp("dialog-focus") / "data"
    demo.build(data, episodes=1, limit=2, seconds=5)
    with serve(data) as url:
        yield url


def test_tab_stays_inside_the_filter_sheet(page_wide, own_app_url):
    page = page_wide
    tiny_frames(page)
    page.goto(own_app_url + "/search?q=kidding")
    wait_wall(page)
    page.get_by_role("link", name="Filter").click()
    expect(page.locator("#filter-sheet")).to_be_visible()
    go_round(page, "filter-sheet")


def test_tab_stays_inside_the_options_sheet(page_phone, own_app_url):
    page = page_phone
    open_editor(page, own_app_url, t=2000, item=1)
    page.locator("[data-open-sheet=options]").click()
    expect(page.locator("#options")).to_be_visible()
    go_round(page, "options")


def test_tab_stays_inside_the_remove_dialog(browser, own_app_url):
    context = browser.new_context(viewport=PHONE, has_touch=True, is_mobile=True)
    page = context.new_page()
    try:
        page.goto(own_app_url + "/", wait_until="domcontentloaded")
        made = seed(page)
        page.goto(f"{own_app_url}/saved/{made['picture']}")
        page.locator("a[data-open-sheet=remove]").click()
        expect(page.locator("#remove")).to_be_visible()
        go_round(page, "remove")
    finally:
        context.close()
