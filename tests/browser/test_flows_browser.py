"""The browser pass: eleven user flows, each run at phone and at wide size on the generated demo media.

Each test is one flow. It records named checks (`flow.check`) and pictures (`flow.shot`) and the result goes to the
folder given by `--flow-report` (default: a temporary folder). `python scripts/flow_report.py <folder>` turns that folder
into one Markdown report. The flows are listed in `flow_catalog.py`; the report names any flow that has no result.

A check that is false does not stop the flow, so one run reports every failure it finds. A wait is always on the page
(an address, a response, an element), never a fixed pause: the browser jobs run test files side by side.
"""
from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import expect

from plexiac import demo

from .conftest import PHONE, WIDE, engine_name, serve
from .flow_catalog import FLOWS, SIZES
from .flow_support import record
from .pages_saved import clear, make
from .search_support import blobs_shown, wait_wall
from .test_axe_browser import BLOCKING, OPTIONS
from .test_editor_browser import address_t, clock_text, open_editor, wait_for_picture
from .test_editor_gif_browser import MADE, open_gif
from .test_editor_send_browser import RECORDERS
from .test_editor_strip_browser import frames, open_strip, wait_for_strip

QUERY = "are you kidding"
AXE = Axe()
SIZE_OF = {"phone": PHONE, "wide": WIDE}


def test_every_flow_in_the_catalogue_has_a_test():
    names = {i.replace("-", "_") for i, _ in FLOWS}
    here = {n.removeprefix("test_flow_") for n in globals() if n.startswith("test_flow_")}
    assert names == here, f"flows without a test or tests without a flow: {sorted(names ^ here)}"


# ---- fixtures -------------------------------------------------------------------------------------------------------

@pytest.fixture(scope="session")
def flow_dir(request, tmp_path_factory) -> Path:
    given = request.config.getoption("--flow-report")
    return Path(given) if given else tmp_path_factory.mktemp("flow-report")


@pytest.fixture(scope="session")
def flows_url(tmp_path_factory) -> Iterator[str]:
    """One demo server for the flows that do not need a special state. Every flow makes the pieces it needs."""
    data = tmp_path_factory.mktemp("flows-demo") / "data"
    demo.build(data, episodes=2, limit=6, seconds=8)
    with serve(data) as url:
        yield url


@pytest.fixture(scope="session")
def waiting_flows_url(tmp_path_factory) -> Iterator[str]:
    """A server with two titles still waiting to be read, so Status offers Pause."""
    data = tmp_path_factory.mktemp("flows-waiting") / "data"
    demo.build(data, episodes=1, limit=3, seconds=5)

    def wait(app) -> None:
        original = app.router.lifespan_context

        @contextlib.asynccontextmanager
        async def lifespan(a):
            async with original(a):
                a.state.con.execute("UPDATE item SET sub_state = 'pending' WHERE id IN (SELECT id FROM item LIMIT 2)")
                a.state.con.commit()
                yield
        app.router.lifespan_context = lifespan

    with serve(data, prepare=wait) as url:
        yield url


@pytest.fixture
def fpage(request, size):
    """The page of this size: the same fixtures every other browser test uses, so the console guard applies."""
    page = request.getfixturevalue("page_phone" if size == "phone" else "page_wide")
    page.set_default_timeout(30_000)   # a flow cuts real frames from the demo files, and other test files run beside it
    return page


def run(flow_id, size, flow_dir, page):
    return record(flow_id, size, flow_dir, page=page, engine=engine_name())


def search(page, text: str) -> None:
    """Type in the search box on the start page and press Enter; return once the wall of that answer is on screen."""
    page.locator("#q").fill(text)
    with page.expect_response(lambda r: "/search?" in r.url and "prefix=1" not in r.url and r.request.method == "GET"):
        page.keyboard.press("Enter")
    page.wait_for_function("(t) => new URL(location.href).searchParams.get('q') === t", arg=text)
    wait_wall(page)


def text_of(page, selector: str) -> str:
    return page.locator(selector).first.inner_text().strip()


