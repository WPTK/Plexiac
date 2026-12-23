"""The Saved pages in a real browser: the counts from the design rules, the grid, Show more, the Remove sheet, the send
row and the round trip through the editor. Waits are on something the page shows or does, never on the clock."""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from plexiac import demo

from . import reach
from .conftest import PHONE, WIDE, serve, wait_for_items
from .pages_saved import base_of, clear, make, seed
from .test_editor_browser import BANNED, open_editor, wait_for_picture
from .test_editor_send_browser import NOT_SECURE, RECORDERS

pytestmark = pytest.mark.browser


@pytest.fixture(scope="module")
def saved_app_url(tmp_path_factory):
    """A server of its own: these tests empty and refill the saved store."""
    data = tmp_path_factory.mktemp("saved-demo") / "data"
    demo.build(data, episodes=1, limit=2, seconds=5)
    with serve(data) as url:
        yield url


def start(page, base: str, **kwargs) -> dict:
    page.goto(base + "/", wait_until="domcontentloaded")
    made = seed(page, **kwargs)
    return made


def forgive(page, marker: str) -> None:
    """Drop the console errors about a resource whose address contains `marker` (the loads this test failed on purpose),
    one problem for each such resource. Every other problem the page raised stays and fails the test."""
    for text, url in list(page.guard._sources):
        if marker in url and text in page.guard.problems:
            page.guard.problems.remove(text)


def words(page, selector: str) -> str:
    return page.evaluate("""(sel) => [...document.querySelectorAll(sel)]
      .filter((el) => el.getClientRects().length && !el.closest('[hidden]'))
      .map((el) => el.innerText.trim()).filter(Boolean).join(' ')""", selector)


# --- the counts -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", [PHONE, WIDE], ids=["phone", "wide"])
def test_the_grid_holds_the_counts(browser, saved_app_url, size):
    context = browser.new_context(viewport=size, has_touch=size is PHONE, is_mobile=size is PHONE, color_scheme="light")
    page = context.new_page()
    try:
        start(page, saved_app_url)
        page.locator("#wall .hit img").first.wait_for()
        assert page.locator(".btn.main:visible").count() == 0
        text = words(page, ".bar a, .bar h1, .kind, .more a")
        assert len(text.split()) <= 15, text
        assert not BANNED.search(text), text
        cells = page.locator("#wall .hit")
        assert cells.count() == 5
        boxes = [c.bounding_box() for c in cells.all()]
        columns = len({round(b["x"]) for b in boxes})
        assert columns == (2 if size is PHONE else 4), (columns, boxes)
        assert len({(round(b["width"]), round(b["height"])) for b in boxes}) == 1, "one cell shape"
        assert page.locator("#wall .hit .go").count() == 5 and page.locator("#wall .hit p, #wall .hit span:not(.pic):not(.fit):not(.kind)").count() == 0, "no text under a thumbnail"
        for img in page.locator("#wall .hit img").all():
            assert img.get_attribute("alt"), "every thumbnail is named"
            assert img.get_attribute("loading") == "lazy" and img.get_attribute("width") == "320"
        if size is PHONE:
            for el in page.locator(".bar .icon, .hit .go").all():
                box = el.bounding_box()
                assert box["height"] >= 44 and box["width"] >= 44, box
    finally:
        context.close()


def test_the_cell_box_is_reserved_before_the_picture_arrives(page_phone, saved_app_url):
    page = page_phone
    held: list = []
    page.goto(saved_app_url + "/", wait_until="domcontentloaded")
    seed(page)
    released = {"yes": False}

    def hold(route):
        if released["yes"]:
            route.continue_()                       # a picture the browser asked for late goes straight through
        else:
            held.append(route)

    page.route("**/api/saved/*/thumb", hold)
    with page.expect_request(re.compile(r"/api/saved/\d+/thumb")):      # the browser fetches lazy pictures after the page is drawn
        page.reload(wait_until="domcontentloaded")
    page.locator("#wall .hit").first.wait_for()
    wait_for_items(page, held)
    assert held, "the thumbnails are being held"
    cells = page.locator("#wall .hit .pic")
    blocked = [c.bounding_box()["height"] for c in cells.all()]
    assert all(h > 100 for h in blocked), blocked
    released["yes"] = True
    for route in held:
        route.continue_()
    page.unroute("**/api/saved/*/thumb")
    page.wait_for_function("() => [...document.querySelectorAll('#wall .hit .pic img')].every((i) => i.complete && i.naturalWidth > 0)")
    loaded = [c.bounding_box()["height"] for c in cells.all()]
    assert len(loaded) == len(blocked) and all(abs(a - b) <= 1 for a, b in zip(blocked, loaded, strict=True)), (blocked, loaded)


