"""The editor in a real browser: the counts from the design rules, the scrubber, the caption, the script and Options.

Waits are on something the page shows or does, never on the clock. The shared guard in conftest fails any test that
logs a console error."""
from __future__ import annotations

import contextlib
import itertools
import json
import re
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from .conftest import ITEM, PHONE, WIDE

pytestmark = pytest.mark.browser

# The words the copy rules forbid, as whole words (rule 7), and the terms kept off the main path (rule 9).
BANNED = re.compile(r"\b(please|simply|just|easily|quickly|now|successfully|oops|sorry|invalid|we|our|your|click|utilise|"
                    r"etc|webp|preset|bitrate|codec|facet|index|crawl|cue|lane|cache|offset)\b", re.I)


def open_editor(page, base: str, t: int = 5000, item: int = ITEM, query: str = "") -> None:
    page.goto(f"{base}/edit/{item}?t={t}{query}", wait_until="domcontentloaded")   # the first frame can take a while
    page.locator("#script button").first.wait_for()
    wait_for_picture(page)
    wait_fit(page)


def open_editor_with_frame_length(page, base: str, t: int) -> None:
    """Open the editor and let the scrubber's own fetch of the file's frame length answer: until it has, a step is a default one."""
    with page.expect_response(lambda r: r.url.split("?")[0].endswith(f"/api/items/{ITEM}/media")):
        open_editor(page, base, t=t)


def wait_fit(page) -> None:
    """The editor's fit pass (a frame after the pinned block changes size) has caught up: --pin is the block's height."""
    page.wait_for_function("""() => { const e = document.getElementById('editor'); const p = e && e.querySelector('.pin');
      return !p || e.style.getPropertyValue('--pin') === Math.round(p.getBoundingClientRect().height) + 'px'; }""")


def wait_for_picture(page) -> None:
    """The finished picture from the server is on screen: a blob image that has loaded."""
    page.wait_for_function("() => { const i = document.getElementById('pic'); return i.src.startsWith('blob:') && i.complete && i.naturalWidth > 1; }")


def forgive(page, status: int) -> None:
    """The browser logs a console error for every failed request, and the test made that request fail on purpose."""
    page.guard.forgive(status)


def address_t(page) -> int:
    """The moment in the address, read inside the page: page.url is Playwright's copy and can lag a replaceState."""
    return int(page.evaluate("() => Number(new URL(location.href).searchParams.get('t'))"))


def clock_text(page) -> str:
    return page.locator("#clock").inner_text()


def interface_text(page) -> str:
    """The words of the interface on the screen: header, stage and caption row (not the script, the title or the clock)."""
    return page.evaluate("""() => {
      const parts = [...document.querySelectorAll('.bar a, .bar button, .make button, .make a, .make .hint, .make .err')]
        .filter((el) => el.getClientRects().length && !el.closest('[hidden]'));
      return parts.map((el) => el.innerText.trim()).filter(Boolean).join(' ');
    }""")


# --- the counts -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", [PHONE, WIDE], ids=["phone", "wide"])
def test_the_counts_hold_on_the_rendered_page(browser, app_url, size):
    context = browser.new_context(viewport=size, has_touch=size is PHONE, is_mobile=size is PHONE, color_scheme="light")
    page = context.new_page()
    try:
        open_editor(page, app_url)
        shown = page.locator(".btn.main:visible")
        assert shown.count() == 1, "one filled button per screen"
        choices = page.locator(".make button:visible, .make a:visible")
        assert choices.count() <= 5, f"{choices.count()} main choices: {choices.all_inner_texts()}"
        controls = page.locator(".bar a:visible, .bar button:visible, .make button:visible, .make a:visible")
        text = interface_text(page)
        assert len(text.split()) <= 30, f"{len(text.split())} words: {text}"
        assert not BANNED.search(text), text
        for label in filter(None, controls.all_inner_texts()):
            assert len(label.split()) <= 3 and not label.endswith(".") and label[0].isupper(), label      # verb first is read by a person
        assert page.locator(".make p:visible").count() == 0, "no sentence under a control while Share can work"
        assert page.locator("button:disabled").count() == 0, "no disabled button"
        if size is PHONE:
            for el in page.locator(".bar .icon, .bar .btn, .make .btn, .make textarea, .step").all():
                box = el.bounding_box()
                if box and el.is_visible():
                    assert box["height"] >= 44 and box["width"] >= 44, (el.inner_text(), box)
            assert page.locator("#track").bounding_box()["height"] >= 44
            assert page.locator("figure.pic").bounding_box()["height"] <= PHONE["height"] * 0.36, "about a third of the screen"
    finally:
        context.close()