# ---- 1 first run -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_flow_first_run_setup(fpage, flows_url, flow_dir, size):
    page = fpage
    with run("first-run-setup", size, flow_dir, page) as flow:
        page.goto(flows_url + "/setup/connect")
        flow.check("one heading and one main button", page.locator("main h1").count() == 1 and page.locator(".btn.main").count() == 1)
        flow.check("the step is counted", re.fullmatch(r"\d of 5", text_of(page, ".bar .t")) is not None, text_of(page, ".bar .t"))
        flow.shot(page, "connect")
        page.get_by_text("Connect by address").first.click()
        expect(page.locator("input[name=url]")).to_be_visible()
        for label, address in (("an address of the wrong kind", "ftp://demo.invalid"), ("an address nobody answers", "http://127.0.0.1:1")):
            page.locator("input[name=url]").fill(address)
            page.locator("input[name=token]").fill("demo-token")
            with page.expect_response(lambda r: r.url.endswith("/setup/connect/manual") and r.request.method == "POST", timeout=30_000):
                page.locator("main details button[type=submit]").click()
            problem = page.locator("main .problem").first
            expect(problem).to_be_visible()
            flow.check(f"{label} is answered with a problem line", problem.inner_text().strip() != "", problem.inner_text())
            flow.check(f"{label} shows no stack trace", "Traceback" not in page.content())
            flow.shot(page, "problem-" + ("typed" if "wrong kind" in label else "unreachable"))
        for path in ("/setup/server", "/setup/libraries", "/setup/files", "/setup/start"):
            page.goto(flows_url + path)
            flow.check(f"{path} opens a step", "/setup/" in page.url and page.locator("main h1").count() == 1, page.url)


# ---- 2 search --------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_flow_search_and_filter(fpage, flows_url, flow_dir, size):
    page = fpage
    with run("search-and-filter", size, flow_dir, page) as flow:
        page.goto(flows_url + "/")
        flow.shot(page, "start")
        search(page, QUERY)
        blobs_shown(page)
        hits = page.locator("#wall .hit").count()
        flow.check("a search finds lines", hits > 0, str(hits))
        flow.check("the answer is in the address", parse_qs(urlsplit(page.url).query).get("q") == [QUERY], page.url)
        flow.shot(page, "results")
        page.locator("#filter-open").click()
        sheet = page.locator("#filter-sheet")
        expect(sheet).to_be_visible()
        sheet.locator("label", has_text="Shows").click()
        shown = int(re.search(r"Show ([\d,]+)", sheet.locator("[data-show]").inner_text()).group(1).replace(",", ""))
        flow.check("the main button counts what the choice finds", shown > 0, sheet.locator("[data-show]").inner_text())
        flow.shot(page, "filter")
        sheet.locator("[data-show]").click()
        page.wait_for_function("() => new URL(location.href).searchParams.get('f.kind') === 'episode'")
        wait_wall(page)
        flow.check("the filter is in the address and the wall remains", page.locator("#wall .hit").count() > 0)
        flow.shot(page, "filtered")
        page.locator("#filter-open").click()
        expect(sheet).to_be_visible()
        sheet.get_by_role("link", name="Clear").click()
        expect(sheet.locator("input[name='f.kind'][value='']")).to_be_checked()
        sheet.locator("[data-show]").click()
        page.wait_for_function("() => !new URL(location.href).searchParams.has('f.kind')")
        wait_wall(page)
        flow.check("Clear removes the filter", "f.kind" not in page.url, page.url)
        page.goto(flows_url + "/search?q=kiding")
        wait_wall(page)
        flow.check("a typo is corrected and says so", page.locator(".aside").first.inner_text().startswith("Results for “kidding”"),
                   text_of(page, ".aside"))
        flow.shot(page, "typo")
        page.goto(flows_url + "/search?q=flurbington")
        expect(page.locator(".none")).to_have_text("Nothing for “flurbington”")
        flow.shot(page, "nothing")
        page.goto(flows_url + "/")
        search(page, QUERY)
        page.locator("#wall .hit a.go").first.click()
        page.wait_for_url(re.compile(r"/edit/"))
        page.go_back()
        page.wait_for_function("(t) => new URL(location.href).searchParams.get('q') === t", arg=QUERY)
        wait_wall(page)
        flow.check("back from a result returns to the same search", page.locator("#q").input_value() == QUERY and page.locator("#wall .hit").count() > 0)
        flow.shot(page, "back")