def test_a_moving_piece_carries_the_gif_mark_and_nothing_else_does(page_phone, saved_app_url):
    page = page_phone
    made = start(page, saved_app_url)
    marks = page.locator("#wall .kind")
    assert marks.all_inner_texts() == ["GIF"]
    assert page.locator(f"a[href$='/saved/{made['gif']}'] .kind").count() == 1


def test_the_empty_page_is_one_sentence_and_one_way_on(page_phone, saved_app_url):
    page = page_phone
    page.goto(saved_app_url + "/", wait_until="domcontentloaded")
    clear(page)
    page.goto(saved_app_url + "/saved")
    expect(page.locator(".empty .none")).to_have_text("Nothing saved yet.")
    assert words(page, "main").split() == ["Nothing", "saved", "yet.", "Search"]
    assert page.locator("main a, main button").count() == 1


# --- Show more --------------------------------------------------------------------------------------------------------

def test_show_more_appends_in_place_and_moves_focus_to_the_first_new_cell(page_wide, saved_app_url):
    page = page_wide
    page.goto(saved_app_url + "/", wait_until="domcontentloaded")
    clear(page)
    ids = [make(page, title=f"P{i}", caption=f"C{i}") for i in range(40)]
    page.goto(saved_app_url + "/saved")
    assert page.locator("#wall .hit").count() == 36
    page.evaluate("window.__same = true")
    page.locator("#more").click()
    page.wait_for_function("() => document.querySelectorAll('#wall .hit').length === 40")
    assert page.evaluate("window.__same") is True, "the page did not reload"
    assert page.locator("#more").count() == 0
    focused = page.evaluate("document.activeElement.getAttribute('href')")
    assert focused == f"/saved/{ids[3]}", focused           # the 37th newest
    assert page.url == saved_app_url + "/saved?page=2"     # replaced, not pushed


def test_a_second_show_more_adds_the_rest_once_each_and_a_failed_fetch_keeps_the_link(page_wide, saved_app_url):
    page = page_wide
    page.goto(saved_app_url + "/", wait_until="domcontentloaded")
    clear(page)
    ids = [make(page, title=f"P{i}", caption=f"C{i}") for i in range(80)]
    page.goto(saved_app_url + "/saved")
    page.route("**/saved?before=*", lambda route: route.abort())
    page.locator("#more").click()
    expect(page.locator("#more-error")).to_be_visible()
    assert page.locator("#wall .hit").count() == 36 and page.locator("#more").count() == 1, "the real link is still there"
    page.unroute("**/saved?before=*")
    page.locator("#more").click()
    page.wait_for_function("() => document.querySelectorAll('#wall .hit').length === 72")
    expect(page.locator("#more-error")).to_be_hidden()
    page.locator("#more").click()
    page.wait_for_function("() => document.querySelectorAll('#wall .hit').length === 80")
    hrefs = page.eval_on_selector_all("#wall .hit a", "els => els.map(e => e.getAttribute('href'))")
    assert hrefs == [f"/saved/{i}" for i in reversed(ids)], "newest first, every piece once"
    assert page.locator("#more").count() == 0
    forgive(page, "/saved?before=")


def test_show_more_works_without_script(browser, saved_app_url):
    context = browser.new_context(viewport=WIDE, java_script_enabled=False)
    page = context.new_page()
    try:
        page.goto(saved_app_url + "/", wait_until="domcontentloaded")
        clear(page)
        for i in range(40):
            make(page, title=f"P{i}", caption=f"C{i}")
        page.goto(saved_app_url + "/saved")
        assert page.locator("#wall .hit").count() == 36
        page.locator("#more").click()
        page.wait_for_url(re.compile(r"/saved\?before=\d+$"))
        assert page.locator("#wall .hit").count() == 4 and page.locator("#more").count() == 0
    finally:
        context.close()


