"""Share links in a real browser: the Links part of the Web address page (counts, words, keyboard, the error beside
its field, that the secret is never shown) and the copy-link action in share.js (the clipboard, the live region, the
error line). The control is "Copy link" in the send row of a saved GIF and of a made GIF."""
from __future__ import annotations

import io
import re

import httpx
import pytest
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import expect

from plexiac import demo
from test_links import BUCKET, ENDPOINT, KEY_ID, PUBLIC, FakeBucket, gif_bytes
from test_links import SECRET as BUCKET_SECRET

from .conftest import PHONE, WIDE, Guard, serve, wait_for_items
from .test_editor_gif_browser import open_gif
from .test_editor_send_browser import RECORDERS

pytestmark = pytest.mark.browser

BANNED = re.compile(r"\b(please|simply|just|easily|quickly|now|successfully|oops|sorry|invalid|we|our|your|click|utilise|etc)\b",
                    re.I)
SECRET = "browser-test-secret-5d1e0b72"
FIVE = {"#l-endpoint": "https://storage.example", "#l-bucket": "links-bucket", "#l-key_id": "AKIDEXAMPLE0000000001",
        "#l-secret": SECRET, "#l-public_url": "https://links.example"}


AXE = Axe()
AXE_OPTIONS = {"runOnly": {"type": "tag", "values": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]},
               "resultTypes": ["violations"]}


def words(text: str) -> int:
    return len(re.findall(r"\S+", text))


def test_the_links_part_has_five_labelled_fields_one_filled_button_and_no_helper_sentence(page_phone, scratch_app_url):
    page = page_phone
    page.goto(scratch_app_url + "/settings/web")
    fields = page.locator("input[id^=l-]")
    assert fields.count() == 5
    for field in fields.all():
        assert field.bounding_box()["height"] >= 44
        assert page.locator(f"label:has(#{field.get_attribute('id')})").count() == 1      # a visible label
    assert page.locator("#l-secret").get_attribute("type") == "password"
    assert page.locator("#l-secret").get_attribute("autocomplete") == "new-password"
    assert page.locator(".btn.main").count() == 1
    assert page.locator("main h2").all_inner_texts() == ["Links"]
    labels = page.locator("label span").all_inner_texts()
    assert labels[-5:] == ["Bucket address", "Bucket name", "Access key", "Secret key", "Public address"]
    for label in labels:
        assert words(label) <= 4 and not label.endswith(".") and ":" not in label, label
    assert page.locator("p:not(.row):not(.note):not(.problem)").count() == 0
    assert not BANNED.search(page.locator("main").inner_text())
    assert words(page.locator("main").inner_text()) <= 30


def test_all_five_save_with_the_keyboard_turn_links_on_and_the_secret_is_never_shown(page_wide, scratch_app_url):
    page = page_wide
    page.goto(scratch_app_url + "/settings/web")
    expect(page.locator("label:has(#l-secret) span")).to_have_text("Secret key")
    page.locator("#l-endpoint").focus()
    for i, (selector, value) in enumerate(FIVE.items()):
        expect(page.locator(selector)).to_be_focused()
        page.keyboard.type(value)
        if i < 4:
            page.keyboard.press("Tab")
    page.keyboard.press("Enter")                                  # a form submits from a field
    expect(page.locator("#web-saved")).to_have_text("Saved.")
    expect(page.locator("label:has(#l-secret) span")).to_have_text("Secret key (stored)")      # the state is in the label, not a placeholder
    secret = page.locator("#l-secret")
    expect(secret).to_have_value("")
    assert SECRET not in page.content()
    assert SECRET not in page.evaluate("JSON.stringify(Array.from(document.querySelectorAll('input')).map(i => [i.value, i.placeholder]))")
    expect(page.locator("#l-bucket")).to_have_value("links-bucket")
    # saving again with the secret box empty keeps the secret: links stay on
    with page.expect_navigation():                                # a plain form post: the answer is a new page
        page.locator("button.btn.main").click()
    expect(page.locator("label:has(#l-secret) span")).to_have_text("Secret key (stored)")
    with page.expect_navigation():
        page.get_by_role("button", name="Forget secret").click()
    expect(page.locator("label:has(#l-secret) span")).to_have_text("Secret key")
    expect(page.get_by_role("button", name="Forget secret")).to_have_count(0)


