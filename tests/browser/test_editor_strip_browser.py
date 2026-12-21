"""The editor's mode switch and Strip mode in a real browser: the frames, the finished strip made in the background, the
script, Options, Saved, the counts from the design rules.

Demo item 2 has lines at 1.5 s, 2.9 s, 4.3 s and on; its file is 20 s long. Waits are on something the page shows or does,
never on the clock. The shared guard in conftest fails any test that logs a console error."""
from __future__ import annotations

import contextlib
import json
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from .conftest import ITEM, PHONE, WIDE
from .test_editor_browser import BANNED, address_t, clock_text, forgive, interface_text, open_editor, wait_for_picture
from .test_editor_send_browser import NOT_SECURE, RECORDERS, saved_entries

pytestmark = pytest.mark.browser


def open_strip(page, base: str, t: int = 2000, item: int = ITEM) -> None:
    page.goto(f"{base}/edit/{item}?t={t}&mode=strip", wait_until="domcontentloaded")
    page.locator("#script button").first.wait_for()
    page.locator("#panels .pan").first.wait_for()
    wait_for_picture(page)
    wait_for_strip(page)


def wait_for_strip(page) -> None:
    """The finished strip has been made in the background (the page keeps it in hand for Share, Copy and Save)."""
    page.wait_for_function("() => { const s = document.querySelector('[data-act=save]'); return s && s.getAttribute('href').startsWith('blob:'); }")


def frames(page) -> list[dict]:
    return page.evaluate("""() => [...document.querySelectorAll('#panels .pan')].map((b) => (
      { pressed: b.getAttribute('aria-pressed'), label: b.getAttribute('aria-label') }))""")


def chosen(page) -> int:
    return next(i for i, f in enumerate(frames(page)) if f["pressed"] == "true")


def strip_bodies(page) -> list[dict]:
    bodies: list[dict] = []
    page.on("request", lambda r: bodies.append(json.loads(r.post_data)) if r.url.endswith("/api/strip") and r.method == "POST" else None)
    return bodies


# --- the mode switch --------------------------------------------------------------------------------------------------

def test_the_three_modes_are_words_in_the_header_between_the_back_arrow_and_random(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url)
    switch = page.locator("[data-modes]")
    expect(switch).to_be_visible()
    assert switch.locator("button").all_inner_texts() == ["Meme", "Strip", "GIF"]
    chosen_one = switch.locator("button[aria-current=true]")
    assert chosen_one.count() == 1 and chosen_one.inner_text() == "Meme"
    assert page.locator("[data-modes] button[aria-pressed=true]").inner_text() == "Meme"
    order = page.evaluate("[...document.querySelectorAll('.bar > *')].map((e) => e.getAttribute('aria-label') || e.textContent.trim().split(/\\s+/)[0])")
    assert order[0] == "Back" and order[-1] == "Random", order


def test_a_switch_does_not_reload_and_keeps_the_time_the_caption_and_the_address(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url, t=3300)
    page.evaluate("window.__marker = 'same page'")
    page.locator("#caption").fill("my words")
    wait_for_picture(page)
    box = page.locator("figure.pic").bounding_box()
    assert address_t(page) == 3300
    # strip keeps the moment; GIF opens its span on the line that holds it (starting 2908) and the moment follows it; meme keeps that
    for mode, moment in (("strip", 3300), ("gif", 2908), ("meme", 2908)):
        page.locator(f"[data-modes] [data-mode={mode}]").click()
        page.wait_for_function("m => document.getElementById('editor').dataset.mode === m", arg=mode)
        assert page.evaluate("window.__marker") == "same page", "the page reloaded"
        assert parse_qs(urlsplit(page.url).query)["mode"] == [mode]
        expect(page.locator("#caption")).to_have_value("my words")
        expect(page.locator(f"[data-modes] [data-mode={mode}]")).to_have_attribute("aria-current", "true")
        assert page.locator("[data-modes] [aria-current=true]").count() == 1
        assert page.locator("figure.pic").bounding_box()["height"] == box["height"], "the stage changed height"
        assert address_t(page) == moment, ("the moment in the address changed", moment, address_t(page))
        assert page.locator("#caption").input_value() == "my words"
    assert clock_text(page) == "0:02.9", clock_text(page)