# --- one piece ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", [PHONE, WIDE], ids=["phone", "wide"])
def test_the_piece_page_holds_the_counts(browser, saved_app_url, size):
    context = browser.new_context(viewport=size, has_touch=size is PHONE, is_mobile=size is PHONE, color_scheme="light")
    page = context.new_page()
    try:
        made = start(page, saved_app_url)
        page.goto(f"{saved_app_url}/saved/{made['picture']}")
        page.locator(".piece img").wait_for()
        assert page.locator(".btn.main:visible").count() == 1, "one filled button per screen"
        choices = page.locator(".piece .btn:visible")
        assert choices.count() <= 5, choices.all_inner_texts()
        text = words(page, ".bar a, .bar h1, .piece .btn, .piece .hint, .piece .err")
        assert not BANNED.search(text), text
        for label in choices.all_inner_texts():
            assert len(label.split()) <= 3 and not label.endswith(".") and label[0].isupper(), label
        assert page.locator("button:disabled").count() == 0
        picture = page.locator(".piece img")
        assert picture.get_attribute("alt") == "Caption 0"
        assert re.fullmatch(r".+ · (S\d+ E\d+|\d{4})", page.locator(".piece .where").inner_text())   # the title line
        if size is PHONE:
            for el in choices.all() + page.locator(".bar .icon").all():
                box = el.bounding_box()
                assert box["height"] >= 44 and box["width"] >= 44, (el.inner_text(), box)
            assert page.locator(".stage").bounding_box()["height"] <= PHONE["height"] * 0.36
    finally:
        context.close()


def test_the_send_row_hands_the_saved_file_to_share_and_copy(page_wide, saved_app_url):
    page = page_wide
    page.add_init_script(RECORDERS)
    made = start(page, saved_app_url)
    page.goto(f"{saved_app_url}/saved/{made['picture']}")
    share = page.locator("[data-act=share]")
    expect(share).to_be_visible()
    assert "main" in share.get_attribute("class").split()
    share.click()
    page.wait_for_function("() => window.__shared.length === 1")
    shared = page.evaluate("window.__shared[0]")
    assert shared["type"] == "image/png" and shared["size"] > 100 and shared["name"].endswith(".png")
    page.locator("[data-act=copy]").click()
    page.wait_for_function("() => window.__copied.length === 1")
    assert page.evaluate("window.__copied[0].type") == "image/png"
    with page.expect_download() as download:
        page.locator("[data-act=save]").click()
    assert download.value.suggested_filename.endswith(".png")
    assert page.locator("[data-hold]").count() == 0


def test_on_a_plain_address_save_is_the_filled_button_with_the_hold_line(page_phone, saved_app_url):
    page = page_phone
    page.add_init_script(NOT_SECURE)
    made = start(page, saved_app_url)
    page.goto(f"{saved_app_url}/saved/{made['picture']}")
    expect(page.locator("[data-act=share]")).to_be_hidden()
    expect(page.locator("[data-act=copy]")).to_be_hidden()
    save = page.locator("[data-act=save]")
    assert "main" in save.get_attribute("class").split()
    expect(page.locator("[data-hold]")).to_have_text("Press and hold the picture to share or copy it.")
    assert page.locator(".btn.main:visible").count() == 1


def test_a_gif_is_an_img_of_the_saved_file(page_phone, saved_app_url):
    page = page_phone
    made = start(page, saved_app_url)
    page.goto(f"{saved_app_url}/saved/{made['gif']}")
    img = page.locator(".piece img")
    expect(img).to_have_attribute("src", re.compile(r"/api/saved/\d+/file$"))
    assert page.evaluate("document.querySelector('.piece img').naturalWidth") == 640
    assert "GIF" in page.locator("#remove-q").inner_text()


# --- Remove -------------------------------------------------------------------------------------------------------------

def test_remove_asks_once_in_a_sheet_and_focus_returns_on_cancel(page_phone, saved_app_url):
    page = page_phone
    made = start(page, saved_app_url)
    page.goto(f"{saved_app_url}/saved/{made['picture']}")
    opener = page.locator("a[data-open-sheet=remove]")
    opener.click()
    sheet = page.locator("#remove")
    expect(sheet).to_be_visible()
    assert page.url.endswith(f"/saved/{made['picture']}"), "script keeps the page and does not go to ?confirm=1"
    assert sheet.locator("h2").inner_text() == "Remove this meme?"
    assert sheet.locator("button:visible").all_inner_texts() == ["Cancel", "Remove"]
    assert page.evaluate("document.activeElement.closest('dialog')?.id") == "remove", "focus is inside the sheet"
    page.keyboard.press("Escape")
    expect(sheet).to_be_hidden()
    expect(opener).to_be_focused()                       # focus returns to the opener
    opener.click()
    sheet.get_by_role("button", name="Cancel").click()
    expect(sheet).to_be_hidden()
    assert page.request.get(f"{saved_app_url}/api/saved/{made['picture']}").status == 200


