"""Settings, Web address in a real browser: the counts and words, the keyboard, the error beside its field, that a save is
announced, and the small script that shows a saved date in the reader's own zone."""
from __future__ import annotations

import re

import pytest
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import expect

from .conftest import PHONE, WIDE

pytestmark = pytest.mark.browser

BANNED = re.compile(r"\b(please|simply|just|easily|quickly|now|successfully|oops|sorry|invalid|we|our|your|click|utilise|etc)\b",
                    re.I)
JARGON = re.compile(r"(?i)\b(host header|cidr|env|environment|restart|reverse proxy|variable)\b")


AXE = Axe()
OPTIONS = {"runOnly": {"type": "tag", "values": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]}, "resultTypes": ["violations"]}


def words(text: str) -> int:
    return len(re.findall(r"\S+", text))


def test_the_page_has_one_filled_button_three_labelled_fields_and_few_words(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/settings/web")
    assert page.locator(".btn.main").count() == 1
    assert page.locator("input[type=text]:not([id^=l-])").count() == 3        # the Links part is checked in test_links_browser.py
    for field in page.locator("input[type=text]:not([id^=l-])").all():
        assert field.bounding_box()["height"] >= 44
        assert page.locator(f"label:has(#{field.get_attribute('id')})").count() == 1      # a visible label
    for box in page.locator("button, a.btn").all():
        assert box.bounding_box()["height"] >= 44, box.inner_text()
    assert page.locator("p:not(.row):not(.note):not(.problem)").count() == 0             # no helper sentence
    text = page.locator("main").inner_text()
    assert not BANNED.search(text) and not JARGON.search(text), text
    above = page.evaluate("""() => { const r = document.createRange(); r.setStart(document.querySelector('main'), 0);
        r.setEndBefore(document.querySelector('main h2')); return r.toString(); }""")        # everything above the Links part
    assert words(above + " Save") <= 12, above
    for label in page.locator(".btn, label span").all_inner_texts():
        assert words(label) <= 3 and not label.endswith("."), label


def test_settings_has_the_row_and_it_opens_the_page_with_back_returning(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/settings")
    page.get_by_role("link", name="Change address").click()
    expect(page.locator("h1")).to_have_text("Web address")
    page.get_by_role("link", name="Back").click()
    expect(page.locator("h1")).to_have_text("Settings")


def test_a_value_saves_with_the_keyboard_alone_and_is_announced(page_wide, scratch_app_url):
    page = page_wide
    page.goto(scratch_app_url + "/settings/web")
    page.locator("#w-hosts").focus()
    page.keyboard.type("keyboard.example")
    for _ in range(3 + 5):                      # proxy, path, then the five boxes of the Links part
        page.keyboard.press("Tab")
    expect(page.locator("button.btn.main")).to_be_focused()
    with page.expect_navigation():
        page.keyboard.press("Enter")
    expect(page.locator("#live")).to_have_text("Saved.")
    expect(page.locator("#w-hosts")).to_have_value("keyboard.example")
    page.locator("#w-hosts").fill("")
    with page.expect_navigation():
        page.locator("button.btn.main").click()
    expect(page.locator("#w-hosts")).to_have_value("")


def test_a_wrong_value_is_explained_beside_its_field_and_kept(page_phone, scratch_app_url):
    page = page_phone
    page.goto(scratch_app_url + "/settings/web")
    page.locator("#w-proxies").fill("nonsense")
    page.locator("#w-path").fill("/ok")
    page.locator("button.btn.main").click()
    expect(page.locator("#w-proxies-err")).to_contain_text("is not an address or a range")
    expect(page.locator("#w-proxies")).to_have_attribute("aria-describedby", "w-proxies-err")
    expect(page.locator("#w-proxies")).to_have_value("nonsense")
    expect(page.locator("#w-path")).to_have_value("/ok")
    assert page.locator(".problem").count() == 1 and not BANNED.search(page.locator("main").inner_text())


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("filled", [False, True])
def test_the_page_and_its_error_state_pass_axe_and_reflow(browser, scratch_app_url, scheme, filled):
    for size, mobile in ((PHONE, True), (WIDE, False), ({"width": 320, "height": 640}, True)):
        options = {"viewport": size, "color_scheme": scheme, "device_scale_factor": 1}
        if mobile:
            options.update(has_touch=True, is_mobile=True)
        context = browser.new_context(**options)
        try:
            page = context.new_page()
            page.goto(scratch_app_url + "/settings/web")
            if filled:
                page.locator("#w-hosts").fill("bad name")
                page.locator("#w-path").fill("/a-rather-long-path-to-test-that-nothing-spills-over-the-edge")
                page.locator("button.btn.main").click()
                page.locator("#w-hosts-err").wait_for()
            page.wait_for_load_state("networkidle")
            bad = [v for v in AXE.run(page, options=OPTIONS).response["violations"] if v["impact"] in ("critical", "serious")]
            assert not bad, [(v["id"], [n["target"] for n in v["nodes"][:2]]) for v in bad]
            assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth"), size
        finally:
            context.close()


def test_a_refused_web_address_puts_focus_on_the_field(page_phone, scratch_app_url):
    """After a refused save the page is drawn again with the field to fix focused, so a screen reader reads its error
    and a keyboard starts there; Save is still a control a finger can reach by scrolling to it."""
    page = page_phone
    page.goto(scratch_app_url + "/settings/web")
    page.locator("#w-proxies").fill("nonsense")
    page.locator("#w-path").fill("not-a-path-???")
    with page.expect_navigation():
        page.locator("button.btn.main").click()
    expect(page.locator("#w-proxies-err")).to_be_visible()
    assert page.evaluate("document.activeElement.id") == "w-proxies", "the first refused field has focus"
    assert page.locator("[autofocus]").count() == 1
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    from .reach import seen
    assert seen(page, ["button.btn.main"]) == [], "Save can still be reached"


def test_a_refused_link_field_takes_focus_when_it_is_the_only_one(page_phone, scratch_app_url):
    page = page_phone
    page.goto(scratch_app_url + "/settings/web")
    page.locator("#l-public_url").fill("not an address")
    with page.expect_navigation():
        page.locator("button.btn.main").click()
    assert page.evaluate("document.activeElement.id") == "l-public_url"
