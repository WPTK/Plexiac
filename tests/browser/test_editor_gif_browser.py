"""GIF mode in a real browser: the two ends, the span, the cap, the script, Make GIF and what follows it, Options, Saved,
and the counts from the design rules.

Demo item 2 has lines at 1.5 s (to 2.7 s), 2.9 s (to 4.1 s) and on; its file is 20 s long. A second server has one 70 s file
for what needs room: the cap, the window sliding, the script taps. Waits are on something the page shows or does, never on
the clock. The shared guard in conftest fails any test that logs a console error."""
from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from plexiac import demo

from .conftest import ITEM, PHONE, WIDE, serve
from .test_editor_browser import BANNED, forgive, interface_text, wait_for_picture
from .test_editor_send_browser import NOT_SECURE, RECORDERS

pytestmark = pytest.mark.browser

MADE = 90_000          # a real clip is cut from the demo file: allow it a while


@pytest.fixture(scope="session")
def long_gif_url(tmp_path_factory) -> Iterator[str]:
    data = tmp_path_factory.mktemp("long-gif-demo") / "data"
    demo.build(data, episodes=1, limit=1, seconds=70)
    with serve(data) as url:
        yield url


def open_gif(page, base: str, t: int = 2000, item: int = ITEM, query: str = "") -> None:
    page.goto(f"{base}/edit/{item}?t={t}&mode=gif{query}", wait_until="domcontentloaded")
    page.locator("#script button").first.wait_for()
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    wait_for_picture(page)


def ends(page) -> tuple[int, int]:
    start, end = page.evaluate("[Number(document.getElementById('gif-start').value), Number(document.getElementById('gif-end').value)]")
    return start, end


def length_ms(page) -> int:
    start, end = ends(page)
    return end - start


def marked(page) -> list[str]:
    return [m.inner_text().split("\n")[-1] for m in page.locator("#script [aria-current=true]").all()]


def meme_times(page) -> list[int]:
    times: list[int] = []
    page.on("request", lambda r: times.append(json.loads(r.post_data)["t"]) if r.url.endswith("/api/meme") and r.method == "POST" else None)
    return times


def line_times(page) -> list[tuple[int, int]]:
    return page.evaluate("""async () => { const r = await fetch(`/edit/${document.getElementById('editor').dataset.item}/lines?t=0`);
      return (await r.json()).lines.map((l) => [l.start_ms, l.end_ms]); }""")


# --- the span and its two ends -----------------------------------------------------------------------------------------

def test_the_gif_opens_with_the_span_on_the_line_and_a_button_that_works_with_no_dragging(page_wide, app_url):
    page = page_wide
    open_gif(page, app_url, t=2000)
    assert ends(page) == (1500, 2696)
    expect(page.locator("#gif-start-clock")).to_have_text("0:01.5")
    expect(page.locator("#gif-end-clock")).to_have_text("0:02.6")           # tenths are cut, not rounded, as in Meme
    expect(page.locator("#gif-length")).to_have_text("1.2 s")
    assert marked(page) == ["Stop laughing, it is not funny."]
    assert page.locator("#gif-start").get_attribute("aria-label") == "Start" and page.locator("#gif-end").get_attribute("aria-label") == "End"
    assert page.locator("#gif-start").get_attribute("aria-valuetext") == "0:01.5"
    assert page.locator("#gif-end").get_attribute("aria-valuetext") == "0:02.6"
    expect(page.locator("#make-gif")).to_be_visible()
    assert page.locator("[data-send]").is_hidden() and page.locator(".btn.main:visible").count() == 1
    query = parse_qs(urlsplit(page.url).query)
    assert query["mode"] == ["gif"]
    expect(page.locator("#caption")).to_have_value("Stop laughing, it is not funny.")


def test_the_stage_shows_the_frame_at_the_end_that_moved_last_with_the_caption_on_it(page_wide, app_url):
    page = page_wide
    times = meme_times(page)
    open_gif(page, app_url, t=2000)
    assert times and times[-1] == 1500, "the start when the mode opens"
    page.locator("#gif-end").focus()
    with page.expect_request(lambda r: r.url.endswith("/api/meme") and r.method == "POST") as request:
        page.keyboard.press("PageDown")
    body = json.loads(request.value.post_data)
    assert body["t"] == ends(page)[1] < 2696, "the end that moved last"
    assert body["boxes"][0]["text"] == "Stop laughing, it is not funny."


def test_keys_on_each_end_arrows_page_home_end_and_the_ends_never_cross(page_wide, app_url):
    page = page_wide
    open_gif(page, app_url, t=3500)
    assert ends(page) == (2908, 4105)
    start, end = page.locator("#gif-start"), page.locator("#gif-end")
    start.focus()
    page.keyboard.press("ArrowLeft")
    one_back = ends(page)[0]
    assert 2908 - 80 < one_back < 2908, "one frame"
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowRight")
    assert 2908 < ends(page)[0] < 2908 + 100
    page.keyboard.press("PageDown")
    assert ends(page)[0] < 2908 - 700, "one second back"
    page.keyboard.press("Home")
    assert ends(page)[0] == 0, "Home is the start of the window"
    expect(page.locator("#gif-start-clock")).to_have_text("0:00.0")
    page.keyboard.press("End")
    assert ends(page)[0] <= ends(page)[1] - 60, "the start stops one frame short of the end"
    assert page.locator("#gif-start").get_attribute("aria-valuetext") == page.locator("#gif-start-clock").inner_text()
    end.focus()
    page.keyboard.press("Home")
    assert ends(page)[1] - ends(page)[0] >= 60, "the ends never cross"
    page.keyboard.press("End")
    assert ends(page)[1] >= 7900, "End is the end of the window"
    page.keyboard.press("PageDown")
    assert 6800 < ends(page)[1] <= 7100


def test_a_tap_on_a_chevron_is_one_frame_and_holding_repeats_then_goes_second_by_second(page_wide, app_url):
    page = page_wide
    open_gif(page, app_url, t=2000)
    before = ends(page)[0]
    page.locator("[data-gif-step='1'][data-end=start]").click()
    assert 0 < ends(page)[0] - before <= 67, "one frame (the first tap lands on the frame grid)"
    page.locator("[data-gif-step='1'][data-end=start]").click()
    assert 60 < ends(page)[0] - 1500 < 160, "and the next tap is the next frame"
    page.locator("[data-gif-step='-1'][data-end=end]").click()
    assert 2696 - 100 < ends(page)[1] < 2696
    for label in ("Start back 1 frame", "Start forward 1 frame", "End back 1 frame", "End forward 1 frame"):
        assert page.get_by_role("button", name=label).count() == 1, label
    forward = page.locator("[data-gif-step='1'][data-end=end]").bounding_box()
    page.mouse.move(forward["x"] + forward["width"] / 2, forward["y"] + forward["height"] / 2)
    page.mouse.down()
    page.wait_for_function("() => Number(document.getElementById('gif-end').value) > 3700")      # past the first half second
    page.mouse.up()
    assert ends(page)[1] > 3700