def test_removing_goes_back_to_saved_says_removed_and_the_piece_is_gone(page_phone, saved_app_url):
    page = page_phone
    made = start(page, saved_app_url)
    page.goto(f"{saved_app_url}/saved/{made['picture']}")
    page.locator("a[data-open-sheet=remove]").click()
    page.locator("#remove").get_by_role("button", name="Remove").click()
    page.wait_for_url(re.compile(r"/saved$"))
    expect(page.locator("#live")).to_have_text("Removed")
    expect(page.locator(".note")).to_have_text("Removed")           # the same word, seen as well as heard
    assert not reach.seen(page, ["#wall .hit a.go"]), "the first piece is still on screen and on top"
    assert page.url == saved_app_url + "/saved", "?deleted= is gone from the address"
    assert page.locator(".notice:visible, [role=alert]:visible").count() == 0, "no banner"
    assert page.locator(f"a[href$='/saved/{made['picture']}']").count() == 0
    assert page.locator("#wall .hit").count() == 4
    gone = page.request.get(f"{saved_app_url}/saved/{made['picture']}")
    assert gone.status == 404


def test_removed_is_not_said_again_when_the_page_comes_back_from_the_cache(page_phone, saved_app_url):
    page = page_phone
    made = start(page, saved_app_url)
    page.goto(f"{saved_app_url}/saved/{made['picture']}")
    page.locator("a[data-open-sheet=remove]").click()
    page.locator("#remove").get_by_role("button", name="Remove").click()
    page.wait_for_url(re.compile(r"/saved$"))
    expect(page.locator(".note")).to_have_text("Removed")
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: false }))")
    expect(page.locator(".note")).to_have_text("Removed")
    # a restored page keeps its old elements; the test browser has no back-forward cache, so the event is sent by hand
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))")
    expect(page.locator(".note")).to_have_count(0)


def test_the_remove_page_works_without_script(browser, saved_app_url):
    context = browser.new_context(viewport=PHONE, java_script_enabled=False)
    page = context.new_page()
    try:
        page.goto(saved_app_url + "/", wait_until="domcontentloaded")
        made = seed_without_script(page)
        page.goto(f"{saved_app_url}/saved/{made}")
        page.get_by_role("link", name="Remove").click()
        page.wait_for_url(re.compile(r"\?confirm=1$"))
        expect(page.locator("h2")).to_have_text("Remove this meme?")
        page.get_by_role("button", name="Remove").click()
        page.wait_for_url(re.compile(r"/saved\?deleted=1$"))
        assert page.locator(f"a[href$='/saved/{made}']").count() == 0
    finally:
        context.close()


def seed_without_script(page) -> int:
    return make(page, title="No script", caption="Plain")


# --- the round trip ---------------------------------------------------------------------------------------------------

def test_make_in_the_editor_find_it_open_it_edit_it_and_remove_it(page_wide, saved_app_url):
    page = page_wide
    page.goto(saved_app_url + "/", wait_until="domcontentloaded")
    clear(page)
    open_editor(page, saved_app_url, t=2500, item=1)
    page.locator("#caption").fill("round trip words")
    page.locator("[data-open-sheet=options]").click()
    page.locator("[data-opt=position] [data-value=top]").click()
    page.keyboard.press("Escape")
    wait_for_picture(page)
    page.wait_for_function("() => document.getElementById('pic').alt.includes('round trip words')")
    with page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST") as saved, page.expect_download():
        page.locator("[data-act=save]").click()
    piece = saved.value.json()["id"]
    page.goto(f"{saved_app_url}/saved")
    cell = page.locator(f"a[href$='/saved/{piece}']")
    expect(cell).to_have_count(1)
    expect(cell.locator("img")).to_have_attribute("alt", "round trip words")
    cell.click()
    expect(page.locator(".piece img")).to_have_attribute("alt", "round trip words")
    page.get_by_role("link", name="Edit").click()
    page.locator("#script button").first.wait_for()
    assert page.locator("#caption").input_value() == "round trip words"
    assert page.locator("#clock").inner_text() == "0:02.5"
    page.locator("[data-open-sheet=options]").click()
    assert page.locator("[data-opt=position] [data-value=top]").get_attribute("aria-pressed") == "true"
    page.keyboard.press("Escape")
    page.goto(f"{saved_app_url}/saved/{piece}")
    page.locator("a[data-open-sheet=remove]").click()
    page.locator("#remove").get_by_role("button", name="Remove").click()
    page.wait_for_url(re.compile(r"/saved$"))
    assert page.locator(f"a[href$='/saved/{piece}']").count() == 0
    assert page.request.get(f"{saved_app_url}/api/saved/{piece}").status == 404