def test_a_refused_address_is_explained_beside_its_field_and_keeps_what_was_typed(page_phone, scratch_app_url):
    page = page_phone
    page.goto(scratch_app_url + "/settings/web")
    page.locator("#l-endpoint").fill("http://storage.example")
    page.locator("#l-secret").fill(SECRET)
    page.locator("button.btn.main").click()
    error = page.locator("#l-endpoint-err")
    expect(error).to_contain_text("https://")
    assert words(error.inner_text()) <= 20
    expect(page.locator("#l-endpoint")).to_have_attribute("aria-invalid", "true")
    expect(page.locator("#l-endpoint")).to_have_attribute("aria-describedby", "l-endpoint-err")
    expect(page.locator("#l-endpoint")).to_have_value("http://storage.example")
    expect(page.locator("#l-secret")).to_have_value("")                              # a secret is never put back
    assert SECRET not in page.content()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("state", ["saved", "refused"])
def test_the_links_states_pass_axe_and_reflow(browser, scratch_app_url, scheme, state):
    """Links on (saved, a secret stored) and a refused address, at phone, desktop and 320 px wide."""
    try:
        _links_states_pass_axe_and_reflow(browser, scratch_app_url, scheme, state)
    finally:                                                     # leave the shared server with links off, pass or fail
        context = browser.new_context()
        try:
            page = context.new_page()
            page.goto(scratch_app_url + "/settings/web")
            forget = page.get_by_role("button", name="Forget secret")
            if forget.count():
                with page.expect_navigation():
                    forget.click()
                expect(page.get_by_role("button", name="Forget secret")).to_have_count(0)
        finally:
            context.close()


def _links_states_pass_axe_and_reflow(browser, scratch_app_url, scheme, state):
    for size, mobile in ((PHONE, True), (WIDE, False), ({"width": 320, "height": 640}, True)):
        options = {"viewport": size, "color_scheme": scheme, "device_scale_factor": 1}
        if mobile:
            options.update(has_touch=True, is_mobile=True)
        context = browser.new_context(**options)
        try:
            page = context.new_page()
            page.goto(scratch_app_url + "/settings/web")
            for selector, value in FIVE.items():
                page.locator(selector).fill(value)
            if state == "refused":
                page.locator("#l-endpoint").fill("http://storage.example")
            page.locator("button.btn.main").click()
            page.locator("#l-endpoint-err" if state == "refused" else "#web-saved").wait_for()
            if state == "saved":
                expect(page.locator("label:has(#l-secret) span")).to_have_text("Secret key (stored)")
                assert page.get_by_role("button", name="Forget secret").count() == 1
            page.wait_for_load_state("networkidle")
            bad = [v for v in AXE.run(page, options=AXE_OPTIONS).response["violations"] if v["impact"] in ("critical", "serious")]
            assert not bad, [(v["id"], [n["target"] for n in v["nodes"][:2]]) for v in bad]
            assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth"), size
            for box in page.locator("button, a.btn").all():
                if mobile:
                    assert box.bounding_box()["height"] >= 44, box.inner_text()
        finally:
            context.close()


# --- the copy-link action ----------------------------------------------------------------------------------------

# Replaces the clipboard before any script runs: every text written is recorded, so no engine needs a permission.
CLIPBOARD_STUB = """
window.__copied = [];
Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
    writeText: (text) => { window.__copied.push(text); return Promise.resolve(); } } });
"""


SHOWN = """(el) => [...el.querySelectorAll('.w > span')]
  .filter((s) => getComputedStyle(s).opacity === '1').map((s) => s.textContent.trim()).join('|')"""
SETTINGS = {"links_endpoint": ENDPOINT, "links_bucket": BUCKET, "links_key_id": KEY_ID,
            "links_secret": BUCKET_SECRET, "links_public_url": PUBLIC}


def still_bytes() -> bytes:
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (64, 36), (20, 90, 200)).save(out, "PNG")
    return out.getvalue()


def keep(base: str, name: str, mime: str, data: bytes) -> int:
    made = httpx.post(base + "/api/saved", data={"kind": "clip", "title": "A piece", "params": "{}"},
                      files={"file": (name, data, mime)})
    made.raise_for_status()
    return made.json()["id"]


@pytest.fixture(scope="module")
def link_site(tmp_path_factory):
    """A server of its own whose bucket is a fake one in this process, with links on, one saved GIF and one picture."""
    bucket = FakeBucket()
    data = tmp_path_factory.mktemp("links-demo") / "data"
    demo.build(data, episodes=1, limit=2, seconds=5)

    def wire(app) -> None:
        app.state.links_transport = bucket.transport()
    with serve(data, prepare=wire) as base:
        httpx.put(base + "/api/settings", json=SETTINGS).raise_for_status()
        yield base, bucket