def test_dragging_an_end_shows_a_small_frame_and_asks_for_the_exact_one_on_release(page_wide, app_url):
    page = page_wide
    open_gif(page, app_url, t=2000)
    handle = page.locator("#gif-span .h.r").bounding_box()
    track = page.locator("#gif-track").bounding_box()
    window_ms = int(page.locator("#gif-end").get_attribute("max")) - int(page.locator("#gif-end").get_attribute("min"))
    per_px = window_ms / track["width"]
    y = handle["y"] + handle["height"] / 2
    x = handle["x"] + handle["width"] + 20                       # outside the drawn end: the touch area is wider
    times = meme_times(page)
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 60, y, steps=6)
    assert not page.locator("#pic").get_attribute("src").startswith("blob:"), "a small frame stands in while the end is dragged"
    moved_to = ends(page)[1]
    assert moved_to > 2696 + 60 * per_px * 0.6, (moved_to, per_px)
    page.mouse.up()
    page.wait_for_function("t => document.getElementById('pic').src.startsWith('blob:')", arg=0)
    wait_for_picture(page)
    assert abs(times[-1] - ends(page)[1]) <= 70, "the exact frame of the end that moved last"
    assert ends(page)[0] == 1500, "the other end stayed"


def test_each_end_has_a_touch_area_much_wider_than_it_looks_growing_outward_only(page_phone, app_url):
    page = page_phone
    open_gif(page, app_url, t=3500)
    # Hit tests, not computed styles: a thumb's pseudo-element has no readable size on every engine, but the point it
    # takes does. Points 20 px outward of a drawn end, level with its middle, top and bottom, belong to that end's range input;
    # the point 20 px inward (inside the span, between the two ends) belongs to neither.
    def owner(x, y):
        return page.evaluate("([x, y]) => document.elementFromPoint(x, y)?.id ?? ''", [x, y])

    for side, input_id, outward in (("l", "gif-start", -1), ("r", "gif-end", 1)):
        handle = page.locator(f"#gif-span .h.{side}").bounding_box()
        edge = handle["x"] if outward < 0 else handle["x"] + handle["width"]
        inner = handle["x"] + handle["width"] if outward < 0 else handle["x"]
        mid = handle["y"] + handle["height"] / 2
        for label, x, y in (("outward", edge + outward * 20, mid),
                            ("top", edge + outward * 20, handle["y"] + 4),
                            ("bottom", edge + outward * 20, handle["y"] + handle["height"] - 4)):
            assert owner(x, y) == input_id, (input_id, label, owner(x, y))
        assert owner(inner - outward * 20, mid) not in ("gif-start", "gif-end"), (input_id, "inward")
    start_input = page.locator("#gif-start").bounding_box()
    end_input = page.locator("#gif-end").bounding_box()
    track = page.locator("#gif-track").bounding_box()
    assert start_input["x"] < track["x"] and start_input["x"] + start_input["width"] == pytest.approx(track["x"] + track["width"], abs=1)
    assert end_input["x"] == pytest.approx(track["x"], abs=1) and end_input["x"] + end_input["width"] > track["x"] + track["width"]
    # a press in the middle of the span, between the two ends, takes nothing
    span = page.locator("#gif-span").bounding_box()
    before = ends(page)
    middle = span["x"] + span["width"] / 2
    page.mouse.move(middle, span["y"] + span["height"] / 2)
    page.mouse.down()
    page.mouse.move(middle + 40, span["y"] + span["height"] / 2, steps=4)
    page.mouse.up()
    assert ends(page) == before, "only the ends can be dragged"
    # a press 30 px outside the drawn start (inside its touch area) takes the start
    handle = page.locator("#gif-span .h.l").bounding_box()
    y = handle["y"] + handle["height"] / 2
    page.mouse.move(handle["x"] - 20, y)
    page.mouse.down()
    page.mouse.move(handle["x"] - 20 - 30, y, steps=4)
    page.mouse.up()
    assert ends(page)[0] < before[0] and ends(page)[1] == before[1]


def test_the_two_ends_are_drawn_as_ends_with_the_span_between_them_shaded(page_wide, app_url):
    page = page_wide
    open_gif(page, app_url, t=3500)
    props = page.evaluate("""() => ['gif-shade-l', 'gif-shade-r', 'gif-span'].map((id) => {
      const s = document.getElementById(id).style; return [s.getPropertyValue('--x'), s.getPropertyValue('--w')].map(Number); })""")
    assert props[0][0] == 0 and props[2][0] == pytest.approx(props[0][1], abs=0.1)
    assert props[1][0] == pytest.approx(props[2][0] + props[2][1], abs=0.1) and props[1][0] + props[1][1] == pytest.approx(100, abs=0.1)
    served = page.request.get(page.url).text()
    assert "style=" not in served and "<style" not in served, "no style attributes in the page: positions go through custom properties"
    assert page.locator("#gif-span .h").count() == 2


# --- the cap ------------------------------------------------------------------------------------------------------------------

def test_an_end_that_would_pass_the_cap_pushes_the_other_end_along(browser, long_gif_url):
    context = browser.new_context(viewport=WIDE, color_scheme="light")
    page = context.new_page()
    try:
        open_gif(page, long_gif_url, t=10000, item=1)
        limits = json.loads(page.request.get(f"{long_gif_url}/api/media/limits").text())
        cap = limits["clip_max_s"]["gif"] * 1000
        _start, end = ends(page)
        page.locator("#gif-end").focus()
        for _ in range(12):
            page.keyboard.press("PageUp")
            assert length_ms(page) <= cap, "the span never passes the cap"
        assert ends(page) == (end + 12000 - cap, end + 12000), "twelve seconds on for the end, and the start pushed along"
        expect(page.locator("#gif-length")).to_have_text(f"{cap / 1000:.1f} s")
        page.locator("#gif-start").focus()
        for _ in range(3):
            page.keyboard.press("PageDown")
        assert ends(page) == (end + 12000 - cap - 3000, end + 12000 - 3000), "three seconds back for the start, and the end pushed back"
    finally:
        context.close()


def test_a_closed_sheet_does_not_pull_focus_back_from_where_it_has_gone(page_wide, scratch_app_url):
    """The close event comes a frame after the sheet has closed: focus moved on in between must stay where it went."""
    page = page_wide
    open_gif(page, scratch_app_url, item=1)
    page.locator("[data-open-sheet=options]").click()
    expect(page.locator("#options")).to_be_visible()
    focused = page.evaluate("""() => new Promise((done) => {
        const sheet = document.getElementById("options");
        sheet.addEventListener("close", () => done(document.activeElement.id), { once: true });   // after the app's own
        sheet.close();
        document.getElementById("gif-end").focus();
    })""")
    assert focused == "gif-end"


