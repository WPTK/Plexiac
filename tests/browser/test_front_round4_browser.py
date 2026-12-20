"""Front-end fixes, round four: the history entry survives a back/forward-cache restore, the warming poll adds no
history entries, and the scene and builder pages' busy, status and pinned-band behaviour."""
from __future__ import annotations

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