# ---- 3 meme ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_flow_meme_editor(fpage, flows_url, flow_dir, size):
    page = fpage
    with run("meme-editor", size, flow_dir, page) as flow:
        open_editor(page, flows_url, t=1800, item=1)
        flow.check("the caption starts as the line being said", page.locator("#caption").input_value() != "")
        flow.shot(page, "editor")
        start = address_t(page)
        page.locator("#scrubber").focus()
        page.keyboard.press("ArrowRight")
        page.wait_for_function("(t) => Number(new URL(location.href).searchParams.get('t')) !== t", arg=start)
        flow.check("the arrow key moves the moment", address_t(page) > start, str(address_t(page)))
        moved = address_t(page)
        page.locator("[data-step='-1']").click()
        page.wait_for_function("(t) => Number(new URL(location.href).searchParams.get('t')) < t", arg=moved)
        flow.check("one step back moves the moment back", address_t(page) < moved)
        other = page.locator("#script button:not(.cur)[data-seq]").nth(3)
        line = other.locator("span").inner_text()
        other.click()
        expect(page.locator("#caption")).to_have_value(re.compile(re.escape(re.sub(r"^-\s*", "", line).split("\n")[0][:12])))
        flow.check("tapping a line fills the caption", True)
        page.locator("#caption").fill("Demo caption")
        page.wait_for_function("() => document.getElementById('pic').alt.includes('Demo caption')")
        wait_for_picture(page)
        flow.check("the clock reads a time", re.fullmatch(r"\d+:\d\d\.\d", clock_text(page)) is not None, clock_text(page))
        flow.shot(page, "edited")
        with page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST") as saved, page.expect_download() as download:
            page.locator("[data-act=save]").click()
        flow.check("Save keeps the piece", saved.value.status in (200, 201), str(saved.value.status))
        flow.check("Save hands over a picture file", download.value.suggested_filename.endswith(".jpg"), download.value.suggested_filename)
        piece = saved.value.json()["id"]
        page.goto(f"{flows_url}/saved/{piece}")
        expect(page.locator(".piece img")).to_have_attribute("alt", "Demo caption")
        flow.check("the saved page shows the caption", True)
        flow.shot(page, "saved-piece")


# ---- 4 copy and share ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_flow_copy_and_share(fpage, flows_url, flow_dir, size, browser):
    page = fpage
    with run("copy-and-share", size, flow_dir, page) as flow:
        page.add_init_script(RECORDERS)
        open_editor(page, flows_url, t=1800, item=1)
        share = page.locator("[data-act=share]")
        expect(share).to_be_visible()
        copy = page.locator("[data-act=copy]")
        if copy.is_visible():   # offered only where the browser says it can copy a picture
            copy.click()
            page.wait_for_function("() => window.__copied.length === 1")
            flow.check("Copy puts a picture on the clipboard", page.evaluate("window.__copied[0].type") == "image/png")
        flow.shot(page, "copied")
        share.click()
        page.wait_for_function("() => window.__shared.length === 1")
        shared = page.evaluate("window.__shared[0]")
        flow.check("Share hands the finished file to the share sheet", shared["type"] == "image/jpeg" and shared["size"] > 1000, str(shared))
        page.wait_for_load_state("networkidle")
        context = browser.new_context(viewport=SIZE_OF[size], device_scale_factor=1)
        try:
            bare = context.new_page()
            bare.add_init_script("delete Navigator.prototype.share; delete Navigator.prototype.canShare;")
            open_editor(bare, flows_url, t=1800, item=1)
            flow.check("without a share sheet there is no Share button", bare.locator("[data-act=share]").is_hidden())
            flow.check("Save is still there", bare.locator("[data-act=save]").is_visible())
            flow.shot(bare, "no-share")
        finally:
            context.close()