def test_the_cap_is_the_one_from_the_limits_route_and_video_with_sound_has_its_own(browser, long_gif_url):
    context = browser.new_context(viewport=WIDE, color_scheme="light")
    page = context.new_page()
    try:
        page.add_init_script("localStorage.clear()")
        open_gif(page, long_gif_url, t=10000, item=1)
        page.locator("#gif-end").focus()
        for _ in range(12):
            page.keyboard.press("PageUp")
        assert length_ms(page) == 8000
        page.locator("[data-open-sheet=options]").click()
        page.locator("[data-opt=file] [data-value=video]").click()
        page.keyboard.press("Escape")
        expect(page.locator("#options")).to_be_hidden()            # focus goes back to the opener only after the sheet closes
        expect(page.locator("[data-open-sheet=options]")).to_be_focused()
        page.locator("#gif-end").focus()
        for _ in range(12):
            page.keyboard.press("PageUp")
        assert length_ms(page) > 8000 and length_ms(page) <= 20000, "a video may be longer than a GIF"
        page.locator("[data-open-sheet=options]").click()
        page.locator("[data-opt=file] [data-value=gif]").click()
        page.keyboard.press("Escape")
        assert length_ms(page) == 8000, "back to a GIF the span gives way to the cap"
        page.evaluate("localStorage.clear()")
    finally:
        context.close()


def test_an_end_that_passes_the_edge_of_the_window_slides_the_window_on(browser, long_gif_url):
    context = browser.new_context(viewport=WIDE, color_scheme="light")
    page = context.new_page()
    try:
        open_gif(page, long_gif_url, t=3000, item=1)
        first = int(page.locator("#gif-end").get_attribute("min"))
        page.locator("#gif-end").focus()
        for _ in range(3):
            page.keyboard.press("PageUp")
        page.locator("#gif-start").focus()
        for _ in range(3):
            page.keyboard.press("PageUp")
        window_end = int(page.locator("#gif-end").get_attribute("max"))
        page.locator("#gif-end").focus()
        for _ in range(9):
            page.keyboard.press("PageUp")
        page.wait_for_function("f => Number(document.getElementById('gif-end').min) > f", arg=first)
        assert int(page.locator("#gif-end").get_attribute("min")) > first, "the window slid on"
        assert int(page.locator("#gif-end").get_attribute("max")) > window_end, "and now reaches further"
        assert ends(page)[1] > window_end, "the end went past where the window used to stop"
        assert page.locator("#gif-thumbs img").count() == 12
    finally:
        context.close()


# --- the script -----------------------------------------------------------------------------------------------------------------

def test_a_tap_on_the_line_after_or_before_stretches_and_on_an_end_line_takes_it_out(browser, long_gif_url):
    context = browser.new_context(viewport=WIDE, color_scheme="light")
    page = context.new_page()
    try:
        page.goto(f"{long_gif_url}/edit/1?t=3000&mode=gif", wait_until="domcontentloaded")
        page.locator("#script button").first.wait_for()
        page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
        lines = line_times(page)
        i = next(n for n, (a, b) in enumerate(lines) if a <= 3000 < b)
        rows = page.locator("#script button[data-seq]")
        assert ends(page) == tuple(lines[i])
        rows.nth(i + 1).click()                                              # the line after: stretch
        assert ends(page) == (lines[i][0], lines[i + 1][1]) and len(marked(page)) == 2
        rows.nth(i - 1).click()                                              # the line before: stretch
        assert ends(page) == (lines[i - 1][0], lines[i + 1][1]) and len(marked(page)) == 3
        rows.nth(i - 1).click()                                              # the first line of three: out
        assert ends(page) == (lines[i][0], lines[i + 1][1]) and len(marked(page)) == 2
        rows.nth(i + 1).click()                                              # the last of two: out
        assert ends(page) == tuple(lines[i]) and len(marked(page)) == 1
        rows.nth(i + 5).click()                                              # any other line: the span moves
        assert ends(page) == tuple(lines[i + 5])
        rows.nth(i + 5).click()                                              # the only line inside: nothing changes
        assert ends(page) == tuple(lines[i + 5])
    finally:
        context.close()


def test_the_caption_becomes_the_words_of_the_lines_inside_unless_the_person_typed(browser, long_gif_url):
    context = browser.new_context(viewport=WIDE, color_scheme="light")
    page = context.new_page()
    try:
        page.goto(f"{long_gif_url}/edit/1?t=3000&mode=gif", wait_until="domcontentloaded")
        page.locator("#script button").first.wait_for()
        page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
        rows = page.locator("#script button[data-seq]")
        texts = [r.locator("span").inner_text() for r in rows.all()]
        lines = line_times(page)
        i = next(n for n, (a, b) in enumerate(lines) if a <= 3000 < b)
        rows.nth(i + 1).click()
        expect(page.locator("#caption")).to_have_value(f"{texts[i]}\n{texts[i + 1]}".replace("- ", ""))
        page.locator("#caption").fill("my own words")
        rows.nth(i + 2).click()                                              # typed since the last tap: left alone
        expect(page.locator("#caption")).to_have_value("my own words")
        assert len(marked(page)) == 3, "the span still stretched"
        rows.nth(i + 3).click()                                              # no typing since: the words follow again
        expect(page.locator("#caption")).to_have_value(chr(10).join(t.replace("- ", "") for t in texts[i:i + 4]))
        page.wait_for_load_state("networkidle")
    finally:
        context.close()


# --- Make GIF ---------------------------------------------------------------------------------------------------------------

def hold_clip(page):
    """Hold every /api/clip request until the returned function is called, so the page stays in its 'making' state while the
    test reads it. A request that reaches the handler after the release goes straight on."""
    held: list = []
    state = {"open": False}

    def handler(route) -> None:
        if state["open"]:
            route.continue_()
        else:
            held.append(route)

    page.route("**/api/clip", handler)

    def release() -> None:
        state["open"] = True
        for route in held:
            with contextlib.suppress(Exception):
                route.continue_()
        held.clear()
    return release


def wait_for_made_image(page) -> None:
    """The made GIF is on screen: a blob image that has loaded."""
    page.wait_for_function("() => { const i = document.getElementById('made'); return i.src.startsWith('blob:') && i.complete && i.naturalWidth > 1; }")


def make_and_wait(page) -> None:
    page.locator("#make-gif").click()
    expect(page.locator("#kind")).to_be_visible(timeout=MADE)


