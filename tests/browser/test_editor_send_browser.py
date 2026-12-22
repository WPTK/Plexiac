"""Share, Copy and Save in the editor, and what is kept: the saved round trip, one record per picture, reopening.

The browser's own share sheet and clipboard are replaced by recorders (an init script), so the test sees exactly what
the page hands them. Everything made is kept: no Keep button, a background save when one of the three is pressed."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from .conftest import WIDE
from .test_editor_browser import open_editor, wait_for_picture

pytestmark = pytest.mark.browser

RECORDERS = """
window.__shared = []; window.__copied = [];
Object.defineProperty(navigator, 'canShare', { value: (data) => !!(data && data.files && data.files.length), configurable: true });
Object.defineProperty(navigator, 'share', { value: async (data) => {
  window.__shared.push({ name: data.files[0].name, type: data.files[0].type, size: data.files[0].size }); }, configurable: true });
Object.defineProperty(navigator.clipboard, 'write', { value: async (items) => {
  const blob = await items[0].getType('image/png'); window.__copied.push({ type: blob.type, size: blob.size }); }, configurable: true });
"""

NOT_SECURE = "Object.defineProperty(window, 'isSecureContext', { value: false });"


def saved_entries(page, base: str) -> list[dict]:
    return page.request.get(f"{base}/api/saved").json()["items"]


def test_share_hands_the_finished_file_to_the_share_sheet_and_keeps_it(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    open_editor(page, scratch_app_url, t=2000, item=1)
    share = page.locator("[data-act=share]")
    expect(share).to_be_visible()
    assert re.search(r"\.jpg$", page.locator("[data-act=save]").get_attribute("download"))
    with page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST") as background:
        share.click()
    page.wait_for_function("() => window.__shared.length === 1")
    shared = page.evaluate("window.__shared[0]")
    assert shared["type"] == "image/jpeg" and shared["size"] > 1000 and shared["name"].endswith(".jpg")
    assert background.value.status in (200, 201)
    entry = next(e for e in saved_entries(page, scratch_app_url) if e["id"] == background.value.json()["id"])
    assert entry["kind"] == "meme" and entry["item"] == 1 and entry["params"]["t"] == 2000
    assert entry["params"]["boxes"][0]["position"] == "bottom" and entry["params"]["height"] == 720
    assert page.locator("[data-act=keep]").count() == 0, "there is no Keep button"


def test_copy_writes_a_png_and_pressing_everything_keeps_one_record(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    open_editor(page, scratch_app_url, t=3100, item=1)
    page.locator("#caption").fill("one picture, three buttons")
    wait_for_picture(page)
    page.wait_for_function("() => document.getElementById('pic').alt.includes('three buttons')")
    before = len(saved_entries(page, scratch_app_url))
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.url.endswith("/api/saved") and r.method == "POST" else None)
    page.locator("[data-act=copy]").click()
    page.wait_for_function("() => window.__copied.length === 1")
    assert page.evaluate("window.__copied[0].type") == "image/png"
    page.locator("[data-act=share]").click()
    page.wait_for_function("() => window.__shared.length === 1")
    with page.expect_download() as download:
        page.locator("[data-act=save]").click()
    assert download.value.suggested_filename.endswith(".jpg")
    page.wait_for_load_state("networkidle")
    assert len(posts) == 1, "the client sends a picture to Saved once"
    entries = saved_entries(page, scratch_app_url)
    assert len(entries) == before + 1, "the same picture is recorded once"
    assert entries[0]["params"]["boxes"][0]["text"] == "one picture, three buttons"


# Counts the answers to /api/saved that the page has finished with. The wrapper reads its own copy of the body and counts one
# task later, so the page's own handling of the answer (which drops the failed save from its cache) is over before the count.
# shortcut: assumes the page's body read finishes no later than ours; upgrade by hooking the page's own promise if that breaks.
SAVE_SETTLED = """
(() => {
  window.__saveSettled = 0;
  const realFetch = window.fetch;
  window.fetch = (...args) => {
    const answer = realFetch(...args);
    if (String(args[0]).endsWith('/api/saved')) {
      answer.then((r) => r.clone().text()).catch(() => {}).finally(() => setTimeout(() => { window.__saveSettled++; }, 0));
    }
    return answer;
  };
})();
"""


def test_a_failed_background_save_never_breaks_share_copy_or_save(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    page.add_init_script(SAVE_SETTLED)
    page.guard.forgive(507)                           # the refusals are arranged
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" and r.url.endswith("/api/saved") else None)
    page.route("**/api/saved", lambda route: route.fulfill(status=507, content_type="application/json", body='{"error": "full"}')
               if route.request.method == "POST" else route.continue_())
    open_editor(page, scratch_app_url, t=1000, item=1)
    page.locator("[data-act=share]").click()
    page.wait_for_function("() => window.__shared.length === 1")
    page.wait_for_function("() => window.__saveSettled === 1")      # the refusal has come back and been handled
    assert len(posts) == 1
    page.locator("[data-act=share]").click()          # a second press tries the background save again
    page.wait_for_function("() => window.__shared.length === 2")
    page.wait_for_function("() => window.__saveSettled === 2")
    assert len(posts) == 2, posts
    page.locator("[data-act=copy]").click()
    page.wait_for_function("() => window.__copied.length === 1")
    assert page.evaluate("window.__copied[0].type") == "image/png"
    with page.expect_download() as download:
        page.locator("[data-act=save]").click()
    assert download.value.suggested_filename.endswith(".jpg")
    assert page.locator("#send-error").is_hidden(), "a failed background save is never shown as a failed Share"
    page.unroute("**/api/saved")
    page.guard.problems[:] = [p for p in page.guard.problems if "status of 507" not in p]


def test_a_refused_share_is_said_beside_the_row_and_cleared_by_the_next_success(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    page.add_init_script("""
      let refuse = true;
      Object.defineProperty(navigator, 'share', { value: async (data) => {
        if (refuse) { refuse = false; throw new DOMException('used up', 'NotAllowedError'); }
        window.__shared.push({ name: data.files[0].name }); }, configurable: true });""")
    open_editor(page, scratch_app_url, t=1000, item=1)
    page.locator("[data-act=share]").click()
    error = page.locator("#send-error")
    expect(error).to_be_visible()
    assert error.inner_text() == "Tap Share again"
    page.locator("[data-act=share]").click()
    page.wait_for_function("() => window.__shared.length === 1")
    expect(error).to_be_hidden()


def test_a_saved_piece_reopens_as_it_was(page_wide, scratch_app_url):
    page = page_wide
    open_editor(page, scratch_app_url, t=2500, item=1)
    page.locator("#caption").fill("words to keep")
    page.locator("[data-open-sheet=options]").click()
    page.locator("[data-opt=position] [data-value=top]").click()
    page.locator("[data-opt=size] [data-value=small]").click()
    page.keyboard.press("Escape")
    wait_for_picture(page)
    page.wait_for_function("() => document.getElementById('pic').alt.includes('words to keep')")
    with (page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST") as saved,
          page.expect_download()):
        page.locator("[data-act=save]").click()
    entry = saved.value.json()
    assert saved.value.status in (200, 201) and entry["params"]["height"] == 480
    page.evaluate("localStorage.clear()")             # the device remembers nothing: only the saved entry does
    page.goto(f"{scratch_app_url}/edit/1?saved={entry['id']}", wait_until="domcontentloaded")
    page.locator("#script button").first.wait_for()
    assert page.locator("#caption").input_value() == "words to keep"
    assert page.locator("#clock").inner_text() == "0:02.5"
    page.locator("[data-open-sheet=options]").click()
    expect(page.locator("[data-opt=position] [data-value=top]")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("[data-opt=size] [data-value=small]")).to_have_attribute("aria-pressed", "true")
    page.keyboard.press("Escape")
    wait_for_picture(page)
    page.evaluate("localStorage.clear()")


def test_on_a_plain_http_address_save_is_the_main_button_and_one_line_says_press_and_hold(browser, app_url):
    context = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    context.add_init_script(NOT_SECURE)
    page = context.new_page()
    try:
        open_editor(page, app_url, t=5000)
        assert page.locator("[data-act=share]").is_hidden() and page.locator("[data-act=copy]").is_hidden()
        save = page.locator("[data-act=save]")
        assert "main" in save.get_attribute("class").split()
        assert page.locator(".btn.main:visible").count() == 1
        expect(page.locator(".make .hint")).to_have_text("Press and hold the picture to share or copy it.")
        assert page.locator("#pic").get_attribute("src").startswith("blob:"), "the picture on screen is the finished file"
        with page.expect_download() as download:
            save.click()
        assert download.value.suggested_filename.endswith(".jpg")
    finally:
        context.close()


def test_share_and_copy_are_left_out_when_the_browser_cannot_do_them(browser, app_url):
    context = browser.new_context(viewport=WIDE)
    context.add_init_script("Object.defineProperty(navigator, 'canShare', { value: undefined }); "
                            "Object.defineProperty(navigator, 'share', { value: undefined }); window.ClipboardItem = undefined;")
    page = context.new_page()
    try:
        open_editor(page, app_url, t=5000)
        assert page.locator("[data-act=share]").is_hidden() and page.locator("[data-act=copy]").is_hidden()
        assert page.locator("[data-act]:disabled").count() == 0
        assert "main" in page.locator("[data-act=save]").get_attribute("class").split()
    finally:
        context.close()
