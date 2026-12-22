"""The editor can be reached on small windows: nothing the person needs is cut, covered or off screen.

Nothing here lets Playwright scroll to an element for us. A control counts as reached when its box lies inside the
window and the element found at its centre is itself (or part of it), with the page left where the person left it."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .conftest import ITEM, shot
from .test_editor_browser import TALL, open_editor
from .test_editor_gif_browser import MADE, open_gif
from .test_editor_strip_browser import open_strip

pytestmark = pytest.mark.browser

SIZES = [(390, 664), (430, 740), (412, 780)]
SCRIPT_ROOM = 132            # three rows of the script show under the pinned block

# Every control of the pinned block, with whether it is whole inside the window and on top; and the block's own state.
PIN_AUDIT = """() => {
  const pin = document.querySelector('.pin');
  const shown = (el) => el.getClientRects().length && !el.closest('[hidden]');
  const cover = pin.getBoundingClientRect();
  const out = [];
  for (const el of pin.querySelectorAll('textarea, button, a')) {
    if (!shown(el)) continue;
    const b = el.getBoundingClientRect();
    const at = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
    const inside = b.x >= 0 && b.y >= 0 && b.right <= innerWidth && b.bottom <= innerHeight;
    const top = !!at && (at === el || el.contains(at) || at.contains(el));
    const within = b.y >= cover.y - 1 && b.bottom <= cover.bottom + 1;
    if (!(inside && top && within)) out.push({ what: el.id || el.getAttribute('aria-label') || el.textContent.trim(), y: Math.round(b.y), bottom: Math.round(b.bottom), inside, top, within });
  }
  const s = getComputedStyle(pin);
  return { bad: out, position: s.position, overflow: s.overflowY, scrolls: pin.scrollHeight > pin.clientHeight + 1,
    bottom: Math.round(cover.bottom), room: Math.round(innerHeight - cover.bottom), picture: Math.round(document.querySelector('figure.pic').getBoundingClientRect().height) };
}"""


def settle(page) -> None:
    """The block has been measured again after the last change (the fit is made one frame after it)."""
    page.evaluate("new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(done))))")


def audit(page, where: str) -> None:
    settle(page)
    seen = page.evaluate(PIN_AUDIT)
    assert seen["position"] == "sticky", f"{where}: not pinned: {seen}"
    assert seen["overflow"] == "visible" and not seen["scrolls"], f"{where}: the block scrolls or clips inside itself: {seen}"
    assert not seen["bad"], f"{where}: cut or covered: {seen}"
    assert seen["room"] >= SCRIPT_ROOM, f"{where}: only {seen['room']} px of script under the block: {seen}"


def open_mode(page, base: str, mode: str) -> None:
    if mode == "meme":
        open_editor(page, base, t=5000)
    elif mode.startswith("gif"):
        open_gif(page, base, t=5000)
    else:
        open_strip(page, base, t=5000)
        for _ in range(int(mode[-1]) - 2):
            page.locator("#panels .btn.add").click()
            page.wait_for_function("() => !document.getElementById('panels').querySelector('.pan:last-of-type img:not([src])')")


@pytest.mark.parametrize("size", SIZES, ids=lambda s: f"{s[0]}x{s[1]}")
@pytest.mark.parametrize("mode", ["meme", "gif", "strip2", "strip3", "strip4", "gif-error"])
def test_the_pinned_block_shows_the_caption_and_every_button_with_script_left_under_it(browser, app_url, mode, size):
    context = browser.new_context(viewport={"width": size[0], "height": size[1]}, has_touch=True, is_mobile=True, device_scale_factor=1)
    page = context.new_page()
    page.set_default_timeout(10_000)
    try:
        if mode == "gif-error":
            page.route("**/api/clip", lambda route: route.fulfill(status=422, content_type="application/json",
                                                                  body='{"error": "The video file is missing. Check the library."}'))
        open_mode(page, app_url, mode)
        if mode == "gif-error":
            page.locator("#make-gif").click()
            expect(page.locator("#make-error")).to_be_visible()
        settle(page)
        shot(page, f"editor-pin-{mode}-{size[0]}x{size[1]}")
        audit(page, f"{mode} at {size}, top")
        page.evaluate(TALL)
        page.evaluate("window.scrollBy(0, 400)")
        page.wait_for_function("() => scrollY >= 300")
        audit(page, f"{mode} at {size}, scrolled")
    finally:
        context.close()


# --- E2: a tap on a script line while the caption has focus ----------------------------------------------------------------

def test_a_tap_on_a_script_line_while_the_caption_has_focus_selects_that_line(page_phone, app_url):
    page = page_phone
    page.set_viewport_size({"width": 390, "height": 664})
    open_editor(page, app_url, t=9000)
    page.locator("#caption").focus()
    page.wait_for_function("() => document.activeElement.id === 'caption'")
    shot(page, "editor-typing-before-tap")
    marked = page.locator("#script .cur").first.get_attribute("data-seq")
    target = page.evaluate("""(was) => {
      for (const b of document.querySelectorAll('#script button[data-seq]')) {
        const r = b.getBoundingClientRect();
        if (r.y >= 330 && r.bottom <= innerHeight - 4 && b.dataset.seq !== was) return { seq: b.dataset.seq, x: r.x + r.width / 2, y: r.y + r.height / 2 };
      }
      return null;
    }""", marked)
    assert target, "a script line is visible while typing"
    page.touchscreen.tap(target["x"], target["y"])
    page.wait_for_timeout(400)
    now = page.locator("#script .cur").first.get_attribute("data-seq")
    assert now == target["seq"], f"the tap was lost: the line {target['seq']} was tapped, the current line is {now} (was {marked})"


def test_the_typing_layout_comes_back_when_focus_leaves_by_keyboard(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    page.locator("#caption").focus()
    expect(page.locator(".pin")).to_have_css("position", "static")
    page.keyboard.press("Shift+Tab")
    expect(page.locator(".pin")).to_have_css("position", "sticky")


# --- E3: where the script is when the editor opens ----------------------------------------------------------------------------

def current_row(page):
    return page.evaluate("""() => { const r = document.querySelector('#script .cur').getBoundingClientRect();
      const pin = document.querySelector('.pin').getBoundingClientRect();
      return { y: Math.round(r.y), bottom: Math.round(r.bottom), pin: Math.round(pin.bottom), vh: innerHeight, sy: Math.round(scrollY) }; }""")


@pytest.mark.parametrize("t", [9000, 17000])
def test_on_a_phone_the_current_line_is_in_view_under_the_block_when_the_editor_opens(browser, app_url, t):
    context = browser.new_context(viewport={"width": 390, "height": 664}, has_touch=True, is_mobile=True)
    page = context.new_page()
    try:
        open_editor(page, app_url, t=t, query="")
        page.wait_for_timeout(500)
        row = current_row(page)
        shot(page, f"editor-open-deep-{t}")
        assert row["y"] >= row["pin"] - 1 and row["bottom"] <= row["vh"], f"the current line is out of view: {row}"
        before = page.evaluate("scrollY")
        head = page.locator("#scrubber")
        head.focus()
        for _ in range(30):
            head.press("ArrowRight")
        page.wait_for_timeout(400)
        assert abs(page.evaluate("scrollY") - before) <= 44 + 8, f"the first move scrolled the page from {before} to {page.evaluate('scrollY')}"
    finally:
        context.close()


def test_where_nothing_is_pinned_the_page_does_not_scroll_on_load(browser, app_url):
    context = browser.new_context(viewport={"width": 390, "height": 560}, has_touch=True, is_mobile=True)
    page = context.new_page()
    try:
        open_editor(page, app_url, t=17000)
        page.wait_for_timeout(500)
        assert page.evaluate("scrollY") == 0
    finally:
        context.close()


def test_in_two_columns_the_script_scrolls_to_the_current_line_and_the_page_stays(browser, app_url):
    context = browser.new_context(viewport={"width": 1280, "height": 480})
    page = context.new_page()
    page.set_default_timeout(10_000)
    open_editor(page, app_url, t=17000)
    page.wait_for_timeout(500)
    seen = page.evaluate("""() => { const box = document.querySelector('.lines').getBoundingClientRect();
      const r = document.querySelector('#script .cur').getBoundingClientRect();
      return { sy: scrollY, top: document.querySelector('.lines').scrollTop, inside: r.y >= box.y && r.bottom <= box.bottom }; }""")
    context.close()
    assert seen["sy"] == 0 and seen["top"] > 0 and seen["inside"], seen


# --- E4: the finished GIF in a short window ---------------------------------------------------------------------------------------

PICTURE_IN_VIEW = """() => { const b = document.querySelector('figure.pic').getBoundingClientRect(); return b.y >= 0 && b.bottom <= innerHeight; }"""


def test_in_a_landscape_window_the_picture_is_brought_into_view_when_the_gif_is_made_and_when_it_is_ready(browser, app_url):
    context = browser.new_context(viewport={"width": 740, "height": 360}, has_touch=True, is_mobile=True)
    page = context.new_page()
    page.set_default_timeout(10_000)
    held = []
    try:
        open_gif(page, app_url, t=2000)
        assert page.locator(".pin").evaluate("el => getComputedStyle(el).display") == "contents", "nothing is pinned here"
        page.evaluate(TALL)
        page.route("**/api/clip", lambda route: held.append(route))
        page.evaluate("document.getElementById('make-gif').scrollIntoView({ block: 'center' })")
        assert not page.evaluate(PICTURE_IN_VIEW), "the picture starts out of view"
        page.evaluate("document.getElementById('make-gif').click()")
        page.wait_for_function("() => document.querySelector('[data-busy]') && !document.querySelector('[data-busy]').hidden")
        page.wait_for_timeout(600)
        shot(page, "editor-landscape-making")
        page.wait_for_function(PICTURE_IN_VIEW, timeout=3000)
        page.evaluate("window.scrollTo(0, 400)")
        assert not page.evaluate(PICTURE_IN_VIEW)
        while not held:
            page.wait_for_timeout(50)
        held[0].continue_()
        expect(page.locator("#kind")).to_be_visible(timeout=MADE)
        page.wait_for_timeout(600)
        shot(page, "editor-landscape-made")
        page.wait_for_function(PICTURE_IN_VIEW, timeout=3000)
    finally:
        context.close()


# --- E5: a GIF is never shorter than half a second ----------------------------------------------------------------------------------

def ends(page) -> tuple[int, int]:
    return tuple(page.evaluate("[Number(document.getElementById('gif-start').value), Number(document.getElementById('gif-end').value)]"))


def test_the_two_ends_cannot_come_closer_than_half_a_second_by_keys_or_steps(page_wide, app_url):
    page = page_wide
    open_gif(page, app_url, t=2000)
    start, end = ends(page)
    hi = page.locator("#gif-end")
    hi.focus()
    for _ in range(200):
        hi.press("ArrowLeft")
    start, end = ends(page)
    assert end - start >= 500, f"the span shrank to {end - start} ms by keys"
    for _ in range(40):
        page.locator("[data-end=end][data-gif-step='-1']").click()
    start, end = ends(page)
    assert end - start >= 500, f"the span shrank to {end - start} ms by the step arrows"
    lo = page.locator("#gif-start")
    lo.focus()
    for _ in range(200):
        lo.press("ArrowRight")
    start, end = ends(page)
    assert end - start >= 500, f"the span shrank to {end - start} ms by moving the start"
    lo.press("End")
    start, end = ends(page)
    assert end - start >= 500, f"the span shrank to {end - start} ms with End"


def test_the_ends_cannot_be_dragged_closer_than_half_a_second(page_phone, app_url):
    page = page_phone
    open_gif(page, app_url, t=2000)
    handle = page.locator("#gif-span .h.r").bounding_box()
    x, y = handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x - 200, y, steps=10)
    page.mouse.up()
    page.wait_for_timeout(300)
    start, end = ends(page)
    assert end - start >= 500, f"the span shrank to {end - start} ms by dragging"


def test_at_the_end_of_the_file_the_default_span_keeps_its_usual_length(page_phone, app_url):
    page = page_phone
    page.goto(f"{app_url}/edit/{ITEM}?t=20000&mode=gif", wait_until="domcontentloaded")    # the ends do not wait for the small frames
    page.wait_for_function("() => document.getElementById('gif-length').textContent !== ''")
    start, end = ends(page)
    assert end - start >= 1000, f"the default span at the end of the file is {end - start} ms"
    assert end <= 20000


# --- E6: under 640 px high nothing is pinned -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("height", [553, 600, 639])
def test_in_one_column_under_640_px_high_nothing_is_pinned(browser, app_url, height):
    context = browser.new_context(viewport={"width": 375, "height": height}, has_touch=True, is_mobile=True)
    page = context.new_page()
    try:
        open_editor(page, app_url)
        page.evaluate(TALL)
        assert page.locator(".pin").evaluate("el => getComputedStyle(el).display") == "contents"
        assert page.locator(".stage").evaluate("el => getComputedStyle(el).position") == "static"
        before = page.locator("#caption").bounding_box()["y"]
        page.evaluate("window.scrollBy(0, 300)")
        page.wait_for_function("() => scrollY >= 250")
        assert page.locator("#caption").bounding_box()["y"] < before - 200, "the caption scrolls with the page"
    finally:
        context.close()


def test_at_640_px_high_the_block_is_pinned(browser, app_url):
    context = browser.new_context(viewport={"width": 375, "height": 640}, has_touch=True, is_mobile=True)
    page = context.new_page()
    try:
        open_editor(page, app_url)
        assert page.locator(".pin").evaluate("el => getComputedStyle(el).position") == "sticky"
    finally:
        context.close()


# --- E7: the header at 200 % zoom -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("width", [195, 240, 270])
def test_in_a_very_narrow_window_the_header_keeps_back_the_modes_and_random_reachable(browser, app_url, width):
    context = browser.new_context(viewport={"width": width, "height": 332}, has_touch=True, is_mobile=True)
    page = context.new_page()
    try:
        open_editor(page, app_url, query="&mode=gif")
        seen = page.evaluate("""() => [...document.querySelectorAll('.bar a, .bar button')].filter((el) => el.getClientRects().length).map((el) => {
          const b = el.getBoundingClientRect();
          const at = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
          return { what: el.getAttribute('aria-label') || el.textContent.trim(), x: Math.round(b.x), right: Math.round(b.right), y: Math.round(b.y),
                   inside: b.x >= 0 && b.right <= innerWidth, top: !!at && (at === el || el.contains(at) || at.contains(el)) };
        })""")
        shot(page, f"editor-header-{width}")
        assert [s["what"] for s in seen] == ["Back", "Meme", "Strip", "GIF", "Random"], seen
        assert all(s["inside"] and s["top"] for s in seen), seen
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        context.close()


# --- E8: a long word in the script ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", [(390, 664), (1280, 800)], ids=["phone", "wide"])
def test_a_long_unbroken_word_wraps_inside_the_script_row(browser, app_url, size):
    context = browser.new_context(viewport={"width": size[0], "height": size[1]})
    page = context.new_page()
    try:
        open_editor(page, app_url)
        page.evaluate("""() => { const span = document.querySelector('#script button[data-seq] span'); span.textContent = 'Supercalifragilisticexpialidocious'.repeat(3); }""")
        seen = page.evaluate("""() => { const b = document.querySelector('#script button[data-seq]'); const s = b.querySelector('span');
          return { over: b.scrollWidth - b.clientWidth, right: Math.round(s.getBoundingClientRect().right), edge: Math.round(b.getBoundingClientRect().right), vw: innerWidth }; }""")
        shot(page, f"editor-longword-{size[0]}")
        assert seen["over"] <= 0 and seen["right"] <= seen["edge"], seen
    finally:
        context.close()


# --- short windows: the first view holds the controls, and the page does not scroll for a caption ---------------------------

FIRST_VIEW = """() => {
  const low = (sel) => { const b = document.querySelector(sel).getBoundingClientRect(); return Math.round(b.bottom); };
  return { step: low('.step'), caption: low('#caption'), send: low('[data-send] [data-act=save]'), picture: Math.round(document.querySelector('figure.pic').getBoundingClientRect().height),
           window: innerHeight, over: document.documentElement.scrollWidth - document.documentElement.clientWidth };
}"""


def test_in_a_640_by_400_window_the_first_control_and_the_send_row_are_in_the_first_view(browser, app_url):
    context = browser.new_context(viewport={"width": 640, "height": 400}, device_scale_factor=1)
    page = context.new_page()
    page.set_default_timeout(10_000)
    try:
        open_editor(page, app_url, t=5000)
        seen = page.evaluate(FIRST_VIEW)
        assert seen["over"] <= 0, seen
        assert max(seen["step"], seen["caption"], seen["send"]) <= seen["window"], f"below the fold: {seen}"
    finally:
        context.close()


def test_at_320_px_wide_the_editor_does_not_scroll_sideways(browser, app_url):
    context = browser.new_context(viewport={"width": 320, "height": 640}, has_touch=True, is_mobile=True, device_scale_factor=1)
    page = context.new_page()
    page.set_default_timeout(10_000)
    try:
        open_editor(page, app_url, t=5000)
        assert page.evaluate(FIRST_VIEW)["over"] <= 0
    finally:
        context.close()


@pytest.mark.parametrize("size", [(1280, 800), (1366, 768)], ids=["1280x800", "1366x768"])
def test_in_two_columns_a_three_line_caption_and_the_hold_line_do_not_make_the_page_scroll(browser, app_url, size):
    """The picture gives way to what grows under it: the three-line caption and, on a plain address, the hold line."""
    context = browser.new_context(viewport={"width": size[0], "height": size[1]}, device_scale_factor=1)
    context.add_init_script("Object.defineProperty(window, 'isSecureContext', { value: false });")
    page = context.new_page()
    page.set_default_timeout(10_000)
    try:
        open_editor(page, app_url, t=5000)
        words = " ".join(["word"] * 45)
        page.locator("#caption").fill(words)
        settle(page)
        seen = page.evaluate("() => ({ scroll: document.documentElement.scrollHeight, window: innerHeight, caption: Math.round(document.getElementById('caption').getBoundingClientRect().height) })")
        assert seen["scroll"] <= seen["window"], f"the page scrolls: {seen}"
    finally:
        context.close()