def link_posts(page) -> list[str]:
    posts: list[str] = []
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" and r.url.endswith("/link") else None)
    return posts


def test_the_saved_gif_page_offers_copy_link_makes_the_link_once_copies_it_and_says_so(browser, link_site):
    base, bucket = link_site
    saved = keep(base, "a.gif", "image/gif", gif_bytes((10, 120, 60)))
    context = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    page = context.new_page()
    page.add_init_script(CLIPBOARD_STUB)
    guard = Guard(page)
    posts = link_posts(page)
    try:
        page.goto(f"{base}/saved/{saved}")
        button = page.locator("[data-act=copy-link]")
        expect(button).to_be_visible()
        assert button.evaluate(SHOWN) == "Copy link"
        assert page.locator("[data-send] .btn.main").count() == 1 and page.locator("[data-send] > *:visible").count() <= 5
        before = button.bounding_box()
        button.click()
        page.wait_for_function("() => window.__copied.length === 1")
        copied = page.evaluate("window.__copied[0]")
        assert re.fullmatch(re.escape(PUBLIC) + r"/(?:[A-Z][a-z]+){2}[0-9a-z]{8}\.gif", copied), copied
        assert len(posts) == 1 and len(bucket.objects) == 1 and copied.rsplit("/", 1)[1].lower() in bucket.objects
        expect(button).to_have_attribute("data-flash", "")
        assert button.evaluate(SHOWN) == "Link copied"
        assert button.bounding_box() == before, "the control keeps its width"
        expect(page.locator("#live")).to_have_text("Link copied")
        expect(page.locator("[data-send-error]")).to_be_hidden()
        expect(button).not_to_have_attribute("data-flash", "", timeout=4000)
        assert button.evaluate(SHOWN) == "Copy link"
        uploads = len(bucket.requests)
        button.click()                                        # again: the same address, nothing uploaded
        page.wait_for_function("() => window.__copied.length === 2")
        assert page.evaluate("window.__copied") == [copied, copied] and len(bucket.requests) == uploads
    finally:
        context.close()
    guard.check()


def test_copy_link_is_marked_busy_while_the_upload_runs_and_a_second_press_sends_nothing(browser, link_site):
    base, _ = link_site
    saved = keep(base, "busy.gif", "image/gif", gif_bytes((30, 30, 200)))
    context = browser.new_context()
    page = context.new_page()
    page.add_init_script(CLIPBOARD_STUB)
    held: list = []
    page.route("**/link", lambda route: held.append(route))      # the request waits until the test lets it go
    posts = link_posts(page)
    try:
        page.goto(f"{base}/saved/{saved}")
        button = page.locator("[data-act=copy-link]")
        button.click()
        expect(button).to_have_attribute("aria-busy", "true")
        wait_for_items(page, held)                                # the upload is out and held before the second press
        wait_for_items(page, posts)
        button.click()
        page.wait_for_timeout(200)                                # a negative check: the second press must send nothing
        assert len(posts) == 1 and len(held) == 1
        held[0].continue_()
        page.wait_for_function("() => window.__copied.length === 1")
        expect(button).not_to_have_attribute("aria-busy", "true")
        assert button.evaluate(SHOWN) == "Link copied"
    finally:
        context.close()


def test_a_still_picture_keeps_copy_and_has_no_copy_link(browser, link_site):
    base, _ = link_site
    saved = keep(base, "a.png", "image/png", still_bytes())
    context = browser.new_context()
    page = context.new_page()
    page.add_init_script(RECORDERS)
    posts = link_posts(page)
    try:
        page.goto(f"{base}/saved/{saved}")
        expect(page.locator("[data-act=copy]")).to_be_visible()
        assert page.locator("[data-act=copy]").evaluate(SHOWN) == "Copy"
        expect(page.locator("[data-act=copy-link]")).to_be_hidden()
        assert posts == []
    finally:
        context.close()


def test_copy_link_is_left_out_where_the_browser_cannot_write_text(browser, link_site):
    base, _ = link_site
    saved = keep(base, "b.gif", "image/gif", gif_bytes((90, 10, 60)))
    context = browser.new_context()
    page = context.new_page()
    page.add_init_script("Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });")
    try:
        page.goto(f"{base}/saved/{saved}")
        expect(page.locator("[data-act=save]")).to_be_visible()
        expect(page.locator("[data-act=copy-link]")).to_be_hidden()
    finally:
        context.close()