# ---- 5 strip ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_flow_strip_editor(fpage, flows_url, flow_dir, size):
    page = fpage
    with run("strip-editor", size, flow_dir, page) as flow:
        open_strip(page, flows_url, t=1800, item=1)
        flow.check("a strip opens with two frames", len(frames(page)) == 2, str(len(frames(page))))
        flow.shot(page, "start")
        add = page.locator("#panels .btn.add")
        add.click()
        add.click()
        flow.check("Add frame goes up to four and is then left out", len(frames(page)) == 4 and page.locator("#panels .btn.add").count() == 0)
        for number in range(4):
            page.locator("#panels .pan").nth(number).click()
            page.locator("#script button[data-seq]").nth(number * 2).click()
            expect(page.locator("#caption")).not_to_have_value("")
        flow.check("every frame takes a line of its own", True)
        flow.shot(page, "four-frames")
        page.locator("#panels .pan").nth(1).click()
        page.locator("#panels .rm").click()
        flow.check("the cross removes the chosen frame", len(frames(page)) == 3, str(len(frames(page))))
        page.wait_for_load_state("networkidle")
        wait_for_strip(page)
        flow.shot(page, "three-frames")
        with page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST") as saved, page.expect_download() as download:
            page.locator("[data-act=save]").click()
        piece = saved.value.json()["id"]
        flow.check("Save keeps the strip and hands over a file", saved.value.status in (200, 201) and download.value.suggested_filename.endswith(".jpg"),
                   f"{saved.value.status} {download.value.suggested_filename}")
        page.goto(f"{flows_url}/saved/{piece}")
        flow.check("the saved strip opens", page.locator(".piece img").count() == 1)
        flow.shot(page, "saved")


# ---- 6 clip ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_flow_clip_editor(fpage, flows_url, flow_dir, size):
    page = fpage
    with run("clip-editor", size, flow_dir, page) as flow:
        open_gif(page, flows_url, t=1800, item=1)
        flow.shot(page, "start")
        page.locator("#gif-start").focus()
        before = page.evaluate("Number(document.getElementById('gif-start').value)")
        page.keyboard.press("ArrowRight")
        page.wait_for_function("(v) => Number(document.getElementById('gif-start').value) !== v", arg=before)
        flow.check("the start handle moves with the arrow key", True)
        held: list = []
        page.route("**/api/clip", lambda route: held.append(route))   # the clip is held, so there is something to cancel
        page.locator("#make-gif").click()
        expect(page.locator("#cancel-gif")).to_be_visible()
        flow.shot(page, "making")
        page.locator("#cancel-gif").click()
        expect(page.locator("#make-gif")).to_be_visible()
        page.wait_for_function("() => document.getElementById('live').textContent === 'Cancelled'")
        flow.check("Cancel returns to Make GIF", page.locator("#kind").is_hidden())
        page.unroute("**/api/clip")
        for route in held:
            with contextlib.suppress(Exception):   # the page cancelled it
                route.abort()
        with page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST", timeout=MADE) as saved:
            page.locator("#make-gif").click()
        expect(page.locator("#kind")).to_be_visible(timeout=MADE)
        flow.check("a made clip is called GIF", text_of(page, "#kind") == "GIF", text_of(page, "#kind"))
        flow.check("the made clip is kept in Saved at once", saved.value.status in (200, 201), str(saved.value.status))
        flow.shot(page, "made")
        piece = saved.value.json()["id"]
        page.goto(f"{flows_url}/saved/{piece}")
        with page.expect_download() as download:
            page.locator("[data-act=save]").click()
        path = download.value.path()
        with open(path, "rb") as handle:
            head = handle.read(6)
        flow.check("the download is a GIF file", head in (b"GIF87a", b"GIF89a") and download.value.suggested_filename.endswith(".gif"), repr(head))
        flow.shot(page, "saved")


# ---- 7 saved ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_flow_saved_edit_remove(fpage, flows_url, flow_dir, size):
    page = fpage
    with run("saved-edit-remove", size, flow_dir, page) as flow:
        page.goto(flows_url + "/")
        clear(page)
        first = make(page, title="First", caption="First demo piece", item=1, color="#336699")
        make(page, title="Second", caption="Second demo piece", item=2, color="#993366")
        page.goto(flows_url + "/saved")
        wait_wall(page)
        flow.check("Saved lists both pieces", page.locator("#wall .hit").count() == 2, str(page.locator("#wall .hit").count()))
        flow.shot(page, "list")
        page.locator(f"a[href$='/saved/{first}']").click()
        page.wait_for_url(re.compile(rf"/saved/{first}$"))
        flow.shot(page, "piece")
        page.get_by_role("link", name="Edit").click()
        page.locator("#script button").first.wait_for()
        flow.check("Edit opens the piece again with its caption", page.locator("#caption").input_value() == "First demo piece")
        flow.shot(page, "edit")
        page.goto(f"{flows_url}/saved/{first}")
        page.locator("a[data-open-sheet=remove]").click()
        sheet = page.locator("#remove")
        expect(sheet).to_be_visible()
        flow.check("Remove asks first", text_of(page, "#remove h2") == "Remove this meme?", text_of(page, "#remove h2"))
        flow.shot(page, "remove-question")
        sheet.get_by_role("button", name="Cancel").click()
        expect(sheet).to_be_hidden()
        flow.check("Cancel keeps the piece", page.request.get(f"{flows_url}/api/saved/{first}").status == 200)
        page.locator("a[data-open-sheet=remove]").click()
        sheet.get_by_role("button", name="Remove").click()
        page.wait_for_url(re.compile(r"/saved$"))
        expect(page.locator("#live")).to_have_text("Removed")
        flow.check("Remove goes back to Saved and says so", page.locator("#wall .hit").count() == 1)
        flow.check("the removed piece is gone", page.request.get(f"{flows_url}/saved/{first}").status == 404)
        flow.shot(page, "after-remove")