def test_a_reload_or_a_shared_link_opens_in_the_mode_the_address_names(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url, t=2000)
    page.locator("[data-modes] [data-mode=strip]").click()
    page.locator("#panels .pan").first.wait_for()
    page.reload(wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    expect(page.locator("[data-modes] [data-mode=strip]")).to_have_attribute("aria-current", "true")
    page.goto(f"{app_url}/edit/{ITEM}?t=2000&mode=gif", wait_until="domcontentloaded")
    page.locator("#gif-start").wait_for(state="attached")
    expect(page.locator("[data-modes] [data-mode=gif]")).to_have_attribute("aria-current", "true")
    expect(page.locator("#make-gif")).to_be_visible()


def test_a_switch_is_announced_and_one_main_button_stays_on_screen(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    for mode in ("strip", "gif", "meme"):
        page.locator(f"[data-modes] [data-mode={mode}]").click()
        page.wait_for_function("m => document.getElementById('editor').dataset.mode === m", arg=mode)
        assert page.locator(".btn.main:visible").count() == 1, mode
    page.wait_for_function("() => document.getElementById('live').textContent === 'Meme'")


def test_the_old_addresses_open_each_in_its_own_mode(page_wide, app_url):
    page = page_wide
    page.goto(f"{app_url}/make/strip?item={ITEM}&t=2000", wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    expect(page.locator("[data-modes] [data-mode=strip]")).to_have_attribute("aria-current", "true")
    page.goto(f"{app_url}/make/clip?item={ITEM}&start=2908&end=4105", wait_until="domcontentloaded")
    page.locator("#gif-start").wait_for(state="attached")
    expect(page.locator("#gif-start-clock")).to_have_text("0:02.9")
    expect(page.locator("#gif-end-clock")).to_have_text("0:04.1")


# --- Strip: the frames --------------------------------------------------------------------------------------------------

def test_a_strip_opens_with_this_line_and_the_next_and_the_chosen_frame_is_outlined(page_wide, app_url):
    page = page_wide
    open_strip(page, app_url, t=2000)
    assert [f["label"] for f in frames(page)] == ["Frame 1", "Frame 2"]
    assert chosen(page) == 0
    assert page.locator("#panels .pan img").count() == 2
    assert page.locator("#panels .btn.add").inner_text() == "Add frame"
    assert page.locator("#panels .rm").count() == 0, "with two frames there is no cross"
    marked = page.locator("#script [aria-current=true]")
    assert marked.count() == 2, "the script highlights the line of every frame"
    assert marked.first.inner_text().endswith("Stop laughing, it is not funny.")
    assert page.locator("#panels").get_attribute("aria-label") == "Frames"
    assert page.locator(".btn.main:visible").count() == 1


def test_the_big_picture_is_the_chosen_frame_with_its_caption_and_the_scrubber_acts_on_it(page_wide, app_url):
    page = page_wide
    open_strip(page, app_url, t=2000)
    expect(page.locator("#caption")).to_have_value("Stop laughing, it is not funny.")
    page.locator("#panels .pan").nth(1).click()
    assert chosen(page) == 1
    expect(page.locator("#caption")).to_have_value("I only borrowed it for the weekend.")
    assert clock_text(page) == "0:03.5"      # the middle of the line after: 3507 ms
    wait_for_picture(page)
    page.wait_for_function("() => document.getElementById('pic').alt.includes('weekend')")
    page.locator("#scrubber").focus()
    page.keyboard.press("PageDown")                       # one second back, on the chosen frame
    page.wait_for_function("() => document.getElementById('clock').textContent === '0:02.5'")
    assert address_t(page) == 2507
    page.locator("#panels .pan").nth(0).click()
    assert clock_text(page) == "0:02.0", "the first frame kept its moment"
    expect(page.locator("#caption")).to_have_value("Stop laughing, it is not funny.")


def test_typing_in_the_caption_box_changes_only_the_chosen_frame(page_wide, app_url):
    page = page_wide
    open_strip(page, app_url, t=2000)
    bodies = strip_bodies(page)
    page.locator("#panels .pan").nth(1).click()
    page.locator("#caption").fill("second words")
    page.locator("#panels .pan").nth(0).click()
    expect(page.locator("#caption")).to_have_value("Stop laughing, it is not funny.")
    page.locator("#panels .pan").nth(1).click()
    expect(page.locator("#caption")).to_have_value("second words")
    page.wait_for_function("() => document.querySelector('[data-act=save]').getAttribute('href').startsWith('blob:')")
    page.wait_for_load_state("networkidle")
    last = bodies[-1]
    assert [p["boxes"][0]["text"] for p in last["panels"]] == ["Stop laughing, it is not funny.", "second words"]


def test_add_frame_adds_the_line_after_the_last_up_to_four_and_is_then_left_out(page_wide, app_url):
    page = page_wide
    open_strip(page, app_url, t=2000)
    add = page.locator("#panels .btn.add")
    add.click()
    assert [f["label"] for f in frames(page)] == ["Frame 1", "Frame 2", "Frame 3"] and chosen(page) == 2
    expect(page.locator("#caption")).to_have_value("The bell rang twice, did you hear it?")
    assert page.locator("#panels .rm").count() == 1, "the cross is on the chosen frame"
    assert page.locator("#script [aria-current=true]").count() == 3
    add.click()
    assert len(frames(page)) == 4 and chosen(page) == 3
    assert page.locator("#panels .btn.add").count() == 0, "with four frames the button is left out, not disabled"
    assert page.locator("button:disabled").count() == 0
    assert page.evaluate("document.activeElement.getAttribute('aria-label')") == "Frame 4", "focus goes to the new frame"
    page.wait_for_load_state("networkidle")


def test_the_cross_removes_the_chosen_frame_and_is_left_out_at_two(page_wide, app_url):
    page = page_wide
    open_strip(page, app_url, t=2000)
    page.locator("#panels .btn.add").click()
    page.locator("#panels .pan").nth(1).click()
    cross = page.locator("#panels .rm")
    assert cross.get_attribute("aria-label") == "Remove frame 2"
    cross.click()
    assert [f["label"] for f in frames(page)] == ["Frame 1", "Frame 2"]
    assert page.locator("#panels .rm").count() == 0
    assert page.evaluate("document.activeElement.className") == "pan", "focus stays among the frames"
    expect(page.locator("#caption")).to_have_value("The bell rang twice, did you hear it?")
    assert page.locator("#panels .btn.add").count() == 1


def test_a_tap_on_a_script_line_moves_the_chosen_frame_and_fills_its_caption(page_wide, app_url):
    page = page_wide
    open_strip(page, app_url, t=2000)
    page.locator("#panels .pan").nth(1).click()
    page.locator("#script button", has_text="The bell rang twice").first.click()
    expect(page.locator("#caption")).to_have_value("The bell rang twice, did you hear it?")
    assert chosen(page) == 1
    marked = [m.inner_text() for m in page.locator("#script [aria-current=true]").all()]
    assert len(marked) == 2 and marked[0].endswith("Stop laughing, it is not funny.") and marked[1].endswith("The bell rang twice, did you hear it?")
    page.locator("#panels .pan").nth(0).click()
    expect(page.locator("#caption")).to_have_value("Stop laughing, it is not funny.")


def test_the_small_frames_are_keyboard_operable_and_the_chosen_one_is_exposed(page_wide, app_url):
    page = page_wide
    open_strip(page, app_url, t=2000)
    second = page.locator("#panels .pan").nth(1)
    second.focus()
    page.keyboard.press("Enter")
    assert second.get_attribute("aria-pressed") == "true" and page.locator("#panels .pan").nth(0).get_attribute("aria-pressed") == "false"
    assert page.evaluate("document.activeElement.getAttribute('aria-label')") == "Frame 2", "focus stays on the control used"
    page.locator("#panels .pan").nth(0).focus()
    page.keyboard.press("Space")
    assert chosen(page) == 0
    page.keyboard.press("Tab")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.textContent.trim()") == "Add frame"
    page.keyboard.press("Enter")
    assert chosen(page) == 2 and page.evaluate("document.activeElement.getAttribute('aria-label')") == "Frame 3"


# --- Strip: the finished strip --------------------------------------------------------------------------------------------

def test_the_finished_strip_is_made_in_the_background_one_caption_box_per_frame(page_wide, app_url):
    page = page_wide
    with page.expect_request(lambda r: r.url.endswith("/api/strip") and r.method == "POST") as first:
        page.goto(f"{app_url}/edit/{ITEM}?t=2000&mode=strip", wait_until="domcontentloaded")
    body = json.loads(first.value.post_data)
    assert [p["t"] for p in body["panels"]] == [2000, 3507] and all(p["item"] == ITEM for p in body["panels"])
    assert [p["boxes"][0]["text"] for p in body["panels"]] == ["Stop laughing, it is not funny.", "I only borrowed it for the weekend."]
    assert all(len(p["boxes"]) == 1 and p["boxes"][0]["position"] == "bottom" for p in body["panels"])
    assert body["style"] == {"font": "noto", "uppercase": False} and body["width"] == 720
    wait_for_strip(page)
    page.wait_for_load_state("networkidle")


def test_share_copy_and_save_act_on_the_strip_already_in_hand_and_keep_it_once(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=strip", wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    wait_for_strip(page)
    posts: list[dict] = []
    page.on("request", lambda r: posts.append(json.loads(r.post_data)) if r.url.endswith("/api/saved") and r.method == "POST" else None)
    with page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST") as background:
        page.locator("[data-act=share]").click()
    page.wait_for_function("() => window.__shared.length === 1")
    shared = page.evaluate("window.__shared[0]")
    assert shared["type"] == "image/jpeg" and shared["size"] > 1000 and "strip" in shared["name"] and shared["name"].endswith(".jpg")
    page.locator("[data-act=copy]").click()
    page.wait_for_function("() => window.__copied.length === 1")
    assert page.evaluate("window.__copied[0].type") == "image/png"
    with page.expect_download() as download:
        page.locator("[data-act=save]").click()
    assert download.value.suggested_filename.endswith(".jpg")
    page.wait_for_load_state("networkidle")
    assert len(posts) == 1 and posts[0]["from"] == "strip" and len(posts[0]["panels"]) == 2, "one record for the one strip"
    entry = next(e for e in saved_entries(page, scratch_app_url) if e["id"] == background.value.json()["id"])
    assert entry["kind"] == "strip" and entry["item"] == 1 and entry["params"]["panels"][0]["t"] == 1800


def test_a_click_before_the_strip_is_ready_waits_for_it(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    held: list = []
    page.route("**/api/strip", lambda route: held.append(route) if not held else route.continue_())
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=strip", wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    wait_for_picture(page)
    page.locator("[data-act=share]").click()
    page.wait_for_timeout(300)
    assert page.evaluate("window.__shared.length") == 0, "the click waits for the strip"
    held[0].continue_()
    page.wait_for_function("() => window.__shared.length === 1")
    page.unroute("**/api/strip")


def test_no_stale_strip_arrives_late_after_a_change(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    tiny = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360f8cfc00000030101001e2a7c8a0000000049454e44ae426082")
    held: list = []
    sent: list[str] = []
    aborted: list[str] = []

    def answer(route):
        text = json.loads(route.request.post_data)["panels"][0]["boxes"][0]["text"] if json.loads(route.request.post_data)["panels"][0]["boxes"] else ""
        sent.append(text)
        if text == "first words":
            held.append(route)
            return
        route.continue_()

    page.route("**/api/strip", answer)
    page.on("requestfailed", lambda r: aborted.append("failed") if r.url.endswith("/api/strip") else None)
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=strip", wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    wait_for_strip(page)
    page.locator("#caption").fill("first words")
    page.wait_for_function("() => document.querySelector('[data-act=save]').getAttribute('href') === '#'")
    page.wait_for_timeout(400)                                      # the debounce is 150 ms: the first request is out and held
    assert sent[-1] == "first words" and held
    page.locator("#caption").fill("final words")
    wait_for_strip(page)
    for late in held:
        with contextlib.suppress(Exception):           # cancelled by the page: that is the point
            late.fulfill(status=200, content_type="image/png", body=tiny)
    page.wait_for_load_state("networkidle")
    assert aborted, "the earlier strip request was not aborted"
    with page.expect_request(lambda r: r.url.endswith("/api/saved") and r.method == "POST") as post:
        page.locator("[data-act=share]").click()
    assert json.loads(post.value.post_data)["panels"][0]["boxes"][0]["text"] == "final words"
    assert page.evaluate("window.__shared[0].size") > 1000, "the file handed to Share is the real strip"
    page.unroute("**/api/strip")


def test_size_from_options_sets_the_strips_width_and_is_remembered(page_wide, app_url):
    page = page_wide
    open_strip(page, app_url)
    page.locator("[data-open-sheet=options]").click()
    for size, width in (("small", 480), ("large", 1080), ("medium", 720)):
        with page.expect_request(lambda r: r.url.endswith("/api/strip") and r.method == "POST") as request:
            page.locator(f"[data-opt=size] [data-value={size}]").click()
        assert json.loads(request.value.post_data)["width"] == width, size
    page.keyboard.press("Escape")
    expect(page.locator("[data-opt=file]")).to_be_hidden()
    page.reload(wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    wait_for_strip(page)
    page.locator("[data-open-sheet=options]").click()
    expect(page.locator("[data-opt=size] [data-value=medium]")).to_have_attribute("aria-pressed", "true")
    with page.expect_request(lambda r: r.url.endswith("/api/strip") and r.method == "POST") as request:
        page.locator("[data-opt=size] [data-value=large]").click()
    assert json.loads(request.value.post_data)["width"] == 1080
    page.keyboard.press("Escape")
    page.reload(wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    page.locator("[data-open-sheet=options]").click()
    expect(page.locator("[data-opt=size] [data-value=large]")).to_have_attribute("aria-pressed", "true")
    wait_for_strip(page)
    page.evaluate("localStorage.clear()")


def test_options_in_strip_mode_has_no_file_row(page_phone, app_url):
    page = page_phone
    open_strip(page, app_url)
    page.locator("[data-open-sheet=options]").click()
    expect(page.locator("#options")).to_be_visible()
    words = page.locator("#options").inner_text()
    assert "File" not in words and "Video" not in words
    assert page.locator("#options .opt:not([hidden]) button").count() == 8


# --- Strip: the rules from the design ----------------------------------------------------------------------------------

@pytest.mark.parametrize("size", [PHONE, WIDE], ids=["phone", "wide"])
def test_the_counts_hold_in_strip_mode(browser, app_url, size):
    context = browser.new_context(viewport=size, has_touch=size is PHONE, is_mobile=size is PHONE, color_scheme="light")
    page = context.new_page()
    try:
        open_strip(page, app_url)
        page.locator("#panels .btn.add").click()
        assert page.locator(".btn.main:visible").count() == 1, "one filled button per screen"
        choices = page.locator(".make button:visible, .make a:visible, #panels button:visible")
        assert choices.count() <= 9
        main_choices = page.locator(".make button:visible, .make a:visible")
        assert main_choices.count() <= 5, main_choices.all_inner_texts()
        text = interface_text(page) + " " + page.locator("#panels .btn.add").inner_text()
        assert len(text.split()) <= 30, f"{len(text.split())} words: {text}"
        assert not BANNED.search(text), text
        assert page.locator(".make p:visible").count() == 0, "no sentence under a control while Share can work"
        assert page.locator("button:disabled").count() == 0
        if size is PHONE:
            for el in page.locator("#panels button:visible, .step:visible, .bar .icon, .bar .btn, .make .btn").all():
                box = el.bounding_box()
                if not box or not el.is_visible():
                    continue
                assert box["height"] >= 44 and box["width"] >= 44, (el.get_attribute("aria-label") or el.inner_text(), box)
            assert page.locator("figure.pic").bounding_box()["height"] <= PHONE["height"] * 0.36
    finally:
        context.close()


def test_the_page_has_no_overflow_and_the_stage_keeps_one_picture_box_in_strip_mode(page_phone, app_url):
    page = page_phone
    open_editor(page, app_url)
    box = page.locator("figure.pic").bounding_box()
    open_strip(page, app_url)
    assert page.locator("figure.pic").bounding_box()["height"] == box["height"]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_on_a_plain_http_address_strip_has_save_as_the_main_button_and_the_hold_line(browser, app_url):
    context = browser.new_context(viewport=PHONE, has_touch=True, is_mobile=True)
    context.add_init_script(NOT_SECURE)
    page = context.new_page()
    try:
        open_strip(page, app_url)
        assert page.locator("[data-act=share]").is_hidden() and page.locator("[data-act=copy]").is_hidden()
        assert "main" in page.locator("[data-act=save]").get_attribute("class").split()
        assert page.locator(".btn.main:visible").count() == 1
        expect(page.locator(".make .hint")).to_have_text("Press and hold the picture to share or copy it.")
        with page.expect_download() as download:
            page.locator("[data-act=save]").click()
        assert download.value.suggested_filename.endswith(".jpg") and "strip" in download.value.suggested_filename
    finally:
        context.close()


def test_a_strip_that_cannot_be_made_says_so_and_the_buttons_still_say_what_they_do(page_wide, scratch_app_url):
    page = page_wide
    page.route("**/api/strip", lambda route: route.fulfill(status=502, content_type="application/json",
                                                           body='{"error": "The file for this title could not be read. Try again."}'))
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=strip", wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    wait_for_picture(page)
    page.locator("[data-act=save]").click()            # the click asks again, and is told why not
    expect(page.locator("#send-error")).to_have_text("Couldn't save this")
    page.unroute("**/api/strip")
    forgive(page, 502)


# --- Saved: a strip reopens as it was ---------------------------------------------------------------------------------------

def test_a_saved_strip_reopens_in_strip_mode_with_its_frames_and_captions(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=strip", wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    wait_for_strip(page)
    page.locator("#panels .btn.add").click()
    page.locator("#caption").fill("third words")
    page.locator("#panels .pan").nth(0).click()
    page.locator("#caption").fill("first words")
    page.locator("[data-open-sheet=options]").click()
    page.locator("[data-opt=position] [data-value=top]").click()
    page.locator("[data-opt=size] [data-value=small]").click()
    page.keyboard.press("Escape")
    wait_for_strip(page)
    page.wait_for_load_state("networkidle")
    wait_for_strip(page)
    with (page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST") as saved,
          page.expect_download()):
        page.locator("[data-act=save]").click()
    entry = saved.value.json()
    assert entry["kind"] == "strip" and len(entry["params"]["panels"]) == 3 and entry["params"]["width"] == 480
    page.evaluate("localStorage.clear()")
    page.goto(f"{scratch_app_url}/edit/1?saved={entry['id']}", wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    expect(page.locator("[data-modes] [data-mode=strip]")).to_have_attribute("aria-current", "true")
    assert [f["label"] for f in frames(page)] == ["Frame 1", "Frame 2", "Frame 3"] and chosen(page) == 0
    expect(page.locator("#caption")).to_have_value("first words")
    page.locator("#panels .pan").nth(2).click()
    expect(page.locator("#caption")).to_have_value("third words")
    page.locator("[data-open-sheet=options]").click()
    expect(page.locator("[data-opt=position] [data-value=top]")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("[data-opt=size] [data-value=small]")).to_have_attribute("aria-pressed", "true")
    page.keyboard.press("Escape")
    page.evaluate("localStorage.clear()")


# --- the leftover from the last review: Back finds the caption a timing change set -------------------------------------------

def test_back_restores_the_caption_that_a_timing_change_set(scratch_app_url, page_wide):
    page = page_wide
    try:
        open_editor(page, scratch_app_url, t=3000, item=1)
        before = page.locator("#caption").input_value()
        page.locator("[data-open-sheet=options]").click()
        for _ in range(4):
            page.locator("[data-shift='250']").click()
        page.wait_for_function("() => document.getElementById('shift').textContent === '1 s later'")
        after = page.locator("#caption").input_value()
        assert after != before, "the timing change moved the line under the moment, so the caption follows"
        page.keyboard.press("Escape")
        wait_for_picture(page)
        page.goto(f"{scratch_app_url}/search?q=you", wait_until="domcontentloaded")
        page.go_back(wait_until="domcontentloaded")
        page.locator("#script button").first.wait_for()
        expect(page.locator("#caption")).to_have_value(after)
    finally:
        page.request.put(f"{scratch_app_url}/api/items/1/offset", data=json.dumps({"sub_offset_ms": 0}),
                         headers={"Content-Type": "application/json"})


def test_back_brings_every_frame_of_a_strip_back(page_wide, app_url):
    page = page_wide
    open_strip(page, app_url, t=2000)
    page.locator("#panels .btn.add").click()
    page.locator("#panels .btn.add").click()
    page.locator("#caption").fill("last words")
    wanted = frames(page)
    assert len(wanted) == 4 and chosen(page) == 3
    page.goto(f"{app_url}/search?q=you", wait_until="domcontentloaded")
    page.go_back(wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    assert frames(page) == wanted and chosen(page) == 3
    expect(page.locator("#caption")).to_have_value("last words")
    page.evaluate("localStorage.clear()")


def test_every_path_that_sets_the_caption_records_it_for_back(page_wide, app_url):
    page = page_wide
    open_editor(page, app_url, t=2000)
    page.locator("#script button", has_text="The bell rang twice").click()
    state = page.evaluate("history.state")
    assert state["caption"] == "The bell rang twice, did you hear it?" and re.search(r"^\d+$", str(state["t"]))
    page.locator("#caption").fill("typed")
    assert page.evaluate("history.state.caption") == "typed"
    page.locator("[data-modes] [data-mode=strip]").click()
    page.locator("#panels .pan").first.wait_for()
    page.locator("#panels .pan").nth(1).click()
    assert page.evaluate("history.state.caption") == "The kettle is broken, I think."


def test_a_busy_answer_is_retried_and_the_strip_still_arrives(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    seen = {"n": 0}

    def busy_once(route):
        seen["n"] += 1
        if seen["n"] == 1:
            route.fulfill(status=429, headers={"Retry-After": "0"}, content_type="application/json",
                          body='{"error": "Plexiac is busy rendering. Try again in a moment."}')
        else:
            route.continue_()

    page.route("**/api/strip", busy_once)
    page.goto(f"{scratch_app_url}/edit/1?t=1800&mode=strip", wait_until="domcontentloaded")
    page.locator("#panels .pan").first.wait_for()
    wait_for_strip(page)
    assert seen["n"] >= 2
    page.locator("[data-act=share]").click()
    page.wait_for_function("() => window.__shared && window.__shared.length")
    assert page.evaluate("window.__shared[0].size") > 1000, "Share got the real strip after the busy answer"
    page.unroute("**/api/strip")
    forgive(page, 429)

def test_a_saved_strip_opened_from_saved_by_clicking_edits_in_strip_mode_with_its_frames(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    open_strip(page, scratch_app_url, t=1800, item=1)
    page.locator("#panels .btn.add").click()
    page.locator("#caption").fill("third words")
    page.locator("#panels .pan").nth(0).click()
    page.locator("#caption").fill("first words")
    wait_for_strip(page)
    page.wait_for_load_state("networkidle")
    wait_for_strip(page)
    with (page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST") as saved,
          page.expect_download()):
        page.locator("[data-act=save]").click()
    piece = saved.value.json()["id"]
    page.goto(f"{scratch_app_url}/saved", wait_until="domcontentloaded")
    page.locator(f"a[href$='/saved/{piece}']").click()
    page.get_by_role("link", name="Edit").click()
    page.locator("#panels .pan").first.wait_for()
    expect(page.locator("[data-modes] [data-mode=strip]")).to_have_attribute("aria-current", "true")
    assert [f["label"] for f in frames(page)] == ["Frame 1", "Frame 2", "Frame 3"] and chosen(page) == 0
    expect(page.locator("#caption")).to_have_value("first words")
    page.locator("#panels .pan").nth(2).click()
    expect(page.locator("#caption")).to_have_value("third words")
    page.evaluate("localStorage.clear()")