def test_a_piece_whose_title_is_gone_has_no_edit(page_phone, saved_app_url):
    page = page_phone
    page.goto(saved_app_url + "/", wait_until="domcontentloaded")
    clear(page)
    piece = make(page, item=None, title="Orphan", caption="")
    page.goto(f"{saved_app_url}/saved/{piece}")
    page.locator(".piece img").wait_for()
    assert page.get_by_role("link", name="Edit").count() == 0
    assert page.locator(".piece .where").inner_text() == "Orphan"
    assert base_of(page) == saved_app_url


@pytest.mark.parametrize("size", [PHONE, WIDE], ids=["phone", "wide"])
def test_a_wide_meme_is_whole_inside_its_tile(browser, saved_app_url, size):
    """The drawn picture lies inside the tile and keeps the shape of the piece, so no caption is cut off at the sides."""
    import io
    import json

    from PIL import Image

    context = browser.new_context(viewport=size, has_touch=size is PHONE, is_mobile=size is PHONE)
    page = context.new_page()
    try:
        start(page, saved_app_url)
        out = io.BytesIO()
        Image.new("RGB", (800, 200), "#cc3333").save(out, "PNG")          # 4:1, much wider than the 16:9 tile
        r = page.request.post(f"{saved_app_url}/api/saved", multipart={
            "kind": "meme", "title": "Wide", "params": json.dumps({"t": 1, "caption": "a long caption"}),
            "file": {"name": "w.png", "mimeType": "image/png", "buffer": out.getvalue()}})
        assert r.status == 201, r.text()
        piece = r.json()["id"]
        page.goto(f"{saved_app_url}/saved", wait_until="domcontentloaded")
        img = page.locator(f"#wall a[href$='/saved/{piece}'] img")
        img.wait_for()
        page.wait_for_function("(el) => el.complete && el.naturalWidth > 1", arg=img.element_handle())
        drawn = img.evaluate("""(el) => {
          const tile = el.closest('.pic').getBoundingClientRect(), box = el.getBoundingClientRect();
          const fit = getComputedStyle(el).objectFit, nw = el.naturalWidth, nh = el.naturalHeight;
          const scale = fit === 'cover' ? Math.max(box.width / nw, box.height / nh) : Math.min(box.width / nw, box.height / nh);
          const w = nw * scale, h = nh * scale;
          return { left: box.left + (box.width - w) / 2, top: box.top + (box.height - h) / 2, w, h, nw, nh,
                   tile: { left: tile.left, top: tile.top, right: tile.right, bottom: tile.bottom } };
        }""")
        t = drawn["tile"]
        assert drawn["left"] >= t["left"] - 1 and drawn["left"] + drawn["w"] <= t["right"] + 1, drawn
        assert drawn["top"] >= t["top"] - 1 and drawn["top"] + drawn["h"] <= t["bottom"] + 1, drawn
        assert abs(drawn["w"] / drawn["h"] - 4) < 0.1, "the piece keeps its shape"
        cells = [c.bounding_box() for c in page.locator("#wall .hit").all()]
        assert len({(round(b["width"]), round(b["height"])) for b in cells}) == 1, "the tiles stay equal"
    finally:
        context.close()