def test_one_name_and_one_word_per_action_in_the_options_sheet(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    page.locator("[data-open-sheet=options]").click()
    sheet = page.locator("#options")
    expect(sheet).to_be_visible()
    words = sheet.inner_text()
    assert not BANNED.search(words), words
    assert sheet.locator("button:visible").all_inner_texts() == ["", "Top", "Bottom", "Small", "Medium", "Large", "Earlier", "On time", "Later", "Detect again", "Never crop"]
    assert page.locator("#options .opt:not([hidden]) button").count() == 10
    assert sheet.locator("details, [aria-expanded]").count() == 0, "nothing opens inside the sheet"
    assert "File" not in words, "the File row is for GIF mode only"


def test_sheet_buttons_and_script_rows_are_44_px_at_phone_width(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    expect(page.locator("#script button").first).to_be_visible()
    rows = page.locator("#script button:visible")
    assert rows.count() > 0
    for el in rows.all():
        box = el.bounding_box()
        assert box["height"] >= 44 and box["width"] >= 44, ("script row", el.inner_text(), box)
    page.locator("[data-open-sheet=options]").click()
    expect(page.locator("#options")).to_be_visible()
    buttons = page.locator("#options button:visible")
    assert buttons.count() == 11
    for el in buttons.all():
        box = el.bounding_box()
        assert box["height"] >= 44 and box["width"] >= 44, ("sheet button", el.inner_text(), box)


# --- the address and the picture ----------------------------------------------------------------------------------------

def test_the_picture_is_the_finished_file_and_the_address_keeps_the_moment(page_phone, app_url):
    page = page_phone
    with page.expect_request(lambda r: r.url.endswith("/api/meme") and r.method == "POST") as first:
        open_editor(page, app_url, t=5000)
    body = json.loads(first.value.post_data)
    assert body["item"] == ITEM and body["t"] == 5000 and body["height"] == 720
    assert body["style"] == {"font": "noto", "uppercase": False}
    assert [b["position"] for b in body["boxes"]] == ["bottom"] and body["boxes"][0]["text"]
    page.locator("[data-step='1']").click()
    page.wait_for_function("t => new URL(location.href).searchParams.get('t') != t", arg="5000")
    moved = address_t(page)
    assert 5000 < moved <= 5100
    page.reload()
    page.locator("#script button").first.wait_for()
    assert address_t(page) == moved and clock_text(page) == f"0:{moved // 1000:02d}.{moved % 1000 // 100}"


def test_a_reload_of_an_old_address_without_a_time_opens_at_the_start(page_phone, app_url):
    page = page_phone
    page.goto(f"{app_url}/edit/{ITEM}")
    page.locator("#script button").first.wait_for()
    assert clock_text(page) == "0:00.0"


def test_a_picture_that_cannot_be_made_says_so_once_and_try_again_works(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    before = page.locator("#pic").get_attribute("src")
    state = {"fail": True}

    def answer(route):
        if state["fail"]:
            route.fulfill(status=502, content_type="application/json", body='{"error": "The file for this title could not be read. Try again."}')
        else:
            route.continue_()

    page.route("**/api/meme", answer)
    page.locator("#caption").fill("another one")
    expect(page.locator("#pic-fail")).to_be_visible()
    assert page.locator("#pic").get_attribute("src") == before, "the last picture stays up"
    assert page.locator("#pic-fail p").inner_text() == "Couldn't make this frame."
    state["fail"] = False
    page.locator("#pic-retry").click()
    expect(page.locator("#pic-fail")).to_be_hidden()
    expect(page.locator("#caption")).to_be_focused()            # focus was on the hidden button: it moves on
    wait_for_picture(page)
    assert page.locator("#pic").get_attribute("src") != before
    page.unroute("**/api/meme")
    forgive(page, 502)


# --- the caption ----------------------------------------------------------------------------------------------------------

def test_typing_cancels_the_earlier_request_and_no_stale_picture_arrives_late(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url)
    sent: list[str] = []
    held: list = []
    tiny = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360f8cfc00000030101001e2a7c8a0000000049454e44ae426082")

    def slow_first(route):
        text = (json.loads(route.request.post_data)["boxes"] or [{"text": ""}])[0]["text"]
        sent.append(text)
        if text.endswith("a"):
            held.append(route)          # the first one answers last, and with a 1x1 picture that must never be shown
            return
        route.continue_()

    page.evaluate("""() => { window.__signals = []; const real = window.fetch.bind(window);
      window.fetch = (input, init) => { if (init?.signal && String(input).endsWith('/api/meme')) window.__signals.push(init.signal);
        return real(input, init); }; }""")
    page.route("**/api/meme", slow_first)
    box = page.locator("#caption")
    box.fill("a")
    page.wait_for_function("() => window.__signals.length === 1")      # the request for 'a' has been made, after the debounce
    shown = page.locator("#pic").get_attribute("src")
    box.fill("final words")
    page.wait_for_function("src => document.getElementById('pic').src !== src", arg=shown)    # the final picture, not 'a'
    wait_for_picture(page)
    for late in held:
        with contextlib.suppress(Exception):           # the page cancelled it: that is the point
            late.fulfill(status=200, content_type="image/png", body=tiny)
    page.wait_for_load_state("networkidle")
    assert page.evaluate("document.getElementById('pic').naturalWidth") > 1, "the stale 1x1 picture was shown"
    assert sent[-1] == "final words"
    aborted = page.evaluate("window.__signals.map((signal) => signal.aborted)")
    assert aborted[0] is True and aborted[-1] is False, f"the earlier request was not aborted: {aborted}"
    page.unroute("**/api/meme")


def test_quick_typing_makes_one_request_for_the_final_text(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url)
    texts: list[str] = []
    page.on("request", lambda r: texts.append((json.loads(r.post_data)["boxes"] or [{"text": ""}])[0]["text"])
            if r.url.endswith("/api/meme") and r.method == "POST" else None)
    with page.expect_request(lambda r: r.url.endswith("/api/meme") and r.method == "POST"):
        page.locator("#caption").fill("")                        # the empty caption is asked for too, after the debounce
    wait_for_picture(page)
    texts.clear()
    with page.expect_request(lambda r: r.url.endswith("/api/meme") and r.method == "POST"):
        page.locator("#caption").press_sequentially("abcdef")    # no delay between the keys: well inside 150 ms
    page.wait_for_function("() => document.getElementById('pic').alt.includes('abcdef')")
    wait_for_picture(page)
    page.wait_for_load_state("networkidle")
    assert texts == ["abcdef"], texts


def test_a_busy_answer_is_retried_and_the_picture_still_arrives(page_wide, app_url):
    page = page_wide
    seen = {"n": 0}

    def busy_once(route):
        seen["n"] += 1
        if seen["n"] == 1:
            route.fulfill(status=429, headers={"Retry-After": "0"}, content_type="application/json",
                          body='{"error": "Plexiac is busy rendering. Try again in a moment."}')
        else:
            route.continue_()

    page.route("**/api/meme", busy_once)
    page.goto(f"{app_url}/edit/{ITEM}?t=5000", wait_until="domcontentloaded")
    wait_for_picture(page)
    assert seen["n"] >= 2
    expect(page.locator("#pic-fail")).to_be_hidden()
    page.unroute("**/api/meme")
    forgive(page, 429)


def test_the_editor_names_the_characters_no_font_draws_and_clears_the_note_when_they_go(page_wide, app_url):
    open_editor(page_wide, app_url)
    note = page_wide.locator("#caption-missing")
    expect(note).to_have_text("")
    page_wide.locator("#caption").fill("ok 漢")
    expect(note).to_contain_text("漢")
    page_wide.locator("#caption").fill("ok")
    expect(note).to_have_text("")


def test_the_caption_is_the_line_with_speaker_dashes_removed_and_an_empty_box_means_none(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url, t=5000)
    line = page.locator("#script .cur span").inner_text()
    assert page.locator("#caption").input_value() == re.sub(r"\s+-\s+", "\n", re.sub(r"^-\s*", "", line))
    with page.expect_request(lambda r: r.url.endswith("/api/meme")) as request:
        page.locator("#caption").fill("")
    assert json.loads(request.value.post_data)["boxes"] == []


def test_tapping_a_line_with_speaker_dashes_puts_each_speaker_on_a_row(page_wide, app_url):
    page = page_wide

    def with_dashes(route):
        response = route.fetch()
        body = re.sub(r'("end_ms": \d+, "seq": 0, "start_ms": \d+, "text": )"[^"]*"', r'\1"- Salt. - Rope."', response.text())
        route.fulfill(response=response, body=body)

    page.route(re.compile(r"/edit/\d+\?"), with_dashes)
    open_editor(page, app_url, t=5000)
    first = page.locator("#script button[data-seq='0']")
    expect(first.locator("span")).to_have_text("- Salt. - Rope.")
    first.click()
    assert page.locator("#caption").input_value() == "Salt.\nRope."
    page.unroute(re.compile(r"/edit/\d+\?"))


def test_on_a_phone_the_stage_lets_go_while_the_caption_has_the_keyboard(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    assert page.locator(".pin").evaluate("el => getComputedStyle(el).position") == "sticky"   # the stage is inside it
    big = page.locator("figure.pic").bounding_box()["height"]
    page.locator("#caption").focus()
    expect(page.locator(".pin")).to_have_css("position", "static")
    expect(page.locator(".stage")).to_have_css("position", "static")
    assert page.locator("figure.pic").bounding_box()["height"] < big


ON_TOP = """(el) => { const b = el.getBoundingClientRect();
  const at = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
  return !!at && (at === el || el.contains(at) || at.contains(el)) && b.y >= 0 && b.bottom <= innerHeight; }"""
TALL = "document.getElementById('script').style.setProperty('min-height', '1600px')"   # room to scroll, whatever the film


@pytest.mark.parametrize("query, controls", [("", ["#caption", "[data-act=save]", "[data-options]"]),
                                              ("&mode=gif", ["#caption", "#make-gif", "[data-options]"])],
                         ids=["meme", "gif"])
def test_on_a_phone_the_caption_and_the_buttons_stay_put_while_the_script_scrolls(page_phone, app_url, query, controls):
    page = page_phone
    open_editor(page, app_url, query=query)
    page.evaluate(TALL)
    before = {c: page.locator(c).bounding_box() for c in controls}
    first_line = page.locator("#script button").first.bounding_box()["y"]
    page.evaluate("window.scrollBy(0, 500)")
    page.wait_for_function("() => scrollY >= 400")
    assert page.locator("#script button").first.bounding_box()["y"] < first_line - 300, "the script moved"
    for control in controls:
        now = page.locator(control).bounding_box()
        assert all(abs(now[k] - before[control][k]) < 1 for k in now), f"{control} moved with the script"
        assert page.locator(control).evaluate(ON_TOP), f"{control} is covered or off the screen"


def test_on_a_phone_a_line_scrolled_into_view_lands_below_the_pinned_buttons(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    page.evaluate(TALL)
    last = page.locator("#script li").last
    last.evaluate("el => el.scrollIntoView({ block: 'nearest' })")
    page.evaluate("window.scrollBy(0, 300)")
    first = page.locator("#script li").first
    first.evaluate("el => el.scrollIntoView({ block: 'nearest' })")
    pinned_bottom = page.locator(".make").bounding_box()
    assert first.bounding_box()["y"] >= pinned_bottom["y"] + pinned_bottom["height"] - 1, "the line is under the buttons"


def test_the_pinned_block_is_never_taller_than_the_window_so_the_buttons_can_be_reached(browser, app_url):
    context = browser.new_context(viewport={"width": 390, "height": 640}, has_touch=True, is_mobile=True)
    page = context.new_page()
    try:
        open_editor(page, app_url, query="&mode=gif")
        page.evaluate(TALL)
        page.locator("#caption").fill(chr(10).join(f"line {n} of a long caption" for n in range(1, 11)))
        page.locator("#caption").blur()
        page.wait_for_function("() => document.querySelector('.pin').getBoundingClientRect().bottom <= 640 - 60")   # the fit pass has shrunk the figure
        pin = page.locator(".pin")
        assert pin.evaluate("el => getComputedStyle(el).position") == "sticky"
        box = pin.bounding_box()
        assert box["y"] + box["height"] <= 640 - 60, "a line of the script still shows below the block"
        page.evaluate("window.scrollBy(0, 300)")
        make = page.locator("#make-gif")
        make.scroll_into_view_if_needed()
        assert make.evaluate(ON_TOP), "Make GIF cannot be reached"
        assert page.locator("#caption").bounding_box()["height"] <= 100, "the caption box stops growing at three lines"
    finally:
        context.close()


def test_in_a_short_window_moving_the_head_does_not_scroll_the_page(browser, app_url):
    context = browser.new_context(viewport={"width": 390, "height": 560}, has_touch=True, is_mobile=True)
    page = context.new_page()
    try:
        open_editor(page, app_url, t=2000)
        page.evaluate(TALL)
        assert page.locator(".pin").evaluate("el => getComputedStyle(el).display") == "contents", "nothing is pinned here"
        marked = page.locator("#script .cur").first.get_attribute("data-seq")
        head = page.locator("#scrubber")
        head.focus()
        for _ in range(60):
            head.press("ArrowRight")
        page.wait_for_function("was => { const cur = document.querySelector('#script .cur'); return !!cur && cur.dataset.seq !== was; }",
                               arg=marked)                    # another line is the current one now
        page.wait_for_timeout(300)
        assert page.evaluate("scrollY") == 0, "the page moved under the finger"
    finally:
        context.close()


# --- the scrubber ---------------------------------------------------------------------------------------------------------

def test_the_strip_has_twelve_frames_a_head_and_a_range_that_reads_out_the_time(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url, t=9000)
    page.wait_for_function("() => document.querySelectorAll('#thumbs img').length === 12")
    scrubber = page.locator("#scrubber")
    assert scrubber.get_attribute("type") == "range"
    assert scrubber.get_attribute("aria-valuetext") == clock_text(page) == "0:09.0"
    head = page.locator("#head")
    assert float(head.evaluate("el => el.style.getPropertyValue('--x')")) > 0
    styled = page.locator("[style]").evaluate_all("els => els.map((el) => el.getAttribute('style'))")
    assert len(styled) <= 3 and all(re.fullmatch(r"\s*--[a-z-]+:[^;]*;?\s*", s) for s in styled), styled   # custom properties only: the head, the pinned height, the tallest picture


def test_keys_on_the_scrubber_arrows_page_home_end(page_wide, app_url):
    page = page_wide
    open_editor_with_frame_length(page, app_url, t=9000)
    page.wait_for_function("() => document.querySelectorAll('#thumbs img').length === 12")
    page.locator("#scrubber").focus()
    start = address_t(page)
    frame_ms = page.request.get(f"{app_url}/api/items/{ITEM}/media").json()["frame_ms"]
    page.keyboard.press("ArrowRight")
    page.wait_for_function("t => Number(new URL(location.href).searchParams.get('t')) !== t", arg=start)
    one_frame = address_t(page) - start
    assert abs(one_frame - frame_ms) <= 1, (one_frame, frame_ms)
    page.keyboard.press("PageDown")
    page.wait_for_function("t => Number(new URL(location.href).searchParams.get('t')) < t", arg=start + one_frame)
    assert abs(address_t(page) - (start + one_frame - 1000)) <= 1
    spoken = page.locator("#scrubber").get_attribute("aria-valuetext")
    assert spoken == clock_text(page)
    before = address_t(page)
    page.keyboard.press("Home")
    page.wait_for_function("t => Number(new URL(location.href).searchParams.get('t')) < t - 1000", arg=before)
    assert address_t(page) == 0, "Home is the start of the window"
    page.keyboard.press("End")
    page.wait_for_function("() => Number(new URL(location.href).searchParams.get('t')) > 10000")
    end = int(page.locator("#scrubber").get_attribute("max"))
    assert address_t(page) == min(end, 19999), "End is the far end of the window, inside the file"


def test_one_tap_on_a_chevron_is_one_real_frame_and_holding_repeats_then_slides(page_wide, app_url):
    page = page_wide
    open_editor_with_frame_length(page, app_url, t=3000)
    page.wait_for_function("() => document.querySelectorAll('#thumbs img').length === 12")
    frame_ms = page.request.get(f"{app_url}/api/items/{ITEM}/media").json()["frame_ms"]
    forward = page.locator("[data-step='1']")
    forward.click()
    page.wait_for_function("t => Number(new URL(location.href).searchParams.get('t')) > t", arg=3000)
    assert abs((address_t(page) - 3000) - frame_ms) <= 1, "one tap is one frame of the file"
    back = page.locator("[data-step='-1']")
    after_one = address_t(page)
    back.click()
    page.wait_for_function("t => Number(new URL(location.href).searchParams.get('t')) < t", arg=after_one)
    assert abs(address_t(page) - 3000) <= 1
    box = forward.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.evaluate("""() => { window.__seen = []; const range = document.getElementById('scrubber');
      window.__timer = setInterval(() => { const v = Number(range.value), last = window.__seen.at(-1);
        if (!last || last.v !== v) window.__seen.push({ v, at: performance.now() }); }, 15); }""")
    page.mouse.down()
    page.wait_for_timeout(2200)                           # the waiting here is the hold itself
    page.mouse.up()
    seen = page.evaluate("() => { clearInterval(window.__timer); return window.__seen; }")
    steps = [round(b["v"] - a["v"]) for a, b in itertools.pairwise(seen)]
    by_seconds = [i for i, d in enumerate(steps) if abs(d) >= 1000]
    assert by_seconds, f"holding never went second by second: {steps}"
    assert by_seconds[0] >= 3, f"the hold went by whole seconds at once: {steps}"
    assert all(abs(d - frame_ms) <= 1 for d in steps[:by_seconds[0]]), f"frame by frame comes first: {steps}"
    assert all(abs(d - 1000) <= 1 for d in steps[by_seconds[0]:by_seconds[0] + 3])
    page.wait_for_function("t => Number(new URL(location.href).searchParams.get('t')) > t + 3000", arg=3000)
    wait_for_picture(page)


@pytest.fixture(scope="module")
def long_app_url(tmp_path_factory):
    """A server whose one file is long enough for the 24 second window to slide."""
    from plexiac import demo

    from .conftest import serve
    data = tmp_path_factory.mktemp("long-demo") / "data"
    demo.build(data, episodes=1, limit=1, seconds=70)
    with serve(data) as url:
        yield url


def test_holding_a_chevron_slides_the_window_on_when_the_head_reaches_its_end(browser, long_app_url):
    context = browser.new_context(viewport=WIDE, color_scheme="light")
    page = context.new_page()
    try:
        open_editor(page, long_app_url, t=12000, item=1)
        page.wait_for_function("() => document.querySelectorAll('#thumbs img').length === 12")
        first_window = page.locator("#scrubber").get_attribute("min")
        assert first_window == "0"
        forward = page.locator("[data-step='1']").bounding_box()
        page.mouse.move(forward["x"] + forward["width"] / 2, forward["y"] + forward["height"] / 2)
        page.mouse.down()
        page.wait_for_function("() => Number(document.getElementById('scrubber').value) > 24000")   # the address waits for the release
        page.mouse.up()
        page.wait_for_function("() => document.getElementById('scrubber').min !== '0'")
        assert page.locator("#thumbs img").count() == 12
        assert float(page.locator("#head").evaluate("el => el.style.getPropertyValue('--x')")) < 100
        wait_for_picture(page)
    finally:
        context.close()


def test_dragging_shows_a_small_frame_and_the_exact_one_is_asked_for_on_release(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url, t=9000)
    page.wait_for_function("() => document.querySelectorAll('#thumbs img').length === 12")
    asked: list[int] = []
    page.on("request", lambda r: asked.append(json.loads(r.post_data)["t"]) if r.url.endswith("/api/meme") and r.method == "POST" else None)
    track = page.locator("#track").bounding_box()
    y = track["y"] + track["height"] / 2
    page.mouse.move(track["x"] + track["width"] * 0.5, y)
    page.mouse.down()
    page.mouse.move(track["x"] + track["width"] * 0.8, y, steps=8)
    shown = page.locator("#pic").get_attribute("src")
    assert "/api/frame" in shown and "h=120" in shown, "a small frame stands in while dragging"
    assert asked == [], "nothing exact is asked for until release"
    page.mouse.up()
    page.wait_for_function("() => document.getElementById('pic').src.startsWith('blob:')")
    assert len(asked) == 1 and abs(asked[0] - address_t(page)) <= 1
    assert address_t(page) > 9000


def test_dragging_away_and_back_to_the_start_still_asks_for_the_exact_frame(page_wide, app_url):
    """No "change" event fires when the value ends where the drag began, so release itself must ask for the picture."""
    page = page_wide
    open_editor(page, app_url, t=9000)
    page.wait_for_function("() => document.querySelectorAll('#thumbs img').length === 12")
    page.evaluate("() => { document.getElementById('scrubber').step = '1000'; }")   # coarse steps: coming back lands on the same value
    track = page.locator("#track").bounding_box()
    y = track["y"] + track["height"] / 2
    start_x = track["x"] + track["width"] * (page.evaluate("() => { const r = document.getElementById('scrubber'); return (r.value - r.min) / (r.max - r.min); }"))
    page.mouse.move(start_x, y)
    page.mouse.down()
    page.mouse.move(start_x + track["width"] * 0.3, y, steps=8)
    assert "h=120" in page.locator("#pic").get_attribute("src"), "a small frame stands in while dragging"
    page.mouse.move(start_x, y, steps=8)
    asked: list[int] = []
    page.on("request", lambda r: asked.append(json.loads(r.post_data)["t"]) if r.url.endswith("/api/meme") and r.method == "POST" else None)
    page.mouse.up()
    wait_for_picture(page)
    assert len(asked) == 1, "the full picture is asked for once, on release"
    with page.expect_download() as download:
        page.locator("[data-act=save]").click()
    assert download.value.suggested_filename.endswith(".jpg")


def test_a_tap_on_the_strip_moves_there(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url, t=9000)
    page.wait_for_function("() => document.querySelectorAll('#thumbs img').length === 12")
    track = page.locator("#track").bounding_box()
    page.mouse.click(track["x"] + track["width"] * 0.9, track["y"] + track["height"] / 2)
    page.wait_for_function("() => Number(new URL(location.href).searchParams.get('t')) > 14000")
    wait_for_picture(page)


# --- the script -------------------------------------------------------------------------------------------------------------

def test_the_current_line_is_marked_and_a_tap_on_a_line_moves_the_scrubber_and_fills_the_caption(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url, t=5000)
    current = page.locator("#script .cur")
    assert current.count() == 1 and current.get_attribute("aria-current") == "true"
    other = page.locator("#script button:not(.cur)[data-seq]").nth(4)
    text = other.locator("span").inner_text()
    stamp = other.locator("time").inner_text()
    other.click()
    expect(page.locator("#script .cur")).to_have_text(re.compile(re.escape(stamp)))
    assert page.locator("#caption").input_value() == re.sub(r"\s+-\s+", "\n", re.sub(r"^-\s*", "", text))
    assert address_t(page) // 1000 in range(int(stamp.split(":")[0]) * 60 + int(stamp.split(":")[1]) - 1,
                                             int(stamp.split(":")[0]) * 60 + int(stamp.split(":")[1]) + 5)
    wait_for_picture(page)


def test_more_lines_load_as_the_head_moves_past_what_is_loaded(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url, t=0)
    before = page.locator("#script button[data-seq]").count()
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url) if "/lines" in r.url else None)
    page.locator("#scrubber").focus()
    for _ in range(3):
        page.keyboard.press("End")
        page.wait_for_timeout(100)
        page.keyboard.press("PageUp")
    page.wait_for_function("n => document.querySelectorAll('#script button[data-seq]').length > n", arg=before)
    assert any("after=" in u for u in requests)


def test_loading_more_lines_keeps_the_focused_row_and_the_scroll_position(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url)
    kept = page.evaluate("""async () => {
      const src = document.querySelector('script[src*="editor.js"]').src.replace('editor.js', 'editor-script.js');
      const { createScript } = await import(src);
      const scroller = document.createElement('div');
      const list = document.createElement('ol');
      scroller.className = 'lines';
      scroller.append(list);
      document.body.append(scroller);
      const lines = [0, 1, 2].map((seq) => ({ seq, start_ms: seq * 2000, end_ms: seq * 2000 + 1500, text: 'line ' + seq }));
      const script = createScript({ list, itemId: 1, href: (p) => p, moreBefore: false, moreAfter: false, onPick() {}, lines });
      list.querySelector('[data-seq="1"]').focus();
      script.shift(250);                                 // redraws every row
      const active = document.activeElement;
      scroller.remove();
      return active?.dataset.seq ?? null;
    }""")
    assert kept == "1", "a redraw dropped the keyboard focus"


def test_a_long_silence_is_one_dim_row_that_can_be_tapped(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url)
    rows = page.evaluate("""async () => {
      const src = document.querySelector('script[src*="editor.js"]').src.replace('editor.js', 'editor-script.js');
      const { createScript } = await import(src);
      const list = document.createElement('ol');
      const picked = [];
      createScript({ list, itemId: 1, href: (p) => p, moreBefore: false, moreAfter: false, onPick: (p) => picked.push(p),
        lines: [{ seq: 0, start_ms: 1000, end_ms: 3000, text: 'a' }, { seq: 1, start_ms: 33000, end_ms: 35000, text: 'b' },
                { seq: 2, start_ms: 36000, end_ms: 38000, text: 'c' }] });
      const gap = list.querySelector('li.gap button');
      gap.click();
      return { rows: [...list.children].map((li) => li.className || 'line'), gap: gap.textContent, picked };
    }""")
    assert rows["rows"] == ["line", "gap", "line", "line"]
    assert rows["gap"] == "0:0330 s"          # the time, then the length of the silence
    assert rows["picked"] == [{"gap": True, "t": 18000}]


# --- Options ------------------------------------------------------------------------------------------------------------------

def test_options_position_and_size_change_the_picture_and_are_remembered_on_this_device(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url)
    page.locator("[data-open-sheet=options]").click()
    with page.expect_request(lambda r: r.url.endswith("/api/meme") and r.method == "POST") as request:
        page.locator("[data-opt=position] [data-value=top]").click()
    assert json.loads(request.value.post_data)["boxes"][0]["position"] == "top"
    with page.expect_request(lambda r: r.url.endswith("/api/meme") and r.method == "POST") as request:
        page.locator("[data-opt=size] [data-value=large]").click()
    assert json.loads(request.value.post_data)["height"] == 1080
    page.keyboard.press("Escape")
    expect(page.locator("#options")).to_be_hidden()
    expect(page.locator("[data-open-sheet=options]")).to_be_focused()      # focus returns to the opener
    page.goto(f"{app_url}/edit/{ITEM}?t=5000")          # a new page on this device
    page.locator("[data-open-sheet=options]").click()
    expect(page.locator("[data-opt=position] [data-value=top]")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("[data-opt=size] [data-value=large]")).to_have_attribute("aria-pressed", "true")
    page.evaluate("localStorage.clear()")


def test_the_page_works_when_storage_is_blocked(page_wide, app_url):
    page = page_wide
    page.add_init_script("Object.defineProperty(window, 'localStorage', { get() { throw new Error('blocked'); } })")
    open_editor(page, app_url)
    page.locator("[data-open-sheet=options]").click()
    page.locator("[data-opt=size] [data-value=small]").click()
    wait_for_picture(page)


def test_subtitle_timing_moves_the_lines_and_the_caption_follows(scratch_app_url, page_wide):
    page = page_wide
    open_editor(page, scratch_app_url, t=2000, item=1)
    first = page.locator("#script button[data-seq] time").first.inner_text()
    page.locator("[data-open-sheet=options]").click()
    with page.expect_request(lambda r: r.method == "PUT" and r.url.endswith("/api/items/1/offset")) as put:
        page.locator("[data-shift='250']").click()
    assert json.loads(put.value.post_data) == {"sub_offset_ms": 250}
    expect(page.locator("#shift")).to_have_text("0.25 s later")
    with page.expect_request(lambda r: r.method == "PUT" and r.url.endswith("/api/items/1/offset")) as put:
        page.locator("[data-shift='-250']").click()
        page.locator("[data-shift='-250']").click()
    page.wait_for_function("() => document.getElementById('shift').textContent === '0.25 s earlier'")
    page.locator("[data-shift='0']").click()
    page.wait_for_function("() => document.getElementById('shift').hidden")
    assert json.loads(page.request.get(f"{scratch_app_url}/api/items/1").text())["sub_offset_ms"] == 0
    assert page.locator("#script button[data-seq] time").first.inner_text() == first


def test_a_timing_change_that_fails_keeps_the_old_value(scratch_app_url, page_wide):
    page = page_wide
    open_editor(page, scratch_app_url, t=2000, item=1)
    failing = {"on": True}

    def answer(route):
        if failing["on"]:
            route.fulfill(status=500, content_type="application/json", body='{"error": "no"}')
        else:
            route.continue_()

    page.route("**/api/items/*/offset", answer)
    page.locator("[data-open-sheet=options]").click()
    page.locator("[data-shift='250']").click()
    expect(page.locator("#timing-error")).to_be_visible()
    expect(page.locator("#timing-error")).to_have_text("Couldn't change the timing")
    expect(page.locator("#shift")).to_be_hidden()
    failing["on"] = False
    page.locator("[data-shift='250']").click()
    expect(page.locator("#shift")).to_have_text("0.25 s later")
    expect(page.locator("#timing-error")).to_be_hidden()
    page.locator("[data-shift='0']").click()
    expect(page.locator("#shift")).to_be_hidden()
    page.unroute("**/api/items/*/offset")
    forgive(page, 500)


def test_a_line_in_arabic_reads_from_the_right(page_wide, app_url):
    def arabic(route):
        response = route.fetch()
        body = re.sub(r'("end_ms": \d+, "seq": 0, "start_ms": \d+, "text": )"[^"]*"',
                      lambda m: m.group(1) + '"\u0627\u0644\u0636\u0628\u0627\u0628"', response.text())
        route.fulfill(response=response, body=body)

    page_wide.route(re.compile(r"/edit/\d+\?"), arabic)
    open_editor(page_wide, app_url, t=5000)
    text = page_wide.locator("#script button[data-seq='0'] span")
    expect(text).to_have_text("الضباب")
    expect(text).to_have_attribute("dir", "auto")
    assert text.evaluate("el => getComputedStyle(el).direction") == "rtl"
    page_wide.unroute(re.compile(r"/edit/\d+\?"))


def test_going_away_and_back_keeps_the_moment_the_address_and_the_caption(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url, t=5000)
    page.locator("#scrubber").focus()
    page.keyboard.press("PageDown")
    page.locator("#caption").fill("left as it was")
    wait_for_picture(page)
    page.wait_for_function("() => document.getElementById('pic').alt.includes('left as it was')")
    clock, t = clock_text(page), address_t(page)
    assert t == 4000
    page.goto(f"{app_url}/search?q=you", wait_until="domcontentloaded")
    page.go_back(wait_until="domcontentloaded")
    page.locator("#script button").first.wait_for()
    assert address_t(page) == t
    assert clock_text(page) == clock
    expect(page.locator("#caption")).to_have_value("left as it was")


# --- keyboard and the way back ------------------------------------------------------------------------------------------------

def test_focus_order_is_back_modes_random_scrubber_caption_send_options_script(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url)
    page.locator("body").click(position={"x": 2, "y": 2})
    order = []
    for _ in range(15):
        page.keyboard.press("Tab")
        order.append(page.evaluate("""() => { const e = document.activeElement;
          return e.getAttribute('aria-label') || e.dataset.act || e.dataset.openSheet || e.id || e.textContent.trim().slice(0, 12); }"""))
    sends = [a for a in ("share", "copy", "save") if page.locator(f"[data-act={a}]:visible").count()]
    expected = ["Back", "Meme", "Strip", "GIF", "Random", "Back 1 frame", "Forward 1 frame", "Frame", "Caption", *sends, "options"]
    assert order[:len(expected)] == [e for e in expected]


def test_the_back_arrow_returns_to_the_results_when_they_are_the_page_before(page_wide, app_url):
    """Under the app's real Referrer-Policy (no-referrer) the editor learns from Sec-Fetch-Site that it was opened from
    a page of this site, and the arrow goes back."""
    page = page_wide
    page.goto(f"{app_url}/search?q=you", wait_until="domcontentloaded")
    page.evaluate(f"location.href = '/edit/{ITEM}?t=5000'")
    page.locator("#script button").first.wait_for()
    page.locator("[data-back]").click()
    page.wait_for_url(re.compile(r"/search\?q=you"), wait_until="commit")


def test_the_stage_keeps_one_box_when_the_first_picture_arrives(page_phone, app_url):
    page = page_phone
    page.goto(f"{app_url}/edit/{ITEM}?t=5000", wait_until="domcontentloaded")
    page.locator("#script button").first.wait_for()
    before = page.locator("figure.pic").bounding_box()
    track_before = page.locator("#track").bounding_box()["y"]
    wait_for_picture(page)
    after = page.locator("figure.pic").bounding_box()
    assert (before["width"], before["height"]) == (after["width"], after["height"])
    assert page.locator("#track").bounding_box()["y"] == track_before, "the scrubber moved when the picture arrived"
    assert page.locator("#pic").evaluate("el => getComputedStyle(el).objectFit") == "contain"


def test_the_back_arrow_goes_home_when_the_editor_was_opened_directly(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url)
    page.locator("[data-back]").click()
    page.wait_for_url(re.compile(r"/$"), wait_until="commit")


def test_the_old_maker_addresses_end_up_in_the_editor(page_wide, app_url):
    page = page_wide
    page.goto(f"{app_url}/make/meme?item={ITEM}&t=4000")
    page.locator("#script button").first.wait_for()
    assert urlsplit(page.url).path == f"/edit/{ITEM}" and address_t(page) == 4000


def test_without_script_the_page_shows_the_frame_and_one_line(browser, app_url):
    context = browser.new_context(java_script_enabled=False, viewport=WIDE)
    page = context.new_page()
    try:
        page.goto(f"{app_url}/edit/{ITEM}?t=5000")
        expect(page.locator("[data-nojs]")).to_have_text("The editor needs JavaScript.")
        expect(page.locator("figure.pic img[src]")).to_be_visible()
        expect(page.locator(".make")).to_be_hidden()
        expect(page.locator(".lines")).to_be_hidden()
    finally:
        context.close()


def test_the_missing_characters_note_is_cleared_when_a_render_fails(page_wide, app_url):
    open_editor(page_wide, app_url)
    note = page_wide.locator("#caption-missing")
    page_wide.locator("#caption").fill("ok 漢")
    expect(note).to_contain_text("漢")

    def refuse(route):
        route.fulfill(status=502, content_type="application/json",
                      body='{"error": "The file for this title could not be read. Try again."}')

    page_wide.route("**/api/meme", refuse)
    page_wide.locator("#caption").fill("ok 漢字")
    expect(page_wide.locator("#pic-fail")).to_be_visible()
    expect(note).to_have_text("")
    page_wide.unroute("**/api/meme")
    forgive(page_wide, 502)


def test_never_crop_changes_the_status_and_asks_for_the_picture_again(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    page.locator("[data-open-sheet=options]").click()
    sheet = page.locator("#options")
    expect(sheet).to_be_visible()
    asked = []
    page.on("request", lambda r: asked.append(r.url) if r.url.endswith("/api/meme") else None)
    sheet.locator("[data-crop=never]").click()
    expect(sheet.locator("#bars")).to_have_text("Not cropped")
    assert asked, "the picture is asked for again"


def test_detect_again_disables_the_black_bar_buttons_until_the_answer_comes(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    page.locator("[data-open-sheet=options]").click()
    sheet = page.locator("#options")
    expect(sheet).to_be_visible()
    held = []
    page.route("**/api/items/*/crop", lambda route: held.append(route) if route.request.method == "PUT" else route.continue_())
    sheet.locator("[data-crop=detect]").click()
    expect(sheet.locator("[data-crop=detect]")).to_be_disabled()
    expect(sheet.locator("[data-crop=never]")).to_be_disabled()
    page.wait_for_timeout(100)
    assert len(held) == 1
    page.unroute("**/api/items/*/crop")
    expect(sheet.locator("[data-crop=detect]")).to_be_enabled()
    expect(sheet.locator("[data-crop=never]")).to_be_enabled()