def test_each_line_sends_follow_without_typed_words_and_is_remembered(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script("if (!sessionStorage.cleared) { localStorage.clear(); sessionStorage.cleared = '1'; }")
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    wait_for_picture(page)
    expect(page.locator("#caption")).to_be_enabled()
    page.locator("[data-open-sheet=options]").click()
    page.locator("[data-opt=follow] [data-value=each]").click()
    expect(page.locator("[data-opt=follow] [data-value=each]")).to_have_attribute("aria-pressed", "true")
    page.keyboard.press("Escape")
    expect(page.locator("#caption")).to_be_disabled()
    release = hold_clip(page)
    with page.expect_request(lambda r: r.url.endswith("/api/clip") and r.method == "POST") as request:
        page.locator("#make-gif").click()
    body = json.loads(request.value.post_data)
    assert body["follow"] is True
    assert body["boxes"] == [{"text": "", "position": "bottom", "size": 1, "align": "center"}]
    release()
    page.unroute("**/api/clip")
    page.reload(wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    expect(page.locator("#caption")).to_be_disabled()
    page.evaluate("localStorage.clear()")


def test_each_line_takes_the_old_caption_off_the_preview(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script("if (!sessionStorage.cleared) { localStorage.clear(); sessionStorage.cleared = '1'; }")
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    wait_for_picture(page)
    page.locator("#caption").fill("OLD WORDS")
    page.locator("[data-open-sheet=options]").click()
    # the request with no caption: the one still queued from typing may go out first
    with page.expect_request(lambda r: r.url.endswith("/api/meme") and r.method == "POST"
                             and json.loads(r.post_data)["boxes"] == []):
        page.locator("[data-opt=follow] [data-value=each]").click()
    page.keyboard.press("Escape")
    assert "OLD WORDS" not in page.locator("#pic").get_attribute("alt")
    page.evaluate("localStorage.clear()")


def test_a_timing_change_drops_a_gif_made_line_by_line(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script("if (!sessionStorage.cleared) { localStorage.clear(); sessionStorage.cleared = '1'; }")
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    wait_for_picture(page)
    page.locator("[data-open-sheet=options]").click()
    page.locator("[data-opt=follow] [data-value=each]").click()
    page.keyboard.press("Escape")
    page.route("**/api/clip", lambda route: route.fulfill(status=200, content_type="image/gif", body=b"GIF89a"))
    page.route("**/api/saved", lambda route: route.fulfill(status=201, content_type="application/json", body='{"id": 1}'))
    page.locator("#make-gif").click()
    expect(page.locator("#make-gif")).to_be_hidden()
    page.locator("[data-open-sheet=options]").click()
    page.route("**/api/items/1/offset", lambda route: route.fulfill(status=200, content_type="application/json", body="{}"))
    page.locator("[data-shift='250']").click()
    page.keyboard.press("Escape")
    expect(page.locator("#make-gif")).to_be_visible()
    page.evaluate("localStorage.clear()")


def test_a_timing_change_in_another_mode_still_saves_the_followed_gif_again(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script("if (!sessionStorage.cleared) { localStorage.clear(); sessionStorage.cleared = '1'; }")
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    wait_for_picture(page)
    page.locator("[data-open-sheet=options]").click()
    page.locator("[data-opt=follow] [data-value=each]").click()
    page.keyboard.press("Escape")
    page.route("**/api/clip", lambda route: route.fulfill(status=200, content_type="image/gif", body=b"GIF89a"))
    page.route("**/api/saved", lambda route: route.fulfill(status=201, content_type="application/json", body='{"id": 1}'))
    page.route("**/api/items/1/offset", lambda route: route.fulfill(status=200, content_type="application/json", body="{}"))
    with page.expect_request("**/api/saved"):
        page.locator("#make-gif").click()
    page.locator("[data-modes] [data-mode=meme]").click()
    page.locator("[data-open-sheet=options]").click()
    page.locator("[data-shift='250']").click()
    expect(page.locator("#shift")).to_be_visible()
    page.keyboard.press("Escape")
    page.locator("[data-modes] [data-mode=gif]").click()
    with page.expect_request("**/api/saved"):
        page.locator("#make-gif").click()
    page.evaluate("localStorage.clear()")


def test_make_gif_sends_one_request_shows_progress_and_then_plays_the_gif_in_a_loop(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    wait_for_picture(page)
    release = hold_clip(page)                                        # the page stays in 'making' while it is read
    with page.expect_request(lambda r: r.url.endswith("/api/clip") and r.method == "POST") as request:
        page.locator("#make-gif").click()
    body = json.loads(request.value.post_data)
    assert (body["item"], body["start"], body["end"]) == (1, 1500, 2388)
    assert (body["format"], body["sound"], body["preset"]) == ("gif", False, "universal")
    assert body["boxes"] == [{"text": "Not on my watch.", "position": "bottom", "size": 1, "align": "center"}]
    assert body["style"] == {"font": "noto", "uppercase": False}
    expect(page.locator("[data-busy]")).to_be_visible()
    assert page.locator("[data-busy] span").inner_text() == "Making GIF"
    bar = page.locator("[data-busy] progress")
    assert bar.get_attribute("value") is None and bar.evaluate("el => el.position") == -1, "no number: the server does not say how far it is"
    assert page.locator("#cancel-gif").inner_text() == "Cancel"
    assert page.locator(".btn.main:visible").count() == 0, "while it is made the only buttons are Cancel"
    release()
    page.unroute("**/api/clip")
    expect(page.locator("#kind")).to_be_visible(timeout=MADE)
    assert page.locator("#kind").inner_text() == "GIF"
    wait_for_made_image(page)
    made = page.locator("#made")
    assert made.get_attribute("src").startswith("blob:") and made.evaluate("el => el.naturalWidth") > 1
    assert page.locator("#made-video").is_hidden()
    expect(page.locator("[data-busy]")).to_be_hidden()
    share = page.locator("[data-act=share]")
    expect(share).to_be_visible()
    assert "main" in share.get_attribute("class").split() and page.locator(".btn.main:visible").count() == 1
    assert page.locator("[data-act=save]").is_visible() and page.locator("[data-open-sheet=options]").is_visible()
    assert re.search(r"\.gif$", page.locator("[data-act=save]").get_attribute("download"))
    can_copy_gifs = page.evaluate("typeof ClipboardItem !== 'undefined' && !!ClipboardItem.supports && ClipboardItem.supports('image/gif')")
    assert page.locator("[data-act=copy]").is_visible() == can_copy_gifs, "Copy follows what this browser says it can copy"
    page.locator("[data-act=share]").click()
    page.wait_for_function("() => window.__shared.length === 1")
    assert page.evaluate("window.__shared[0].type") == "image/gif" and page.evaluate("window.__shared[0].size") > 500
    page.wait_for_load_state("networkidle")


@pytest.mark.parametrize("supported", [True, False], ids=["browser_takes_gif", "browser_does_not"])
def test_copy_is_offered_for_a_gif_only_where_the_browser_says_it_can_copy_one(page_wide, app_url, supported):
    page = page_wide
    page.add_init_script(RECORDERS + f"""
const takes = {str(supported).lower()};
ClipboardItem.supports = (type) => takes && type === 'image/gif' || type === 'image/png';
Object.defineProperty(navigator.clipboard, 'write', {{ value: async (items) => {{
  const type = items[0].types[0]; const blob = await items[0].getType(type);
  window.__copied.push({{ type: blob.type, size: blob.size }}); }}, configurable: true }});""")
    open_gif(page, app_url, t=2000)
    make_and_wait(page)
    copy = page.locator("[data-act=copy]")
    if supported:
        expect(copy).to_be_visible()
        copy.click()
        page.wait_for_function("() => window.__copied.length === 1")
        assert page.evaluate("window.__copied[0].type") == "image/gif", "the GIF itself, not a still"
        assert page.evaluate("window.__copied[0].size") > 500
    else:
        expect(copy).to_be_hidden()
        assert page.locator("[data-act=share]").is_visible()
    page.wait_for_load_state("networkidle")


def test_focus_stays_on_the_control_that_was_used_in_gif_mode(page_wide, app_url):
    page = page_wide
    open_gif(page, app_url, t=2000)
    page.locator("#gif-end").focus()
    page.keyboard.press("ArrowRight")
    assert page.evaluate("document.activeElement.id") == "gif-end"
    page.keyboard.press("PageUp")
    assert page.evaluate("document.activeElement.id") == "gif-end"
    page.locator("#gif-start").focus()
    page.keyboard.press("Home")
    assert page.evaluate("document.activeElement.id") == "gif-start"
    chevron = page.locator("[data-gif-step='1'][data-end=end]")
    chevron.click()
    assert page.evaluate("document.activeElement.dataset.gifStep + document.activeElement.dataset.end") == "1end"
    page.locator("[data-modes] [data-mode=meme]").click()
    assert page.evaluate("document.activeElement.dataset.mode") == "meme", "a mode switch leaves focus on the word that was pressed"
    page.wait_for_load_state("networkidle")


def test_a_finished_gif_is_kept_in_saved_at_once_and_once_and_never_blocks_the_buttons(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    posts: list[dict] = []
    page.on("request", lambda r: posts.append(json.loads(r.post_data)) if r.url.endswith("/api/saved") and r.method == "POST" else None)
    page.route("**/api/saved", lambda route: route.fulfill(status=500, content_type="application/json", body='{"error": "full"}')
               if route.request.method == "POST" else route.continue_())
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    make_and_wait(page)
    page.wait_for_load_state("networkidle")
    assert len(posts) == 1 and posts[0]["from"] == "clip" and posts[0]["format"] == "gif"
    page.locator("[data-act=share]").click()                 # a failed background save never blocks Share
    page.wait_for_function("() => window.__shared.length === 1")
    page.unroute("**/api/saved")
    forgive(page, 500)
    assert len(posts) == 1, "the finished GIF is recorded once"


def test_a_saved_gif_reopens_in_gif_mode_with_its_span_caption_and_file_choice(page_wide, scratch_app_url):
    page = page_wide
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    page.locator("#caption").fill("keep these words")
    page.locator("[data-open-sheet=options]").click()
    page.locator("[data-opt=file] [data-value=video]").click()
    page.locator("[data-opt=size] [data-value=small]").click()
    page.keyboard.press("Escape")
    with page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST", timeout=MADE) as saved:
        page.locator("#make-gif").click()
    entry = saved.value.json()
    assert entry["kind"] == "clip" and entry["params"]["format"] == "mp4" and entry["params"]["sound"] is True
    assert entry["params"]["preset"] == "small"
    page.evaluate("localStorage.clear()")
    page.goto(f"{scratch_app_url}/edit/1?saved={entry['id']}", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    expect(page.locator("[data-modes] [data-mode=gif]")).to_have_attribute("aria-current", "true")
    assert ends(page) == (entry["params"]["start"], entry["params"]["end"])
    expect(page.locator("#caption")).to_have_value("keep these words")
    page.locator("[data-open-sheet=options]").click()
    expect(page.locator("[data-opt=file] [data-value=video]")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("[data-opt=size] [data-value=small]")).to_have_attribute("aria-pressed", "true")
    page.keyboard.press("Escape")
    page.evaluate("localStorage.clear()")


def test_cancel_stops_the_request_and_returns_to_make_gif_with_focus_on_it(page_wide, app_url):
    page = page_wide
    held: list = []
    failed: list[str] = []
    page.route("**/api/clip", lambda route: held.append(route))
    page.on("requestfailed", lambda r: failed.append(r.url) if r.url.endswith("/api/clip") else None)
    open_gif(page, app_url, t=2000)
    page.locator("#make-gif").click()
    expect(page.locator("#cancel-gif")).to_be_visible()
    assert page.evaluate("document.activeElement.id") == "cancel-gif", "focus moves to the control now on screen"
    page.locator("#cancel-gif").click()
    expect(page.locator("#make-gif")).to_be_visible()
    assert page.evaluate("document.activeElement.id") == "make-gif"
    page.wait_for_function("() => document.getElementById('live').textContent === 'Cancelled'")
    expect(page.locator("[data-busy]")).to_be_hidden()
    assert page.locator("#kind").is_hidden() and page.locator("#made").is_hidden()
    assert failed, "the browser dropped the request, which is how the server learns to stop"
    for route in held:
        with contextlib.suppress(Exception):           # cancelled by the page: that is the point
            route.fulfill(status=200, content_type="image/gif", body=b"GIF89a")
    page.wait_for_load_state("networkidle")
    assert page.locator("#kind").is_hidden()
    page.unroute("**/api/clip")


def test_a_step_then_cancel_at_once_still_ends_on_cancelled(page_wide, app_url):
    page = page_wide
    page.route("**/api/clip", lambda route: None)                    # held: the request never answers
    open_gif(page, app_url, t=2000)
    page.locator("#gif-start").focus()
    page.keyboard.press("ArrowRight")
    page.locator("#make-gif").click()
    page.locator("#cancel-gif").click()
    expect(page.locator("#make-gif")).to_be_visible()
    page.wait_for_timeout(800)                                       # past the 500 ms the length line used to wait
    assert page.locator("#live").text_content() == "Cancelled"
    page.unroute("**/api/clip")


def test_a_step_then_make_gif_at_once_still_says_making_gif(page_wide, app_url):
    page = page_wide
    page.route("**/api/clip", lambda route: None)
    open_gif(page, app_url, t=2000)
    page.locator("#gif-start").focus()
    page.keyboard.press("ArrowRight")
    page.locator("#make-gif").click()
    expect(page.locator("#cancel-gif")).to_be_visible()
    page.wait_for_timeout(800)
    assert page.locator("#live").text_content() == "Making GIF"
    page.unroute("**/api/clip")


def test_a_change_while_it_is_made_drops_the_request_and_no_stale_file_arrives_late(page_wide, app_url):
    page = page_wide
    held: list = []
    page.route("**/api/clip", lambda route: held.append(route))
    open_gif(page, app_url, t=2000)
    page.locator("#make-gif").click()
    expect(page.locator("#cancel-gif")).to_be_visible()
    page.locator("#caption").fill("changed meanwhile")
    expect(page.locator("#make-gif")).to_be_visible()
    for route in held:
        with contextlib.suppress(Exception):           # cancelled by the page: that is the point
            route.fulfill(status=200, content_type="image/gif", body=b"GIF89a")
    page.wait_for_load_state("networkidle")
    assert page.locator("#kind").is_hidden() and page.locator("#made").is_hidden()
    assert page.locator("[data-send]").is_hidden()
    page.unroute("**/api/clip")


def test_any_change_after_it_is_made_drops_the_file_and_returns_to_make_gif(page_wide, scratch_app_url):
    page = page_wide
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    changes = [
        lambda: page.locator("#caption").fill("another caption"),
        lambda: page.locator("[data-gif-step='1'][data-end=end]").click(),
        lambda: page.locator("#gif-start").focus() or page.keyboard.press("ArrowLeft"),
        lambda: (page.locator("[data-open-sheet=options]").click(), page.locator("[data-opt=position] [data-value=top]").click(),
                 page.keyboard.press("Escape")),
        lambda: page.locator("#script button[data-seq]").nth(2).click(),
    ]
    for change in changes:
        make_and_wait(page)
        change()
        expect(page.locator("#make-gif")).to_be_visible()
        assert page.locator("#kind").is_hidden() and page.locator("#made").is_hidden() and page.locator("[data-send]").is_hidden()
        assert page.locator(".btn.main:visible").count() == 1
    page.wait_for_load_state("networkidle")


def test_a_failed_gif_says_what_happened_in_one_sentence_and_try_again_works(page_wide, app_url):
    page = page_wide
    answers = {"fail": True}

    def answer(route):
        if answers["fail"]:
            route.fulfill(status=422, content_type="application/json", body='{"error": "The video file is missing. Check the library."}')
        else:
            route.continue_()

    page.route("**/api/clip", answer)
    open_gif(page, app_url, t=2000)
    page.locator("#make-gif").click()
    error = page.locator("#make-error")
    expect(error).to_be_visible()
    assert error.inner_text() == "Couldn't make this GIF. The video file is missing."
    retry = page.locator("#retry-gif")
    assert retry.inner_text() == "Try again" and "main" in retry.get_attribute("class").split()
    assert page.locator(".btn.main:visible").count() == 1 and page.locator("#make-gif").is_hidden()
    assert page.evaluate("document.activeElement.id") == "retry-gif"
    page.wait_for_function("() => document.getElementById('live').textContent.startsWith('Couldn')")
    answers["fail"] = False
    retry.click()
    expect(page.locator("#kind")).to_be_visible(timeout=MADE)
    page.unroute("**/api/clip")
    forgive(page, 422)


def test_a_busy_answer_is_retried_and_the_gif_still_arrives(page_wide, app_url):
    page = page_wide
    seen = {"n": 0}

    def busy_once(route):
        seen["n"] += 1
        if seen["n"] == 1:
            route.fulfill(status=429, headers={"Retry-After": "0"}, content_type="application/json",
                          body='{"error": "Plexiac is busy rendering. Try again in a moment."}')
        else:
            route.continue_()

    page.route("**/api/clip", busy_once)
    open_gif(page, app_url, t=2000)
    make_and_wait(page)
    assert seen["n"] >= 2
    expect(page.locator("#make-error")).to_be_hidden()
    page.unroute("**/api/clip")
    forgive(page, 429)


# --- Options and the file ----------------------------------------------------------------------------------------------------

def test_options_in_gif_mode_has_one_file_row_and_the_file_choice_is_remembered(page_phone, app_url):
    page = page_phone
    page.add_init_script("if (!sessionStorage.cleared) { localStorage.clear(); sessionStorage.cleared = '1'; }")
    open_gif(page, app_url, t=2000)
    page.locator("[data-open-sheet=options]").click()
    sheet = page.locator("#options")
    expect(sheet).to_be_visible()
    words = sheet.inner_text()
    assert not BANNED.search(words), words
    assert sheet.locator("button:visible").all_inner_texts() == ["", "Top", "Bottom", "Small", "Medium", "Large", "GIF", "Video with sound", "One", "Each line", "Earlier", "On time", "Later", "Detect again", "Never crop"]
    assert "WebP" not in words and sheet.locator("details, [aria-expanded]").count() == 0
    for el in sheet.locator("button:visible").all():
        box = el.bounding_box()
        assert box["height"] >= 44 and box["width"] >= 44, (el.inner_text(), box)
    page.locator("[data-opt=file] [data-value=video]").click()
    expect(page.locator("[data-opt=file] [data-value=video]")).to_have_attribute("aria-pressed", "true")
    page.keyboard.press("Escape")
    page.reload(wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    page.locator("[data-open-sheet=options]").click()
    expect(page.locator("[data-opt=file] [data-value=video]")).to_have_attribute("aria-pressed", "true")
    page.keyboard.press("Escape")
    page.evaluate("localStorage.clear()")


@pytest.mark.parametrize(("size", "preset"), [("small", "small"), ("medium", "universal"), ("large", "discord")])
def test_size_maps_to_the_clip_presets(page_wide, app_url, size, preset):
    page = page_wide
    page.route("**/api/clip", lambda route: None)                 # the request is held: only what is sent matters here
    open_gif(page, app_url, t=2000)
    page.locator("[data-open-sheet=options]").click()
    page.locator(f"[data-opt=size] [data-value={size}]").click()
    page.keyboard.press("Escape")
    with page.expect_request(lambda r: r.url.endswith("/api/clip") and r.method == "POST") as request:
        page.locator("#make-gif").click()
    assert json.loads(request.value.post_data)["preset"] == preset
    page.locator("#cancel-gif").click()
    page.evaluate("localStorage.clear()")
    page.unroute("**/api/clip")


def test_video_with_sound_sends_mp4_with_sound_plays_with_controls_and_the_mark_still_says_gif(page_wide, app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    open_gif(page, app_url, t=2000)
    page.locator("[data-open-sheet=options]").click()
    page.locator("[data-opt=file] [data-value=video]").click()
    page.keyboard.press("Escape")
    with page.expect_request(lambda r: r.url.endswith("/api/clip") and r.method == "POST") as request:
        page.locator("#make-gif").click()
    body = json.loads(request.value.post_data)
    assert body["format"] == "mp4" and body["sound"] is True
    expect(page.locator("#kind")).to_be_visible(timeout=MADE)
    assert page.locator("#kind").inner_text() == "GIF"
    video = page.locator("#made-video")
    expect(video).to_be_visible()
    assert video.get_attribute("controls") is not None and video.get_attribute("loop") is not None
    assert video.evaluate("el => el.muted") is False and video.evaluate("el => el.src").startswith("blob:")
    assert page.locator("#made").is_hidden()
    assert page.locator("[data-act=copy]").is_hidden(), "a video cannot be copied"
    assert re.search(r"\.mp4$", page.locator("[data-act=save]").get_attribute("download"))
    page.locator("[data-act=share]").click()
    page.wait_for_function("() => window.__shared.length === 1")
    assert page.evaluate("window.__shared[0].type") == "video/mp4"
    page.evaluate("localStorage.clear()")


# --- the rules from the design ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", [PHONE, WIDE], ids=["phone", "wide"])
def test_the_counts_hold_in_gif_mode_before_during_and_after(browser, scratch_app_url, size):
    context = browser.new_context(viewport=size, has_touch=size is PHONE, is_mobile=size is PHONE, color_scheme="light")
    page = context.new_page()
    try:
        page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
        page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
        wait_for_picture(page)
        states = {}

        def look(name: str) -> None:
            assert page.locator(".btn.main:visible").count() == 1, f"{name}: one filled button per screen"
            main = page.locator(".make button:visible, .make a:visible")
            assert main.count() <= 5, (name, main.all_inner_texts())
            text = interface_text(page)
            assert len(text.split()) <= 30, f"{name}: {len(text.split())} words: {text}"
            assert not BANNED.search(text), (name, text)
            for label in filter(None, main.all_inner_texts()):
                assert len(label.split()) <= 3 and not label.endswith(".") and label[0].isupper(), (name, label)
            assert page.locator("button:disabled").count() == 0, f"{name}: no disabled button"
            if size is PHONE:
                for el in page.locator(".bar .icon, .bar .btn, .make .btn, .make textarea, .step:visible").all():
                    box = el.bounding_box()
                    if box and el.is_visible():
                        assert box["height"] >= 44 and box["width"] >= 44, (name, el.inner_text(), box)
                assert page.locator("#gif-track").bounding_box()["height"] >= 44
                assert page.locator("figure.pic").bounding_box()["height"] <= PHONE["height"] * 0.36
            states[name] = text

        look("idle")
        assert page.locator(".make p:visible").count() == 0
        release = hold_clip(page)
        page.locator("#make-gif").click()
        expect(page.locator("#cancel-gif")).to_be_visible()
        assert page.locator("#kind").is_hidden()
        assert page.locator(".btn.main:visible").count() == 0, "while it is made the only button is Cancel"
        release()
        page.unroute("**/api/clip")
        expect(page.locator("#kind")).to_be_visible(timeout=MADE)
        look("made")
    finally:
        context.close()


def test_the_page_has_no_horizontal_overflow_in_gif_mode_at_a_phone_width(page_phone, app_url):
    page = page_phone
    open_gif(page, app_url, t=2000)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.locator("#gif-start").focus()
    page.keyboard.press("Home")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_on_a_plain_http_address_make_gif_is_main_then_save_is_main_with_the_hold_line(browser, scratch_app_url):
    context = browser.new_context(viewport=PHONE, has_touch=True, is_mobile=True)
    context.add_init_script(NOT_SECURE)
    page = context.new_page()
    try:
        page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
        page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
        assert page.locator("#make-gif").is_visible() and page.locator(".btn.main:visible").count() == 1
        assert page.locator(".make .hint:visible").count() == 0, "before it is made the picture is not the file"
        make_and_wait(page)
        assert page.locator("[data-act=share]").is_hidden() and page.locator("[data-act=copy]").is_hidden()
        save = page.locator("[data-act=save]")
        assert "main" in save.get_attribute("class").split() and page.locator(".btn.main:visible").count() == 1
        expect(page.locator(".make .hint")).to_have_text("Press and hold the picture to share or copy it.")
        assert page.locator("#made").get_attribute("src").startswith("blob:"), "the picture on screen is the finished file"
        with page.expect_download() as download:
            save.click()
        assert download.value.suggested_filename.endswith(".gif")
    finally:
        context.close()


def test_the_gif_survives_a_second_press_of_make_after_a_change(page_wide, scratch_app_url):
    page = page_wide
    bodies: list[dict] = []
    page.on("request", lambda r: bodies.append(json.loads(r.post_data)) if r.url.endswith("/api/clip") and r.method == "POST" else None)
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    wait_for_picture(page)
    kept: list[dict] = []
    page.on("request", lambda r: kept.append(json.loads(r.post_data)) if r.url.endswith("/api/saved") and r.method == "POST" else None)
    make_and_wait(page)
    first = page.locator("#made").get_attribute("src")
    page.locator("#caption").fill("again")
    expect(page.locator("#make-gif")).to_be_visible()                      # a change drops the made file
    make_and_wait(page)
    page.wait_for_load_state("networkidle")
    assert len(bodies) == 2 and bodies[1]["boxes"][0]["text"] == "again" and bodies[0]["boxes"][0]["text"] != "again"
    assert page.locator("#made").get_attribute("src") != first
    assert [k["boxes"][0]["text"] == "again" for k in kept] == [False, True], "each distinct piece is recorded, once"


def test_the_length_label_stays_on_one_line_at_320_px(browser, app_url):
    context = browser.new_context(viewport={"width": 320, "height": 640}, has_touch=True, is_mobile=True)
    page = context.new_page()
    try:
        open_gif(page, app_url, t=2000)
        label = page.locator("#gif-length")
        expect(label).to_have_text(re.compile(r"^\d+\.\d s$"))
        line = label.evaluate("(el) => parseFloat(getComputedStyle(el).lineHeight) || el.getBoundingClientRect().height")
        box = label.bounding_box()
        assert box["height"] <= line * 1.5, ("the label wraps", box, line)
        row = page.locator("[data-scrub-gif] .clock").bounding_box()
        assert box["x"] >= row["x"] - 1 and box["x"] + box["width"] <= row["x"] + row["width"] + 1, "it fits in the row"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "no sideways scroll"
    finally:
        context.close()




def test_the_start_can_be_grabbed_at_the_edge_of_the_window_on_a_desktop(page_wide, app_url):
    page = page_wide
    open_gif(page, app_url, t=2000)
    page.locator("#gif-start").focus()
    page.keyboard.press("Home")                                    # the start now sits at the window's first moment
    low = int(page.locator("#gif-start").get_attribute("min"))
    assert ends(page)[0] == low
    track = page.locator("#gif-track").bounding_box()
    y = track["y"] + track["height"] / 2
    before = ends(page)
    page.mouse.move(track["x"] - 22, y)                            # inside the touch area, outside the track
    assert page.evaluate("([x, y]) => document.elementFromPoint(x, y) !== null", [track["x"] - 22, y])
    page.mouse.down()
    page.mouse.move(track["x"] - 22 + 80, y, steps=6)
    page.mouse.up()
    assert ends(page)[0] > before[0], "the start end moved: its thumb was not clipped away"


def test_the_limits_answer_arriving_late_leaves_a_gif_being_made_alone(page_wide, app_url):
    page = page_wide
    held: list = []
    page.route("**/api/media/limits", lambda route: held.append(route))
    clips: list = []
    page.route("**/api/clip", lambda route: clips.append(route))
    open_gif(page, app_url, t=2000)
    with page.expect_request(lambda r: r.url.endswith("/api/clip")):
        page.locator("#make-gif").click()
    expect(page.locator("#cancel-gif")).to_be_visible()
    assert held, "the limits request is still out"
    with page.expect_response("**/api/media/limits"):
        held[0].fulfill(status=200, content_type="application/json", body=json.dumps(
            {"clip_max_s": {"gif": 0.5, "mp4": 0.5}, "clip_max_height": 480}))
    page.evaluate("new Promise((done) => setTimeout(done, 0))")      # the page has handled the answer
    expect(page.locator("#cancel-gif")).to_be_visible()            # the cap does not touch a GIF being made
    assert len(clips) == 1
    page.unroute("**/api/clip")
    page.unroute("**/api/media/limits")

def test_the_length_is_spoken_once_when_the_changes_settle(page_wide, app_url):
    page = page_wide
    open_gif(page, app_url, t=2000)
    expect(page.locator("#gif-length")).to_have_attribute("aria-live", "off")
    page.evaluate("""() => { window.__said = [];
      new MutationObserver(() => { const s = document.getElementById('live').textContent; if (s) window.__said.push(s); })
        .observe(document.getElementById('live'), { childList: true, characterData: true, subtree: true }); }""")
    page.locator("#gif-end").focus()
    for _ in range(6):
        page.keyboard.press("ArrowRight")
    last = f"{length_ms(page) / 1000:.1f} seconds"
    assert page.locator("#gif-length").inner_text() == last.replace("seconds", "s"), "the visible text follows every change"
    page.wait_for_function("() => window.__said.length > 0")
    page.wait_for_timeout(900)
    assert page.evaluate("window.__said") == [last]


def test_the_frame_picture_is_hidden_from_assistive_technology_while_the_made_piece_shows(page_wide, scratch_app_url):
    page = page_wide
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    wait_for_picture(page)
    pic = page.locator("#pic")
    assert pic.get_attribute("aria-hidden") is None
    make_and_wait(page)
    expect(pic).to_have_attribute("aria-hidden", "true")
    assert pic.get_attribute("tabindex") in (None, "-1")
    page.locator("#caption").fill("changed")
    expect(page.locator("#make-gif")).to_be_visible()
    assert pic.get_attribute("aria-hidden") is None, "the picture comes back when the made piece goes"

def test_a_saved_gif_opened_from_saved_by_clicking_edits_in_gif_mode_with_its_span(page_wide, scratch_app_url):
    page = page_wide
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    page.locator("#caption").fill("click through")
    with page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST", timeout=MADE) as saved:
        page.locator("#make-gif").click()
    entry = saved.value.json()
    page.goto(f"{scratch_app_url}/saved", wait_until="domcontentloaded")
    page.locator(f"a[href$='/saved/{entry['id']}']").click()
    page.get_by_role("link", name="Edit").click()
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    expect(page.locator("[data-modes] [data-mode=gif]")).to_have_attribute("aria-current", "true")
    assert ends(page) == (entry["params"]["start"], entry["params"]["end"])
    expect(page.locator("#caption")).to_have_value("click through")
    page.evaluate("localStorage.clear()")


@pytest.mark.parametrize("mode, pictures", [("meme", "#thumbs img"), ("gif", "#gif-thumbs img"), ("strip", "#panels img")])
def test_the_small_pictures_cannot_be_picked_up_and_dragged_away(page_wide, app_url, mode, pictures):
    """A press on a small picture followed by a move must not start the browser's own picture drag: on a desktop it
    carries a ghost of the picture around, and in WebKit on Linux the pointer never comes back from it."""
    page = page_wide
    page.goto(f"{app_url}/edit/{ITEM}?t=2000&mode={mode}", wait_until="domcontentloaded")
    page.locator("#script button").first.wait_for()
    page.locator(pictures).first.wait_for(state="attached")
    loose = page.evaluate("sel => [...document.querySelectorAll(sel)].filter(i => i.draggable).length", pictures)
    assert loose == 0, f"{loose} small pictures in {mode} mode can be dragged"


def test_pressing_between_the_two_ends_and_moving_does_nothing_and_comes_back(page_wide, app_url):
    page = page_wide
    open_gif(page, app_url, t=2000)
    assert page.evaluate("[...document.querySelectorAll('#gif-thumbs img')].every(i => !i.draggable)"), "checked first: a draggable picture would hang this test in WebKit on Linux"
    span = page.locator("#gif-span").bounding_box()
    x, y = span["x"] + span["width"] / 2, span["y"] + span["height"] / 2
    assert page.evaluate("([x, y]) => document.elementFromPoint(x, y)?.closest('#gif-thumbs') !== null", [x, y]), "the press is on a picture"
    before = ends(page)
    for _ in range(10):
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 60, y, steps=6)
        page.mouse.up()
    assert ends(page) == before, "neither end moved"


WATCH_LIVE = """() => { window.__said = [];
  new MutationObserver(() => { const s = document.getElementById('live')?.textContent; if (s) window.__said.push(s); })
    .observe(document, { childList: true, characterData: true, subtree: true }); }"""


def test_nothing_is_spoken_when_the_gif_page_first_loads(page_wide, app_url):
    page = page_wide
    page.clock.install()
    page.add_init_script(f"({WATCH_LIVE})()")                      # watching before the page's own scripts run
    open_gif(page, app_url, t=2000)
    page.clock.run_for(2000)
    assert [s for s in page.evaluate("window.__said") if "seconds" in s] == [], "the length is not said on a first look"


def test_a_pending_length_is_dropped_when_the_mode_is_left(page_wide, app_url):
    page = page_wide
    open_gif(page, app_url, t=2000)
    page.clock.install()
    page.clock.pause_at(page.evaluate("Date.now()") + 1000)        # only run_for moves time, so a slow machine cannot fire the timer early
    page.evaluate(WATCH_LIVE)
    page.locator("#gif-end").focus()
    before = length_ms(page)
    page.keyboard.press("ArrowRight")                              # starts the settle timer
    assert length_ms(page) != before, "the key moved the end, so the settle timer was armed"
    page.locator("[data-modes] [data-mode=meme]").click()
    expect(page.locator("[data-modes] [data-mode=meme]")).to_have_attribute("aria-current", "true")
    page.clock.run_for(2000)
    assert [s for s in page.evaluate("window.__said") if "seconds" in s] == [], "a length said after the mode was left"


@pytest.mark.parametrize("way", ["caption", "span", "leave"])
def test_the_frame_picture_comes_back_on_each_way_out(page_wide, scratch_app_url, way):
    page = page_wide
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-thumbs img").nth(11).wait_for(state="attached")
    wait_for_picture(page)
    make_and_wait(page)
    pic = page.locator("#pic")
    expect(pic).to_have_attribute("aria-hidden", "true")
    if way == "caption":
        page.locator("#caption").fill("changed")
    elif way == "span":
        page.locator("#gif-end").focus()
        page.keyboard.press("ArrowRight")
    else:
        page.locator("[data-modes] [data-mode=meme]").click()
    expect(pic).not_to_have_attribute("aria-hidden", "true")
    page.evaluate("localStorage.clear()")