def test_with_links_off_there_is_no_control_and_no_request_to_the_link_route(browser, tmp_path_factory):
    data = tmp_path_factory.mktemp("links-off") / "data"
    demo.build(data, episodes=1, limit=2, seconds=5)
    with serve(data) as base:
        saved = keep(base, "a.gif", "image/gif", gif_bytes())
        context = browser.new_context()
        page = context.new_page()
        page.add_init_script(CLIPBOARD_STUB)
        requests: list[str] = []
        page.on("request", lambda r: requests.append(r.url))
        try:
            for path in (f"/saved/{saved}", "/saved", "/edit/1?t=2000&mode=gif"):
                page.goto(base + path, wait_until="networkidle")
                assert page.locator("[data-act=copy-link]").count() == 0, path
            assert not [u for u in requests if "/link" in u and "/api/" in u]
        finally:
            context.close()


def test_the_made_gif_in_the_editor_offers_copy_link_and_copies_the_address_of_its_saved_piece(browser, link_site):
    base, bucket = link_site
    context = browser.new_context(viewport=WIDE)
    page = context.new_page()
    page.add_init_script(CLIPBOARD_STUB)
    posts = link_posts(page)
    try:
        open_gif(page, base)
        page.locator("#make-gif").click()
        button = page.locator("[data-act=copy-link]")
        expect(button).to_be_visible(timeout=30000)
        assert button.evaluate(SHOWN) == "Copy link"
        button.click()
        page.wait_for_function("() => window.__copied.length === 1")
        copied = page.evaluate("window.__copied[0]")
        assert copied.startswith(PUBLIC + "/") and copied.endswith((".gif", ".mp4")), copied
        assert len(posts) == 1 and copied.rsplit("/", 1)[1].lower() in bucket.objects
        expect(page.locator("#live")).to_have_text("Link copied")
        expect(page.locator("[data-send-error]")).to_be_hidden()
    finally:
        context.close()


def test_a_failed_upload_puts_one_sentence_in_the_error_line_and_says_nothing_was_copied(browser, tmp_path_factory):
    bucket = FakeBucket()
    bucket.down = True
    data = tmp_path_factory.mktemp("links-down") / "data"
    demo.build(data, episodes=1, limit=2, seconds=5)

    def wire(app) -> None:
        app.state.links_transport = bucket.transport()
    with serve(data, prepare=wire) as base:
        httpx.put(base + "/api/settings", json=SETTINGS).raise_for_status()
        saved = keep(base, "a.gif", "image/gif", gif_bytes())
        context = browser.new_context()
        page = context.new_page()
        page.add_init_script(CLIPBOARD_STUB)
        page.on("console", lambda m: None)          # the failed request is expected to log a 502 in the console
        try:
            page.goto(f"{base}/saved/{saved}")
            button = page.locator("[data-act=copy-link]")
            button.click()
            error = page.locator("[data-send-error]")
            expect(error).to_be_visible()
            expect(error).to_have_text("Could not reach the bucket.")
            assert page.evaluate("document.getElementById('live').textContent") != "Link copied"
            assert page.evaluate("window.__copied") == [] and button.get_attribute("data-flash") is None
            bucket.down = False                                    # the next press works and clears the line
            button.click()
            page.wait_for_function("() => window.__copied.length === 1")
            expect(error).to_be_hidden()
        finally:
            context.close()


def test_a_made_gif_whose_save_failed_has_no_copy_link(browser, link_site):
    base, _ = link_site
    context = browser.new_context(viewport=WIDE)
    page = context.new_page()
    page.add_init_script(CLIPBOARD_STUB)
    page.on("console", lambda m: None)              # the refused save logs a failed request
    page.route("**/api/saved", lambda route: route.abort() if route.request.method == "POST" else route.continue_())
    try:
        open_gif(page, base)
        page.locator("#make-gif").click()
        expect(page.locator("#made")).to_be_visible(timeout=30000)
        expect(page.locator("[data-act=copy-link]")).to_be_hidden()
    finally:
        context.close()


def test_two_quick_presses_on_copy_link_make_one_request(browser, link_site):
    base, _ = link_site
    saved = keep(base, "q.gif", "image/gif", gif_bytes((90, 20, 60)))
    context = browser.new_context(viewport=WIDE)
    page = context.new_page()
    page.add_init_script(CLIPBOARD_STUB)
    posts = link_posts(page)
    try:
        page.goto(f"{base}/saved/{saved}")
        button = page.locator("[data-act=copy-link]")
        expect(button).to_be_visible()
        button.evaluate("(b) => { b.click(); b.click(); }")
        page.wait_for_function("() => window.__copied.length >= 1")
        page.wait_for_timeout(300)
        assert len(posts) == 1 and len(page.evaluate("window.__copied")) == 1
    finally:
        context.close()