# ---- 8 settings ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_flow_settings(fpage, flows_url, flow_dir, size):
    page = fpage
    with run("settings", size, flow_dir, page) as flow:
        page.goto(flows_url + "/settings")
        flow.shot(page, "start")
        theme = page.evaluate("document.documentElement.dataset.theme")
        other = "cobalt" if theme != "cobalt" else "amber"
        pace_before = page.locator("#sec-reading [aria-pressed=true]").first.get_attribute("id")
        try:
            page.locator(f"#theme-{other}").click()
            expect(page.locator("#live")).to_have_text("Look saved.")
            flow.check("a look is worn at once", page.evaluate("document.documentElement.dataset.theme") == other)
            page.evaluate("document.getElementById('live').textContent = ''")
            page.locator("#pace-fast").click()
            expect(page.locator("#live")).to_have_text("Reading pace saved.")
            flow.shot(page, "changed")
            page.reload()
            flow.check("the look is kept after a reload", page.evaluate("document.documentElement.dataset.theme") == other)
            flow.check("the reading pace is kept after a reload", page.locator("#pace-fast").get_attribute("aria-pressed") == "true")
            page.evaluate("document.getElementById('live').textContent = ''")
            page.locator("#size-10000").click()
            expect(page.locator("#live")).to_have_text("Storage saved.")
            flow.check("a storage choice is kept", page.locator("#size-10000").get_attribute("aria-pressed") == "true")
        finally:
            page.locator(f"#theme-{theme}").click()
            expect(page.locator(f"#theme-{theme}")).to_have_attribute("aria-pressed", "true")
            page.locator(f"#{pace_before}").click()
            expect(page.locator(f"#{pace_before}")).to_have_attribute("aria-pressed", "true")
            page.locator("#size-5000").click()
            expect(page.locator("#size-5000")).to_have_attribute("aria-pressed", "true")


# ---- 9 status --------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_flow_status_and_pause(fpage, waiting_flows_url, flow_dir, size):
    page = fpage
    with run("status-and-pause", size, flow_dir, page) as flow:
        page.goto(waiting_flows_url + "/search?q=" + "kidding")   # draws frames, so the cache has something to clear
        wait_wall(page)
        blobs_shown(page)
        page.goto(waiting_flows_url + "/status")
        flow.check("Status says how many titles are searchable", "titles are searchable." in text_of(page, ".lead"), text_of(page, ".lead"))
        flow.shot(page, "start")
        page.locator("#btn-pause").click()
        expect(page.locator("#live")).to_have_text("Paused.")
        expect(page.locator("#btn-pause")).to_have_text("Resume")
        flow.shot(page, "paused")
        page.locator("#btn-pause").click()
        expect(page.locator("#live")).to_have_text("Reading again.")
        flow.check("Resume reads again", True)
        page.locator("#more summary").click()
        clear_cache = page.locator("#btn-clear")
        flow.check("Clear cache is offered once frames were drawn", clear_cache.count() == 1)
        if clear_cache.count() == 1:
            with page.expect_response(lambda r: r.url.endswith("/status/cache/clear") and r.request.method == "POST"):
                clear_cache.click()
            page.wait_for_load_state("networkidle")
        flow.shot(page, "cleared")


# ---- 10 keyboard and accessibility ------------------------------------------------------------------------------------

