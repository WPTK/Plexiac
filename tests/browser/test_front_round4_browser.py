"""Front-end fixes, round four: the history entry survives a back/forward-cache restore, the warming poll adds no
history entries, and the scene and builder pages' busy, status and pinned-band behaviour."""
from __future__ import annotations

import re

import pytest

pytestmark = pytest.mark.browser

SHOWS = """
window.__shows = [];
addEventListener('pageshow', (e) => window.__shows.push(e.persisted));
"""


def test_typing_after_back_from_a_scene_keeps_the_search_entry_the_person_left(bfcache_browser, app_url):
    """With the back/forward cache on, the page comes back with its module state; the entry it returns to is settled,
    so the next typed letter adds an entry instead of rewriting the one the person left."""
    context = bfcache_browser.new_context(viewport={"width": 1280, "height": 800})
    context.add_init_script(SHOWS)
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        page.goto(app_url + "/search")
        page.locator("#q").click()
        page.keyboard.type("harbor", delay=10)
        page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'harbor'")
        page.locator("#results li.hit [data-hit-link]").first.wait_for(state="visible")
        page.locator("#results li.hit [data-hit-link]").first.click()
        page.wait_for_function("() => location.pathname.startsWith('/scene/')")
        page.go_back(wait_until="commit")
        page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'harbor'")
        shows = page.evaluate("window.__shows")
        assert shows and shows[-1] is True, f"the page was not restored from the cache in this browser: {shows}"
        page.locator("#q").click()
        page.keyboard.press("End")
        page.keyboard.type("s", delay=0)
        page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'harbors'")
        page.go_back(wait_until="commit")
        page.wait_for_function("() => new URL(location.href).searchParams.get('q') === 'harbor'")
    finally:
        context.close()


def test_the_warming_poll_adds_no_history_entries(browser, warming_app_url):
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        page.goto(warming_app_url + "/search?q=harbor")
        page.get_by_role("heading", name="Search is warming up").wait_for(state="visible")
        start = page.evaluate("history.length")
        page.wait_for_function(
            "(n) => performance.getEntriesByType('resource').filter((e) => e.name.includes('/search?q=harbor')).length >= n",
            arg=3, timeout=30_000)
        assert page.evaluate("history.length") == start
    finally:
        context.close()


# ---- D2: the sticky preview is a full-width solid band ---------------------------------------------------------------

CONTROLS = "#panels :is(button, input, textarea, select, a[href], summary)"

SPANS_THE_SCREEN = """
() => {
  const band = document.querySelector('.make .stage-band').getBoundingClientRect();
  return band.left <= 0 && band.right >= innerWidth;
}
"""

OF_PANEL_UNDER_BAND = """
(i) => {
  const band = document.querySelector('.make .stage-band').getBoundingClientRect();
  const bad = [];
  for (const el of document.querySelectorAll('[data-panel]')[i].querySelectorAll(
      'button, input, textarea, select, a[href], summary')) {
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    if (r.top < band.bottom) bad.push((el.getAttribute('data-ptext') !== null ? 'field' : el.tagName) + ' ' + Math.round(r.top));
  }
  return bad;
}
"""


@pytest.mark.parametrize("height", [844, 508])
def test_the_phone_preview_band_never_shows_controls_beside_or_partly_under_it(page_phone, app_url, height):
    page = page_phone
    page.set_viewport_size({"width": 390, "height": height})
    page.set_default_timeout(60_000)
    page.goto(app_url + "/make/strip?item=2&t=3000", wait_until="domcontentloaded")
    page.wait_for_function("() => document.getElementById('preview').complete")
    while page.locator("[data-panel]").count() < 4:
        before = page.locator("[data-panel]").count()
        page.locator("#add-after").click()
        page.wait_for_function("(n) => document.querySelectorAll('[data-panel]').length === n", arg=before + 1)
    band = page.locator(".make .stage-band")
    colour = band.evaluate("el => getComputedStyle(el).backgroundColor")
    alpha = re.search(r"/\s*([\d.]+)(%?)\s*\)|rgba\([^)]*,\s*([\d.]+)\)", colour)
    assert colour != "transparent" and (alpha is None or float(alpha.group(1) or alpha.group(3)) / (100 if alpha.group(2) else 1) == 1), colour
    assert band.evaluate("el => getComputedStyle(el).position") == "sticky"
    width = band.evaluate("el => el.getBoundingClientRect().width")
    assert width == 390, width
    top = band.evaluate("el => getComputedStyle(el).borderBottomWidth")
    assert top == "1px"
    last = page.evaluate("document.documentElement.scrollHeight - innerHeight")
    for y in range(0, int(last) + 1, 90):
        page.evaluate("y => window.scrollTo(0, y)", y)
        page.wait_for_function("y => Math.abs(window.scrollY - y) < 2 || window.scrollY >= document.documentElement.scrollHeight - innerHeight - 2", arg=y)
        assert page.evaluate(SPANS_THE_SCREEN), y        # nothing can show beside the band, at any scroll position
    texts = page.locator("[data-ptext]")
    for i in range(4):
        texts.nth(i).focus()
        page.wait_for_function(
            """(i) => { const el = document.querySelectorAll('[data-ptext]')[i]; if (el !== document.activeElement) return false;
                const b = document.querySelector('.make .stage-band').getBoundingClientRect();
                return el.getBoundingClientRect().top >= b.bottom; }""", arg=i)
        # the panel being edited is entirely below the band (the ones above it scroll under it, whole width)
        assert page.evaluate(OF_PANEL_UNDER_BAND, i) == [], i
