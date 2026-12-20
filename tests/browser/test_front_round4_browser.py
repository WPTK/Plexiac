"""Front-end fixes, round four: the history entry survives a back/forward-cache restore, the warming poll adds no
history entries, and the scene and builder pages' busy, status and pinned-band behaviour."""
from __future__ import annotations

import contextlib

import pytest

from .conftest import shot

pytestmark = pytest.mark.browser

TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360f8ffff3f0005fe02fea7"
    "35816a0000000049454e44ae426082")

SHOWS = """
window.__shows = [];
addEventListener('pageshow', (e) => window.__shows.push(e.persisted));
"""


@pytest.mark.chromium_only("the back/forward cache is switched back on with a Chromium launch argument")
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
        left = "harbor"                 # the search entry the person is on when the page is shown again
        page.locator("#q").click()
        page.keyboard.press("End")
        if page.evaluate("window.__shows").pop() is not True:
            # This browser loaded the page again instead of restoring it (CI's headless Chromium does). Put the page
            # where a restore leaves it, an entry still open from typing, then fire the event a restore fires.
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
        page.get_by_role("heading", name="Search is warming up").wait_for(state="visible")
        start = page.evaluate("history.length")
        page.wait_for_function(
            "(n) => performance.getEntriesByType('resource').filter((e) => e.name.includes('/search?q=harbor')).length >= n",
            arg=3, timeout=30_000)
        assert page.evaluate("history.length") == start
    finally:
        context.close()


# ---- D2: the sticky preview is a full-width solid band ---------------------------------------------------------------

SPANS_THE_SCREEN = """
() => {
  const band = document.querySelector('.make .stage-band').getBoundingClientRect();
  return band.left <= 0 && band.right >= innerWidth;
}
"""