@pytest.mark.parametrize("size", SIZES)
def test_flow_keyboard_and_axe(fpage, flows_url, flow_dir, size):
    page = fpage
    with run("keyboard-and-axe", size, flow_dir, page) as flow:
        page.goto(flows_url + "/search?q=" + QUERY)
        wait_wall(page)
        opener = page.locator("#filter-open")
        opener.focus()
        page.keyboard.press("Enter")
        sheet = page.locator("#filter-sheet")
        expect(sheet).to_be_visible()
        inside = []
        for _ in range(5):
            page.keyboard.press("Tab")
            inside.append(page.evaluate("document.activeElement.closest('dialog') !== null"))
        flow.check("Tab stays inside the open sheet", all(inside), str(inside))
        page.keyboard.press("Escape")
        expect(sheet).to_be_hidden()
        flow.check("Escape closes the sheet and focus goes back", page.evaluate("document.activeElement.textContent.trim()") == "Filter")
        flow.shot(page, "after-escape")
        page.goto(flows_url + "/")
        piece = make(page, caption="Axe demo piece", item=2)
        pages = [("start", "/", "#q"), ("results", "/search?q=" + QUERY, "#wall .hit"),
                 ("editor-meme", "/edit/2?t=1800", "#script button"), ("editor-strip", "/edit/2?t=1800&mode=strip", "#panels .pan"),
                 ("editor-gif", "/edit/2?t=1800&mode=gif", "#gif-thumbs img"), ("saved", "/saved", "#wall .hit"),
                 ("saved-piece", f"/saved/{piece}", ".piece img"), ("settings", "/settings", "#sec-reading"), ("status", "/status", ".lead")]
        for name, path, ready in pages:
            page.goto(flows_url + path)
            page.locator(ready).first.wait_for(state="attached")
            page.wait_for_load_state("networkidle")
            bad = [v for v in AXE.run(page, options=OPTIONS).response["violations"] if v["impact"] in BLOCKING]
            flow.check(f"{name}: no critical or serious accessibility finding", not bad, str([(v["id"], v["impact"]) for v in bad]))
        flow.shot(page, "last-page")


# ---- 11 layout and old links -------------------------------------------------------------------------------------------

OVERFLOW = "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"


@pytest.mark.parametrize("size", SIZES)
def test_flow_layout_and_links(fpage, flows_url, flow_dir, size, browser):
    page = fpage
    widths = (320, 390) if size == "phone" else (768, 1280)
    with run("layout-and-links", size, flow_dir, page) as flow:
        page.goto(flows_url + "/")
        piece = make(page, caption="Layout demo piece", item=2)
        pages = [("start", "/", "#q"), ("results", "/search?q=" + QUERY, "#wall .hit"), ("editor-meme", "/edit/2?t=1800", "#script button"),
                 ("editor-strip", "/edit/2?t=1800&mode=strip", "#panels .pan"), ("editor-gif", "/edit/2?t=1800&mode=gif", "#gif-thumbs img"),
                 ("saved", "/saved", "#wall .hit"), ("saved-piece", f"/saved/{piece}", ".piece img"),
                 ("settings", "/settings", "#sec-reading"), ("status", "/status", ".lead")]
        for width in widths:
            context = browser.new_context(viewport={"width": width, "height": 800}, device_scale_factor=1,
                                          has_touch=width < 600, is_mobile=width < 600)
            try:
                look = context.new_page()
                look.set_default_timeout(15_000)
                for name, path, ready in pages:
                    look.goto(flows_url + path)
                    look.locator(ready).first.wait_for(state="attached")
                    look.wait_for_load_state("networkidle")
                    over = look.evaluate(OVERFLOW)
                    flow.check(f"{name} at {width} px: no sideways scroll", over <= 0, f"{over} px too wide")
                    if name in ("results", "editor-gif", "settings"):
                        flow.shot(look, f"{name}-{width}")
            finally:
                context.close()
        for old in ("/make/meme?item=1&t=3000", "/make/strip?item=1&t=3000", "/make/clip?item=1&t=3000&end=5000", "/scene/1?t=3000"):
            answer = page.request.get(flows_url + old, max_redirects=0)
            where = answer.headers.get("location", "")
            flow.check(f"the old address {urlsplit(old).path} goes to the editor", 300 <= answer.status < 400 and "/edit/" in where, f"{answer.status} {where}")
