"""The real flows, driven in a browser on the demo library: search, facets, scenes, the builders and sharing."""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from .conftest import shot

pytestmark = pytest.mark.browser

QUERY = "are you kidding"
ITEM = 2                     # the demo episode whose best match for QUERY has three more matches behind it

# Pretends to be an insecure page or a secure one with a clipboard and a share sheet, before any page script runs.
INSECURE = """
Object.defineProperty(window, 'isSecureContext', {value: false, configurable: true});
Object.defineProperty(navigator, 'clipboard', {value: undefined, configurable: true});
Object.defineProperty(navigator, 'share', {value: undefined, configurable: true});
Object.defineProperty(navigator, 'canShare', {value: undefined, configurable: true});
"""
SECURE_WITH_CLIPBOARD_AND_SHARE = """
Object.defineProperty(window, 'isSecureContext', {value: true, configurable: true});
window.ClipboardItem = window.ClipboardItem || function ClipboardItem() {};
Object.defineProperty(navigator, 'clipboard', {value: {write: async () => {}, writeText: async () => {}}, configurable: true});
navigator.canShare = () => true;
navigator.share = async () => {};
"""


def wait_results(page):
    page.locator("#results li.hit").first.wait_for(state="visible")
    page.wait_for_load_state("networkidle")


def tab_to(page, selector: str, limit: int = 80) -> None:
    """Press Tab until the focused element matches `selector`; fails when it is never reached."""
    for _ in range(limit):
        if page.evaluate("(s) => !!document.activeElement && document.activeElement.matches(s)", selector):
            return
        page.keyboard.press("Tab")
    raise AssertionError(f"Tab never reached {selector}")