@pytest.mark.parametrize("shape", [(956, 400), (640, 480)], ids=["wide-2.39", "tall-4-3"])
def test_the_gif_mark_sits_on_the_picture_whatever_its_shape(browser, saved_app_url, shape):
    """The mark is drawn on the picture, not on the bar of the tile that a wider or taller piece leaves round it."""
    import io
    import json

    from PIL import Image

    context = browser.new_context(viewport=WIDE, device_scale_factor=1)
    page = context.new_page()
    try:
        start(page, saved_app_url)
        out = io.BytesIO()
        frames = [Image.new("P", shape, c) for c in (1, 2)]
        frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], duration=200, loop=0)
        r = page.request.post(f"{saved_app_url}/api/saved", multipart={
            "kind": "clip", "title": "Shaped", "params": json.dumps({"t": 1, "caption": "shaped"}),
            "file": {"name": "s.gif", "mimeType": "image/gif", "buffer": out.getvalue()}})
        assert r.status == 201, r.text()
        piece = r.json()["id"]
        page.goto(f"{saved_app_url}/saved", wait_until="domcontentloaded")
        img = page.locator(f"#wall a[href$='/saved/{piece}'] img")
        img.wait_for()
        page.wait_for_function("(el) => el.complete && el.naturalWidth > 1", arg=img.element_handle())
        seen = page.evaluate("""(id) => {
          const a = document.querySelector(`#wall a[href$='/saved/${id}']`);
          const el = a.querySelector('img'), box = el.getBoundingClientRect(), k = a.querySelector('.kind').getBoundingClientRect();
          const t = a.querySelector('.pic').getBoundingClientRect();
          const scale = Math.min(box.width / el.naturalWidth, box.height / el.naturalHeight);      // object-fit: contain
          const w = el.naturalWidth * scale, h = el.naturalHeight * scale;
          const left = box.left + (box.width - w) / 2, top = box.top + (box.height - h) / 2;       // where the picture is drawn
          return { mark: [k.left, k.top, k.right, k.bottom], picture: [left, top, left + w, top + h], tile: [t.left, t.top, t.right, t.bottom] };
        }""", piece)
        m, p = seen["mark"], seen["picture"]
        assert m[0] >= p[0] - 1 and m[1] >= p[1] - 1 and m[2] <= p[2] + 1 and m[3] <= p[3] + 1, seen
        t = seen["tile"]
        assert abs((t[2] - t[0]) / (t[3] - t[1]) - 16 / 9) < 0.02, "the tile keeps its shape"
    finally:
        context.close()


def test_back_to_saved_returns_to_the_same_scroll(page_wide, saved_app_url):
    """The page is complete at load (every loaded page is drawn in one answer), so the browser's own scroll restoration
    applies. Measured, not built: if this fails, Saved needs its own scroll memory."""
    page = page_wide
    page.goto(saved_app_url + "/", wait_until="domcontentloaded")
    clear(page)
    for i in range(80):
        make(page, title=f"P{i}", caption=f"C{i}")
    page.goto(saved_app_url + "/saved")
    page.locator("#more").click()
    page.wait_for_function("() => document.querySelectorAll('#wall .hit').length === 72")
    page.evaluate("window.scrollTo(0, 1800)")
    page.wait_for_function("() => Math.round(scrollY) === 1800")
    target = page.evaluate("""() => { const a = [...document.querySelectorAll('#wall .hit a')]
        .find((x) => { const b = x.getBoundingClientRect(); return b.top > 100 && b.bottom < innerHeight - 100; });
        return a.getAttribute('href'); }""")
    with page.expect_navigation():
        page.locator(f"#wall a[href='{target}']").first.click()
    page.go_back()
    page.wait_for_function("() => document.querySelectorAll('#wall .hit').length === 72")
    page.wait_for_function("() => document.readyState === 'complete'")
    after = page.evaluate("Math.round(scrollY)")
    assert abs(after - 1800) <= 4, f"scroll came back to {after}, not 1800"


def test_the_back_arrow_of_a_piece_returns_to_saved_as_it_was(page_phone, saved_app_url):
    """The arrow in the bar goes back one step, as the browser's Back does: the loads "Show more" added and the place in
    the list are still there. A piece opened from anywhere else keeps the plain link to Saved."""
    page = page_phone
    page.goto(saved_app_url + "/", wait_until="domcontentloaded")
    clear(page)
    ids = [make(page, title=f"P{i}", caption=f"C{i}") for i in range(40)]
    page.goto(saved_app_url + "/saved")
    page.locator("#more").click()
    page.wait_for_function("() => document.querySelectorAll('#wall .hit').length === 40")
    last = page.locator(f"#wall a[href$='/saved/{ids[0]}']")          # the oldest piece is in the second load
    last.scroll_into_view_if_needed()
    before = page.evaluate("Math.round(scrollY)")
    assert before > 0
    with page.expect_navigation():
        last.click()
    page.locator("a[aria-label=Back]").click()
    page.wait_for_function("() => location.pathname.endsWith('/saved')")
    page.wait_for_function("() => document.readyState === 'complete' && document.querySelectorAll('#wall .hit').length === 40")
    page.wait_for_function("(y) => Math.abs(scrollY - y) <= 4", arg=before)
    # opened by its address, with nothing of Saved behind it: the arrow is the link to Saved
    page.goto(saved_app_url + "/")
    page.goto(f"{saved_app_url}/saved/{ids[-1]}")
    page.locator("a[aria-label=Back]").click()
    page.wait_for_url(saved_app_url + "/saved")
