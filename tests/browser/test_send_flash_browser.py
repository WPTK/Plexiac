"""The pressed Copy, Share or Save reads its own success word for two seconds, without moving anything."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .test_editor_browser import open_editor
from .test_editor_send_browser import RECORDERS

pytestmark = pytest.mark.browser

# the word on screen: the visible span of the control, read from its computed opacity
SHOWN = """(el) => [...el.querySelectorAll('.w > span')]
  .filter((s) => getComputedStyle(s).opacity === '1').map((s) => s.textContent.trim()).join('|')"""


def shown(button) -> str:
    return button.evaluate(SHOWN)


@pytest.mark.parametrize("act, word, own", [("copy", "Copied", "Copy"), ("share", "Shared", "Share"), ("save", "Saved", "Save")])
def test_the_pressed_control_reads_its_success_word_for_two_seconds(page_wide, scratch_app_url, act, word, own):
    page = page_wide
    page.add_init_script(RECORDERS)
    open_editor(page, scratch_app_url, t=2000, item=1)
    button = page.locator(f"[data-act={act}]")
    neighbours = page.locator("[data-send] > *:visible")
    before = button.bounding_box()
    layout = [b.bounding_box() for b in neighbours.all()]
    assert shown(button) == own
    if act == "save":
        with page.expect_download():
            button.click()
    else:
        button.click()
    page.wait_for_function("(a) => document.querySelector(`[data-act=${a}]`).hasAttribute('data-flash')", arg=act)
    assert shown(button) == word
    assert button.bounding_box() == before, "the control keeps its width"
    assert [b.bounding_box() for b in neighbours.all()] == layout, "the neighbours do not move"
    assert page.locator(f"[data-act={act}] .w > span[aria-hidden=true]").count() == 1, "the success word is not read out"
    assert button.evaluate(r"(el) => el.textContent.replace(/\s+/g, ' ').trim()") in (f"{own} {word}", f"{own}{word}")
    expect(button).not_to_have_attribute("data-flash", "", timeout=4000)
    assert shown(button) == own
    assert button.bounding_box() == before


def test_pressing_again_inside_the_two_seconds_still_works(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    open_editor(page, scratch_app_url, t=2000, item=1)
    copy = page.locator("[data-act=copy]")
    copy.click()
    page.wait_for_function("() => window.__copied.length === 1")
    assert copy.get_attribute("data-flash") is not None
    copy.click()
    page.wait_for_function("() => window.__copied.length === 2")
    assert shown(copy) == "Copied"


def test_a_failure_shows_its_sentence_and_not_the_success_word(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    page.add_init_script("""Object.defineProperty(navigator.clipboard, 'write', { value: async () => {
      throw new DOMException('no', 'NotAllowedError'); }, configurable: true });""")
    open_editor(page, scratch_app_url, t=2000, item=1)
    copy = page.locator("[data-act=copy]")
    copy.click()
    expect(page.locator("#send-error")).to_have_text("Tap Copy again")
    assert copy.get_attribute("data-flash") is None
    assert shown(copy) == "Copy"


def test_a_failure_clears_a_success_word_that_is_still_showing(page_wide, scratch_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    page.add_init_script("""const ok = navigator.clipboard.write; let calls = 0;
      Object.defineProperty(navigator.clipboard, 'write', { value: async (items) => {
        if (++calls > 1) throw new DOMException('no', 'NotAllowedError');
        return ok.call(navigator.clipboard, items); }, configurable: true });""")
    open_editor(page, scratch_app_url, t=2000, item=1)
    copy = page.locator("[data-act=copy]")
    copy.click()
    page.wait_for_function("() => document.querySelector('[data-act=copy]').hasAttribute('data-flash')")
    assert shown(copy) == "Copied"
    copy.click()                                   # inside the 2 seconds; this one fails
    expect(page.locator("#send-error")).to_have_text("Tap Copy again")
    assert copy.get_attribute("data-flash") is None, "the old success word is gone at once"
    assert shown(copy) == "Copy"
