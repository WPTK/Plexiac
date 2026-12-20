"""Settings, Web address in a real browser: the counts and words, the keyboard, the error beside its field, that a save is
announced, and the two small scripts that replace the server's missing time zone."""
from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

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
    assert page.locator("input[type=text]").count() == 3
    for field in page.locator("input[type=text]").all():
        assert field.bounding_box()["height"] >= 44
        assert page.locator(f"label:has(#{field.get_attribute('id')})").count() == 1      # a visible label
    for box in page.locator("button, a.btn").all():
        assert box.bounding_box()["height"] >= 44, box.inner_text()
    assert page.locator("p:not(.row):not(.note):not(.problem)").count() == 0             # no helper sentence
    text = page.locator("main").inner_text()
    assert not BANNED.search(text) and not JARGON.search(text), text
    assert words(text) <= 12, text
    for label in page.locator(".btn, label span").all_inner_texts():
        assert words(label) <= 3 and not label.endswith("."), label


def test_settings_has_the_row_and_it_opens_the_page_with_back_returning(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/settings")
    page.get_by_role("link", name="Web address").click()
    expect(page.locator("h1")).to_have_text("Web address")
    page.get_by_role("link", name="Back").click()
    expect(page.locator("h1")).to_have_text("Settings")


def test_a_value_saves_with_the_keyboard_alone_and_is_announced(page_wide, scratch_app_url):
    page = page_wide
    page.goto(scratch_app_url + "/settings/web")
    page.locator("#w-hosts").focus()
    page.keyboard.type("keyboard.example")
    page.keyboard.press("Tab")
    page.keyboard.press("Tab")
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


def test_the_first_visit_to_settings_tells_the_server_this_devices_time_zone(browser, scratch_app_url):
    context = browser.new_context(timezone_id="America/New_York", locale="en-US")
    page = context.new_page()
    try:
        page.goto(scratch_app_url + "/settings/web")          # an earlier test may have stored a zone already: clear it
        page.evaluate("async () => { await fetch('/api/settings', {method: 'PUT', headers: {'Content-Type': 'application/json'}, "
                      "body: JSON.stringify({time_zone: ''})}); }")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/api/settings")):
            page.goto(scratch_app_url + "/settings")
        zone = page.evaluate("async () => (await (await fetch('/api/settings')).json()).time_zone")
        assert zone == "America/New_York"
        page.evaluate("async () => { await fetch('/api/settings', {method: 'PUT', headers: {'Content-Type': 'application/json'}, "
                      "body: JSON.stringify({time_zone: ''})}); }")
    finally:
        context.close()


def test_a_time_element_is_shown_in_the_readers_own_zone_and_keeps_its_plain_text_without_script(browser, app_url):
    context = browser.new_context(timezone_id="Pacific/Auckland", locale="en-US")
    page = context.new_page()
    try:
        page.goto(app_url + "/settings/web")
        page.evaluate("""() => { document.body.insertAdjacentHTML('beforeend',
            '<time id="t1" data-local datetime="2026-12-20T23:30:00+00:00">Dec 20, 2026</time>' +
            '<time id="t2" data-local="time" datetime="2026-12-20T23:30:00+00:00">Dec 20, 2026</time>' +
            '<time id="t3" datetime="2026-12-20T23:30:00+00:00">Dec 20, 2026</time>'); }""")
        page.add_script_tag(url=app_url + "/static/js/local-time.js", type="module")
        expect(page.locator("#t1")).to_have_text("Dec 21, 2026")            # already the next day in Auckland
        expect(page.locator("#t2")).to_contain_text("Dec 21, 2026")
        expect(page.locator("#t3")).to_have_text("Dec 20, 2026")            # not marked: left as written
    finally:
        context.close()


def _png() -> bytes:
    import io

    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (64, 36), (20, 90, 160)).save(out, "PNG")
    return out.getvalue()


def test_a_saved_page_shows_its_date_in_the_readers_own_zone(browser, scratch_app_url):
    # A real item kept at 23:30 UTC shows the next day in Auckland. Without the script the server's UTC date stays.
    png = _png()
    context = browser.new_context(timezone_id="Pacific/Auckland", locale="en-US")
    try:
        page = context.new_page()
        page.goto(scratch_app_url + "/saved")
        made = page.request.post(scratch_app_url + "/api/saved", multipart={
            "kind": "meme", "title": "Zone check", "file": {"name": "a.png", "mimeType": "image/png", "buffer": png}})
        assert made.status == 201, made.text()
        page.goto(scratch_app_url + "/saved")
        stamp = page.locator("time[data-local]").first
        local = datetime.fromisoformat(stamp.get_attribute("datetime")).astimezone(ZoneInfo("Pacific/Auckland"))
        expect(stamp).to_have_text(f"{local:%b} {local.day}, {local.year}")
    finally:
        context.close()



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