# True when the band's background has no transparency at all (so nothing beneath it shows through).
IS_OPAQUE = r"""
() => {
  const c = getComputedStyle(document.querySelector('.make .stage-band')).backgroundColor;
  const m = c.match(/\/\s*([\d.]+)(%?)\s*\)|rgba\([^)]*,\s*([\d.]+)\)/);
  const a = m ? parseFloat(m[1] || m[3]) / (m[2] ? 100 : 1) : 1;
  return c !== 'transparent' && a === 1;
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
@pytest.mark.parametrize("width", [360, 390, 600, 800])
def test_the_phone_preview_band_never_shows_controls_beside_or_partly_under_it(page_phone, app_url, width, height):
    """At each phone-layout width (the stylesheet's phone layout runs up to 899px) and two heights: the band is sticky,
    has a 1px bottom border and is exactly the viewport wide. At every scroll step its left edge is at 0, its right edge
    at the viewport width and its background is opaque, so no control can show beside or through it. With each panel's
    text field focused, every visible control of that panel sits fully below the band."""
    page = page_phone
    page.set_viewport_size({"width": width, "height": height})
    page.set_default_timeout(60_000)
    page.goto(app_url + "/make/strip?item=2&t=3000", wait_until="domcontentloaded")
    page.wait_for_function("() => document.getElementById('preview').complete")
    while page.locator("[data-panel]").count() < 4:
        before = page.locator("[data-panel]").count()
        page.locator("#add-after").click()
        page.wait_for_function("(n) => document.querySelectorAll('[data-panel]').length === n", arg=before + 1)
    band = page.locator(".make .stage-band")
    assert page.evaluate(IS_OPAQUE), band.evaluate("el => getComputedStyle(el).backgroundColor")   # nothing shows through
    assert band.evaluate("el => getComputedStyle(el).position") == "sticky"
    assert band.evaluate("el => el.getBoundingClientRect().width") == width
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
        if i == 3:
            shot(page, f"d2-phone-{width}x{height}-panel4")


# ---- D13: the scene picture says it is loading ------------------------------------------------------------------------

def test_the_scene_picture_is_marked_busy_while_its_new_frame_loads(page_phone, app_url):
    page = page_phone
    page.set_default_timeout(60_000)
    held: list = []
    hold = {"on": False}

    def frames(route):
        if hold["on"]:
            held.append(route)
        else:
            route.fulfill(status=200, content_type="image/png", body=TINY_PNG)

    page.route("**/api/frame*", frames)
    page.goto(app_url + "/scene/2?t=14000", wait_until="domcontentloaded")
    page.wait_for_function("() => document.getElementById('frame').complete")
    box = page.locator("#frame-box")
    page.wait_for_function("() => !document.getElementById('frame-box').hasAttribute('aria-busy')")
    hold["on"] = True
    page.get_by_role("button", name="Forward 30 seconds").click()
    page.wait_for_function("() => document.getElementById('frame-box').getAttribute('aria-busy') === 'true'")
    page.wait_for_function("() => Number(getComputedStyle(document.getElementById('frame')).opacity) < 1")
    assert box.evaluate("el => getComputedStyle(el, '::after').content") != "none", "no visible busy line"
    hold["on"] = False
    for _ in range(40):                               # the preview, then the accurate frame, both let through
        while held:
            with contextlib.suppress(Exception):      # the page cancelled that request itself
                held.pop(0).fulfill(status=200, content_type="image/png", body=TINY_PNG)
        if box.get_attribute("aria-busy") is None:
            break
        page.wait_for_timeout(50)
    page.wait_for_function("() => !document.getElementById('frame-box').hasAttribute('aria-busy')")


def test_the_busy_picture_does_not_animate_when_motion_is_reduced(page_wide, app_url):
    page = page_wide
    page.emulate_media(reduced_motion="reduce")
    page.goto(app_url + "/scene/2?t=14000", wait_until="domcontentloaded")
    page.evaluate("document.getElementById('frame-box').setAttribute('aria-busy', 'true')")
    assert page.locator("#frame-box").evaluate("el => getComputedStyle(el, '::after').animationName") == "none"


def test_the_transcript_heading_is_scrolled_to_below_the_pinned_picture(page_phone, app_url):
    page = page_phone
    page.set_default_timeout(60_000)
    page.route("**/api/frame*", lambda route: route.fulfill(status=200, content_type="image/png", body=TINY_PNG))
    page.goto(app_url + "/scene/2?t=14000", wait_until="domcontentloaded")
    page.wait_for_function("() => document.getElementById('frame').complete")
    page.evaluate("document.querySelector('.scene-text-head').scrollIntoView()")
    page.wait_for_function(
        "() => { const h = document.querySelector('.scene-text-head').getBoundingClientRect().top;"
        " return h >= document.querySelector('.scene-pin').getBoundingClientRect().bottom - 1; }")


# ---- D15: Share and the timing summary --------------------------------------------------------------------------------

SHARE_DISMISSED = """
Object.defineProperty(window, 'isSecureContext', {value: true, configurable: true});
window.ClipboardItem = function ClipboardItem(items) { this.items = items; };
Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {writeText: async () => {}, write: async () => {}}});
navigator.canShare = () => true;
navigator.share = async () => { throw new DOMException('closed', 'AbortError'); };
"""


def live(page) -> str:
    return page.evaluate("document.getElementById('live').textContent")


def test_share_replaces_an_earlier_copied_status_and_says_when_it_was_closed(page_wide, app_url):
    page = page_wide
    page.set_default_timeout(60_000)
    page.add_init_script(SHARE_DISMISSED)
    page.route("**/api/frame*", lambda route: route.fulfill(status=200, content_type="image/png", body=TINY_PNG))
    page.goto(app_url + "/scene/2?t=14000", wait_until="domcontentloaded")
    page.wait_for_function("() => document.getElementById('frame').complete")
    page.locator("[data-act='copy']").click()
    page.wait_for_function("() => document.getElementById('live').textContent === 'Copied'")
    page.locator("[data-act='share']").click()
    page.wait_for_function("() => document.getElementById('live').textContent === 'Not shared'")
    assert live(page) != "Copied"


def test_the_timing_summary_states_an_active_adjustment_after_a_reload(page_wide, scratch_app_url):
    page = page_wide
    page.set_default_timeout(60_000)
    page.goto(scratch_app_url + "/scene/1?t=1000", wait_until="domcontentloaded")
    summary = page.locator("#timing > summary")
    assert "Shown" not in summary.inner_text()
    summary.click()
    for _ in range(2):
        with page.expect_response(lambda r: r.url.endswith("/offset") and r.request.method == "PUT"):
            page.get_by_role("button", name="100 ms later").click()
        page.wait_for_function("() => [...document.querySelectorAll('#timing [data-shift]')].every((b) => !b.disabled)")
    assert "Shown 200 ms later" in summary.inner_text()
    page.reload(wait_until="domcontentloaded")
    assert page.locator("#timing").get_attribute("open") is None
    assert "Shown 200 ms later" in page.locator("#timing > summary").inner_text()
    page.locator("#timing > summary").click()
    with page.expect_response(lambda r: r.url.endswith("/offset") and r.request.method == "PUT"):
        page.get_by_role("button", name="Reset").click()
    page.wait_for_function("() => !document.getElementById('timing-now').textContent.trim()")