def until(condition, timeout: float = 15.0, what: str = "the condition") -> None:
    """Wait for something outside the page (a process) to become true, polling it; fails with `what` on timeout."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.05)


def query_of(request) -> str:
    return parse_qs(urlsplit(request.url).query).get("q", [""])[0]


def ffmpeg_children() -> list:
    psutil = pytest.importorskip("psutil")
    me = psutil.Process()
    return [p for p in me.children(recursive=True) if "ffmpeg" in (p.name() or "").lower()]


# ---- search -------------------------------------------------------------------------------------------------------

def test_typing_quickly_leaves_only_the_last_search(page_wide, app_url):
    page = page_wide
    seen: list[str] = []
    held: list = []

    def slow_unless_last(route):
        q = query_of(route.request)
        seen.append(q)
        if q and q != QUERY:
            held.append(route)                   # an earlier search answers late: only after the last one is on its way
            return
        with contextlib.suppress(Exception):
            route.continue_()
        for late in held:
            with contextlib.suppress(Exception):     # the page may already have cancelled this request
                late.continue_()
        held.clear()

    page.route(re.compile(r".*/search\?.*"), slow_unless_last)
    page.goto(app_url + "/search")
    page.locator("#q").click()
    for chunk, expected in (("are you", "are you"), (" kid", "are you kid"), ("ding", QUERY)):
        with page.expect_request(lambda r, e=expected: "/search" in r.url and query_of(r) == e):
            page.keyboard.type(chunk, delay=20)     # each part is searched on its own
    page.locator("#results li.hit").first.wait_for()
    page.wait_for_load_state("networkidle")      # every stale answer has arrived by now
    assert len(set(seen)) > 1, "the test did not make several searches"
    assert parse_qs(urlsplit(page.url).query)["q"] == [QUERY]
    lines = page.locator("#results li.hit .hit-line").all_inner_texts()
    assert lines and all("kidding" in line.lower() for line in lines)
    assert page.locator("#results mark").first.inner_text().lower() in [*QUERY.split(), "are you kidding"]
    assert page.locator("#q").input_value() == QUERY


def test_facet_sheet_stays_open_and_done_returns_focus(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/search?q=kidding")
    page.locator("#results li.hit").first.wait_for(state="visible")
    chip = page.locator("#filters-chip")
    expect(chip).to_be_visible()     # search.js has run: it shows the chip on a phone, and its handlers are in place
    before = page.locator("#results li.hit").count()
    chip.click()
    sheet = page.locator("#filter-sheet")
    sheet.wait_for(state="visible")
    shot(page, "flow-facet-sheet-phone")
    sheet.evaluate("el => el.querySelector('details[data-facet=\"show\"]').open = true")
    option = sheet.locator("label.facet-option[data-label='second shift']")
    option.click()
    expect(page.locator("#results li.hit")).to_have_count(1)
    assert before > 1
    assert sheet.is_visible(), "choosing a filter must not close the sheet"
    assert page.locator("#filter-count").inner_text().strip() == "1"
    counts = sheet.locator("details[data-facet='genre'] .facet-count").all_text_contents()
    assert counts and all(int(c) <= 1 for c in counts), "the counts follow the selection"
    sheet.get_by_role("button", name="Done").click()
    sheet.wait_for(state="hidden")
    assert page.evaluate("document.activeElement.id") == "filters-chip"


def test_more_expands_and_its_links_open_the_scene_at_that_time(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search?q=kidding")
    wait_results(page)
    hit = page.locator("#results li.hit").nth(1)      # the first result opens its list by itself
    more = hit.locator("details.hit-more")
    assert not more.evaluate("el => el.open")
    more.locator("summary").click()
    link = more.locator("ul li a").nth(1)
    link.wait_for(state="visible")
    href = link.get_attribute("href")
    t = int(parse_qs(urlsplit(href).query)["t"][0])
    link.click()
    page.wait_for_url(re.compile(r"/scene/\d+\?t=\d+"))
    assert f"t={t}" in page.url
    clock = f"{t // 60000}:{t // 1000 % 60:02d}"
    assert page.locator("#scene-tc").inner_text().strip() == clock


def test_keyboard_only_from_search_to_a_kept_meme(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/search")
    page.locator("body").press("/")                          # the shortcut that focuses the search field
    assert page.evaluate("document.activeElement.id") == "q"
    page.keyboard.type("kidding", delay=30)
    page.locator("#results li.hit").first.wait_for()
    page.wait_for_load_state("networkidle")
    tab_to(page, "#results li.hit [data-act='meme']")
    page.keyboard.press("Enter")
    page.wait_for_url(re.compile(r"/make/meme\?"))
    page.wait_for_load_state("networkidle")
    tab_to(page, "#text-0")
    with page.expect_response(lambda r: r.url.endswith("/api/meme") and "Not on my watch" in (r.request.post_data or "")):
        page.keyboard.type("Not on my watch")
    expect(page.locator("#busy")).to_be_hidden()
    tab_to(page, "[data-act='keep']")
    with page.expect_response(re.compile(r".*/api/saved$")) as saved:
        page.keyboard.press("Enter")
    assert saved.value.status in (200, 201)
    kept = page.get_by_role("link", name=re.compile("Kept"))
    kept.wait_for()
    assert kept.evaluate("el => el === document.activeElement"), "focus must land on the new Kept link"


# ---- builders -----------------------------------------------------------------------------------------------------

def test_meme_preview_follows_typing_and_the_kept_picture_is_that_preview(page_wide, app_url):
    page = page_wide
    renders: list[tuple[dict, bytes]] = []

    def record(response):
        if response.url.endswith("/api/meme") and response.request.method == "POST" and response.ok:
            renders.append((json.loads(response.request.post_data or "{}"), response.body()))

    page.on("response", record)
    page.goto(app_url + f"/make/meme?item={ITEM}&t=3000")
    page.wait_for_load_state("networkidle")
    field = page.locator("#text-0")
    field.click()
    with page.expect_response(lambda r: r.url.endswith("/api/meme") and "first words" in (r.request.post_data or "")):
        page.keyboard.type("first words", delay=20)
    field.fill("")
    with page.expect_response(lambda r: r.url.endswith("/api/meme") and "final words" in (r.request.post_data or "")):
        page.keyboard.type("final words", delay=20)
    expect(page.locator("#busy")).to_be_hidden()
    page.wait_for_load_state("networkidle")
    assert renders, "typing did not ask for a new picture"
    body, picture = renders[-1]
    assert "final words" in json.dumps(body)
    shot(page, "flow-meme-wide")
    with page.expect_response(re.compile(r".*/api/saved$")) as saved:
        page.locator("[data-act='keep']").click()
    entry = saved.value.json()
    assert json.loads(saved.value.request.post_data)["boxes"] == body["boxes"]
    kept = page.request.get(app_url + f"/api/saved/{entry['id']}/file")
    assert kept.ok
    assert hashlib.sha256(kept.body()).digest() == hashlib.sha256(picture).digest()


def test_strip_with_three_panels(page_phone, app_url):
    page = page_phone
    posts: list[dict] = []
    page.on("request", lambda r: posts.append(json.loads(r.post_data)) if r.url.endswith("/api/strip") and r.method == "POST" else None)
    page.goto(app_url + f"/make/strip?item={ITEM}&t=3000")
    page.wait_for_load_state("networkidle")
    while page.locator("[data-panel]").count() < 3:
        before = page.locator("[data-panel]").count()
        page.locator("#add-after").click()
        expect(page.locator("[data-panel]")).to_have_count(before + 1)
    expect(page.locator("#busy")).to_be_hidden()
    page.wait_for_load_state("networkidle")
    assert posts and len(posts[-1]["panels"]) == 3
    shot(page, "flow-strip-three-phone")
    assert page.locator("#preview").evaluate("img => img.complete && img.naturalWidth > 0")


@pytest.mark.parametrize("fmt", ["mp4", "webp", "gif"])
def test_a_clip_in_each_format(page_phone, app_url, fmt):
    page = page_phone
    page.goto(app_url + f"/make/clip?item={ITEM}&start=2000&end=5000")
    page.wait_for_load_state("networkidle")
    page.locator(f".seg label:has(input[value='{fmt}'])").click()
    page.locator("#preset").select_option("small")
    with page.expect_response(re.compile(r".*/api/clip.*"), timeout=120_000) as made:
        page.locator("#make-clip").click()
    assert made.value.status == 200
    page.locator("#result").wait_for(state="visible", timeout=120_000)
    tag = "video" if fmt == "mp4" else "img"
    page.locator(f"#result-media {tag}").first.wait_for(state="attached")
    assert page.locator("#cancel-clip").is_hidden()
    assert page.locator("#make-clip").is_enabled()
    shot(page, f"flow-clip-{fmt}-phone")


def test_cancelling_a_clip_stops_ffmpeg_and_readies_the_page(page_phone, app_url):
    page = page_phone
    page.goto(app_url + f"/make/clip?item={ITEM}&start=0&end=8000")
    page.wait_for_load_state("networkidle")
    page.locator(".seg label:has(input[value='gif'])").click()
    page.locator("#preset").select_option("full")
    page.locator("#make-clip").click()
    page.locator("#cancel-clip").wait_for(state="visible")
    until(ffmpeg_children, 6, "FFmpeg to start")
    assert page.evaluate("document.activeElement.id") == "cancel-clip", "focus moves to Cancel when the render starts"
    page.locator("#cancel-clip").click()
    until(lambda: not ffmpeg_children(), 15, "FFmpeg to stop after Cancel")
    assert page.evaluate("document.activeElement.id") == "make-clip", "focus returns to the make button when it ends"
    page.locator("#make-clip").wait_for(state="visible")
    assert page.locator("#make-clip").is_enabled()
    assert page.locator("#cancel-clip").is_hidden()
    assert page.locator("#make-progress").is_hidden()
    assert page.locator("#result").is_hidden()


# ---- sharing and the look ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("route", [f"/scene/{ITEM}?t=3000", f"/make/meme?item={ITEM}&t=3000"])
def test_sharing_shows_only_what_the_page_can_do(page_wide, app_url, route):
    page = page_wide
    page.add_init_script(INSECURE)
    page.goto(app_url + route)
    page.wait_for_load_state("networkidle")
    bar = page.locator("[data-output]").first
    assert bar.locator("[data-act='save']").is_visible()
    assert bar.locator("[data-act='copy']").is_hidden()
    assert bar.locator("[data-act='share']").is_hidden()
    assert "HTTPS" in bar.locator("[data-role='hint']").inner_text()
    assert bar.locator("[data-role='hint']").is_visible()


@pytest.mark.parametrize("route", [f"/scene/{ITEM}?t=3000", f"/make/meme?item={ITEM}&t=3000"])
def test_sharing_offers_copy_and_share_when_supported(page_wide, app_url, route):
    page = page_wide
    page.add_init_script(SECURE_WITH_CLIPBOARD_AND_SHARE)
    page.goto(app_url + route)
    page.wait_for_load_state("networkidle")
    bar = page.locator("[data-output]").first
    assert bar.locator("[data-act='copy']").is_visible()
    assert bar.locator("[data-act='share']").is_visible()
    assert bar.locator("[data-act='save']").is_visible()
    assert bar.locator("[data-role='hint']").is_hidden()


def test_theme_and_layout_persist_across_pages(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/status")
    page.locator("[data-open-appearance]:visible").first.click()
    sheet = page.locator("#appearance")
    sheet.wait_for(state="visible")
    sheet.locator("label.theme-swatch[data-theme='violet']").click()
    sheet.locator(".seg label", has_text="Dark").click()
    sheet.locator(".seg label", has_text="Panels").click()
    for route in ("/search?q=kidding", f"/scene/{ITEM}?t=3000", f"/make/meme?item={ITEM}&t=3000", "/saved", "/settings"):
        page.goto(app_url + route)
        assert page.evaluate("[document.documentElement.dataset.theme, document.documentElement.dataset.layout]") == ["violet", "panels"], route
        assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "dark"


def test_clicking_the_suggestion_runs_that_search(page_wide, app_url):
    """The demo library is too small for a real suggestion, so the page for one query is served with the notice the
    server template makes for it (the route tests cover the real template); the link and the live region are real."""
    page = page_wide
    line = ('<div class="results-head"><div class="notice notice-info" id="suggestion" data-announce>'
            '<div class="notice-body"><span>Did you mean <a href="/search?q=kidding">kidding</a>? (2 episodes and films)'
            '</span></div></div></div>')

    def serve(route):
        response = route.fetch()
        route.fulfill(response=response, body=response.text().replace('<div class="empty">', line + '<div class="empty">', 1))
    page.route(re.compile(r"/search\?q=zzzqqq"), serve)
    page.goto(app_url + "/search")
    page.locator("#q, input[type=search]").first.fill("zzzqqq")
    link = page.get_by_role("link", name="kidding")
    link.wait_for(state="visible")
    expect(page.locator("#live")).to_contain_text("Did you mean kidding?")
    shot(page, "flow-search-suggestion-wide")
    link.click()
    page.wait_for_url(re.compile(r"q=kidding"))
    wait_results(page)


def test_timing_control_saves_and_survives_a_reload(page_wide, app_url):
    page = page_wide
    page.goto(app_url + f"/scene/{ITEM}?t=3000")
    page.wait_for_load_state("networkidle")
    starts = lambda: page.locator("#cues li[data-start]").evaluate_all(  # noqa: E731
        "els => Object.fromEntries(els.map(e => [e.dataset.seq, Number(e.dataset.start)]))")
    first = starts()
    page.locator("#timing summary").click()
    state = page.locator("#timing-state")
    expect(state).to_have_text("No adjustment")
    later = page.get_by_role("button", name="100 ms later")
    try:
        later.click()
        expect(state).to_have_text("Subtitles shown 100 ms later")
        later.click()
        expect(state).to_have_text("Subtitles shown 200 ms later")
        expect(page.locator("#live")).to_have_text("Subtitles shown 200 ms later")
        page.wait_for_load_state("networkidle")
        def shifted_by_200():
            now = starts()
            common = [k for k in first if k in now]
            return bool(common) and all(now[k] - first[k] == 200 for k in common)
        assert shifted_by_200()
        page.reload()
        page.locator("#timing summary").click()
        expect(page.locator("#timing-state")).to_have_text("Subtitles shown 200 ms later")
        assert shifted_by_200()
        shot(page, "flow-scene-timing-wide")
    finally:
        page.get_by_role("button", name="Reset").click()
        expect(page.locator("#timing-state")).to_have_text("No adjustment")


def test_timing_control_shows_the_error_and_keeps_the_saved_value(page_wide, app_url):
    page = page_wide
    page.goto(app_url + f"/scene/{ITEM}?t=3000")
    page.wait_for_load_state("networkidle")
    page.route("**/api/items/*/offset", lambda route: route.fulfill(
        status=422, content_type="application/json", body=json.dumps({"error": "That timing change is not allowed.", "field": "sub_offset_ms"})))
    page.locator("#timing summary").click()
    page.get_by_role("button", name="1 s later").click()
    expect(page.locator("#timing-error")).to_have_text("That timing change is not allowed.")
    expect(page.locator("#timing-state")).to_have_text("No adjustment")
    expect(page.get_by_role("button", name="1 s later")).to_be_enabled()
    assert page.guard.problems == ["console error: Failed to load resource: the server responded with a status of 422 (Unprocessable Entity)"]
    page.guard.problems.clear()       # the browser logs the refused save; that is the point of this test


def test_strip_frame_buttons_step_one_real_frame(page_wide, app_url):
    page = page_wide
    page.route("**/api/items/*/media", lambda route: route.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({"item_id": ITEM, "fps": 10.0, "frame_ms": 100.0, "duration_ms": 20000})))
    page.goto(app_url + f"/make/strip?item={ITEM}&t=3000")
    page.wait_for_load_state("networkidle")
    panel = page.locator("[data-panel]").first
    field = panel.locator("[data-pt]")
    start = int(field.input_value())
    panel.get_by_role("button", name="+1 frame").click()
    assert int(field.input_value()) == start + 100
    panel.get_by_role("button", name="-1 frame").click()
    panel.get_by_role("button", name="-1 frame").click()
    assert int(field.input_value()) == start - 100
    panel.get_by_role("button", name="+1 s").click()
    assert int(field.input_value()) == start + 900
