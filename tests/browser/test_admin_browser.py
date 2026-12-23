"""Settings, Status and first run in a real browser: saving as a change is made, the live region, the refresh that
must not disturb anything, the counts and the copy rules on the rendered page, and the setup steps on a server that is
connected to a (fake) Plex."""
from __future__ import annotations

import contextlib
import re

import pytest
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import expect

from plexiac import demo
from plexiac.plex import connection
from plexiac.web.themes import THEMES

from . import reach
from .conftest import PAGES, PHONE, WIDE, serve

pytestmark = pytest.mark.browser

BANNED = re.compile(r"\b(please|simply|just|easily|quickly|now|successfully|oops|sorry|invalid|we|our|your|click|utilise|etc)\b",
                    re.I)
ADMIN_PAGES = ["settings", "status", "status-find", "status-details", "coverage-empty", "coverage-list", "setup-connect",
               "setup-connect-manual"]
AXE = Axe()
OPTIONS = {"runOnly": {"type": "tag", "values": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]}, "resultTypes": ["violations"]}


def live_text(page) -> str:
    return page.locator("#live").inner_text()


def words(text: str) -> int:
    return len(re.findall(r"\S+", text))


@pytest.fixture(scope="session")
def connected_app_url(tmp_path_factory):
    """A server whose Plex connection is saved, so the steps after "Sign in" can be opened."""
    data = tmp_path_factory.mktemp("admin-connected") / "data"
    demo.build(data, episodes=1, limit=3, seconds=5)

    def connect(app) -> None:
        original = app.router.lifespan_context

        @contextlib.asynccontextmanager
        async def lifespan(a):
            async with original(a):
                connection.save(a.state.con, "http://192.0.2.10:32400", "token-for-tests", {"name": "Test Server"})
                yield
        app.router.lifespan_context = lifespan

    with serve(data, prepare=connect) as url:
        yield url


@pytest.fixture(scope="session")
def servers_app_url(connected_app_url):
    """The connected server again, with a fake answer from plex.tv for the "Choose a server" step."""
    from plexiac.web import pages_admin
    real = pages_admin.api_plex.list_servers

    async def two(request):
        return {"servers": [
            {"name": "Test Server", "owned": True, "connections": [
                {"uri": "http://192.0.2.10:32400", "local": True, "relay": False},
                {"uri": "https://plex.example:32400", "local": False, "relay": False}]},
            {"name": "Other Server", "owned": False, "connections": [
                {"uri": "http://192.0.2.11:32400", "local": True, "relay": False}]}]}
    pages_admin.api_plex.list_servers = two
    try:
        yield connected_app_url
    finally:
        pages_admin.api_plex.list_servers = real


@pytest.fixture(scope="session")
def waiting_app_url(tmp_path_factory):
    """A server with two titles still waiting to be read, so Status offers Pause."""
    data = tmp_path_factory.mktemp("admin-waiting") / "data"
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


# ---- settings ----------------------------------------------------------------------------------------------------

def test_a_storage_choice_saves_when_made_and_is_announced(page_phone, scratch_app_url):
    page = page_phone
    page.goto(scratch_app_url + "/settings")
    expect(page.locator("#size-10000")).to_have_attribute("aria-pressed", "false")
    with page.expect_response(lambda r: r.url.endswith("/settings/storage") and r.request.method == "POST"):
        page.locator("#size-10000").click()
    expect(page.locator("#size-10000")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#live")).to_have_text("Storage saved.")
    expect(page.locator("#sec-storage .note")).to_have_text("Storage saved.")     # the same words, seen as well as heard
    assert not reach.seen(page, ["#size-5000", "#size-10000", "#sec-storage .note"]), "every size is still on screen and on top"
    assert page.url.endswith("/settings")                      # swapped in place, no page load
    page.reload()
    expect(page.locator("#size-10000")).to_have_attribute("aria-pressed", "true")
    page.locator("#size-5000").click()
    expect(page.locator("#size-5000")).to_have_attribute("aria-pressed", "true")


def test_reading_pace_and_a_library_switch_save_when_made(page_phone, scratch_app_url):
    page = page_phone
    page.goto(scratch_app_url + "/settings")
    expect(page.locator("#pace-normal")).to_have_attribute("aria-pressed", "true")
    page.locator("#pace-gentle").click()
    expect(page.locator("#pace-gentle")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#live")).to_have_text("Reading pace saved.")
    first = page.locator("#sec-libraries input[role=switch]").first
    was = first.is_checked()
    first.click()
    expect(page.locator("#live")).to_have_text("Libraries saved.")
    page.reload()
    expect(page.locator("#pace-gentle")).to_have_attribute("aria-pressed", "true")
    assert page.locator("#sec-libraries input[role=switch]").first.is_checked() == (not was)
    page.locator("#pace-normal").click()
    expect(page.locator("#pace-normal")).to_have_attribute("aria-pressed", "true")
    page.locator("#sec-libraries input[role=switch]").first.click()
    expect(page.locator("#live")).to_have_text("Libraries saved.")


def test_the_reader_switches_show_the_words_they_say(page_phone, scratch_app_url, monkeypatch):
    from plexiac.crawler import readers
    monkeypatch.setitem(readers.READERS, "ocr", readers.read_embedded)
    page = page_phone
    page.goto(scratch_app_url + "/settings")
    switch = page.locator("#rd-ocr")
    switch.click()
    expect(page.locator("#live")).to_have_text("Choices saved.")
    expect(page.locator("#sec-readers .note")).to_have_text("Choices saved.")
    switch.click()                                              # leave the shared server as found
    expect(switch).not_to_be_checked()
    expect(page.locator("#sec-readers .note")).to_have_text("Choices saved.")


@pytest.mark.parametrize("section, control", [("storage", "#size-5000"), ("reading", "#pace-gentle"),
                                              ("libraries", "#sec-libraries input[role=switch]"), ("readers", "#rd-ocr"),
                                              ("languages", "#lang-es")])
def test_a_save_that_fails_does_not_keep_the_word_from_the_save_before(page_phone, scratch_app_url, monkeypatch, section, control):
    from plexiac.crawler import readers
    monkeypatch.setitem(readers.READERS, "ocr", readers.read_embedded)
    page = page_phone
    page.goto(scratch_app_url + "/settings")
    if section == "languages":
        page.locator("#lang-summary").click()                   # the switches are folded away until asked for
    pick = page.locator(control).first
    note = page.locator(f"#sec-{section} .note")
    with page.expect_response(lambda r: r.url.endswith(f"/settings/{section}")):
        pick.click()
    expect(note).to_be_visible()
    page.route(f"**/settings/{section}", lambda route: route.abort())
    with page.expect_event("requestfailed"):
        pick.click()
    expect(note).to_have_count(0)
    assert all("htmx:" in p or "ERR_FAILED" in p for p in page.guard.problems), page.guard.problems
    page.guard.problems.clear()                                   # the refused request is the point of this test
    page.unroute(f"**/settings/{section}")                        # then leave the shared server as found
    page.reload()
    if section == "languages":
        page.locator("#lang-summary").click()
    if section != "storage":
        with page.expect_response(lambda r: r.url.endswith(f"/settings/{section}")):
            page.locator("#pace-normal" if section == "reading" else control).first.click()


def test_a_look_is_worn_at_once_and_kept_for_every_visit(page_wide, scratch_app_url):
    page = page_wide
    page.goto(scratch_app_url + "/settings")
    before = page.evaluate("getComputedStyle(document.body).backgroundColor")
    page.locator("#theme-cobalt").click()
    assert page.evaluate("document.documentElement.dataset.theme") == "cobalt"
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") != before
    expect(page.locator("#live")).to_have_text("Look saved.")
    page.reload()
    assert page.evaluate("document.documentElement.dataset.theme") == "cobalt"
    expect(page.locator("#theme-cobalt")).to_have_attribute("aria-pressed", "true")
    page.locator("#theme-amber").click()
    expect(page.locator("#live")).to_have_text("Look saved.")


def test_settings_works_with_the_keyboard_alone(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/settings")
    seen = set()
    for _ in range(60):
        page.keyboard.press("Tab")
        el = page.evaluate("document.activeElement.id || document.activeElement.tagName")
        if el == "BODY":
            break
        seen.add(el)
        shown = page.evaluate("""() => { const a = document.activeElement; const own = getComputedStyle(a);
          const track = a.closest('label') ? getComputedStyle(a.closest('label'), ':focus-within') : own;
          const ring = (c) => (c.outlineStyle !== 'none' && parseFloat(c.outlineWidth) > 0) || c.boxShadow !== 'none';
          return ring(own) || (a.matches('input[role=switch]') && (ring(track) || ring(getComputedStyle(a, '::before'))
                 || ring(getComputedStyle(a, '::after')) || ring(getComputedStyle(a, '::-webkit-slider-thumb')))); }""")
        assert shown, el
    assert {"pace-gentle", "pace-normal", "pace-fast", "lang-summary", "theme-amber", "theme-contrast"} <= seen


def test_settings_counts_and_words(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/settings")
    assert page.locator(".btn.main").count() == 0
    assert page.locator("h2").count() == 8
    assert page.locator("#sec-languages summary").bounding_box()["height"] >= 44
    assert len(THEMES) == page.locator(".sw").count() == 24
    for box in page.locator("button, a.btn").all():
        if box.is_visible():
            assert box.bounding_box()["height"] >= 44, box.inner_text()
    for row in page.locator("#sec-libraries label").all():            # the whole row is the switch's target
        assert row.bounding_box()["height"] >= 44, row.inner_text()
    for sw in page.locator("input[role=switch]:visible").all():     # the languages are folded away
        b = sw.bounding_box()
        assert b["width"] >= 24 and b["height"] >= 16, b
    # no helper sentence under a control, except the one the owner asked for under each of the three optional readers
    assert page.locator("p:not(.row):not(.note):not(#sec-readers li > p)").count() == 0
    sentences = page.locator("#sec-readers li > p").all_inner_texts()
    assert len(sentences) == page.locator("#sec-readers input[role=switch]").count() == 3
    assert all(words(x) <= 24 for x in sentences), sentences          # one short sentence, and the reason when a switch is greyed out
    text = page.locator("main").inner_text()
    assert not BANNED.search(text), BANNED.search(text).group(0)
    names = {t.name for t in THEMES} | {x for x in page.locator("#sec-libraries span").all_inner_texts()}
    readers = set(page.locator("#sec-readers").inner_text().split("\n"))
    interface = [w for w in text.split("\n") if w.strip() and w.strip() not in names and w not in readers]
    assert words(" ".join(interface)) <= 40, interface


# ---- status ------------------------------------------------------------------------------------------------------

def test_status_counts_words_and_buttons(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/status")
    assert page.locator(".btn.main").count() == 0
    assert page.locator("details").count() == 1 and not page.locator("details").get_attribute("open")
    assert page.locator("main h1, .bar h1").count() == 1
    for box in page.locator("main button:visible, main a.btn:visible, main summary:visible, main .facts a:visible").all():
        assert box.bounding_box()["height"] >= 44, box.inner_text()
    for label in page.locator("main button:visible, main a.btn:visible").all_inner_texts():
        assert words(label) <= 3 and not label.endswith("."), label
    text = page.locator("main").inner_text()
    assert not BANNED.search(text), BANNED.search(text).group(0)
    assert words(text) <= 45, text
    _open = page.locator("#more > summary")
    _open.click()
    inside = page.locator("#more").inner_text()
    for label in page.locator("#more button:visible").all_inner_texts():
        assert words(label) <= 3, label
    assert not BANNED.search(inside), BANNED.search(inside).group(0)


def test_find_a_title_answers_as_you_type_and_is_debounced(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/status")
    calls: list[str] = []
    page.on("request", lambda r: calls.append(r.url) if "/status/title" in r.url else None)
    box = page.locator("#find-q")
    box.press_sequentially("lights", delay=0)                   # inside the 250 ms debounce, however loaded the machine is
    expect(page.locator("#find-results")).to_contain_text("Searchable")      # the answer to the whole word, not to a part of it
    assert len(calls) <= 2, calls                               # debounced: not one request per letter
    assert "Searchable" in page.locator("#find-results").inner_text()
    assert page.locator("#find-results li").count() <= 8
    expect(page.locator("#live")).to_have_text(re.compile(r"^\d+ titles?$"))
    box.fill("zzzz")
    expect(page.locator("#find-results")).to_contain_text("No match.")
    expect(page.locator("#live")).to_have_text("No match.")
    box.fill("")
    expect(page.locator("#find-results li")).to_have_count(0)
    box.press("Enter")                                            # with script, Enter does not leave the page
    page.wait_for_function("() => location.pathname.endsWith('/status') && !location.search")


def test_an_older_answer_never_paints_over_a_newer_question(page_phone, app_url):
    page = page_phone
    held: list = []

    def hold_the_first(route):
        if "q=lig" in route.request.url and "q=ligh" not in route.request.url and not held:
            held.append((route, route.fetch()))                  # the answer to the older question waits
        else:
            route.continue_()
    page.route("**/status/title*", hold_the_first)
    page.goto(app_url + "/status")
    box = page.locator("#find-q")
    box.fill("lig")
    for _ in range(40):
        if held:
            break
        page.wait_for_timeout(100)
    assert held, "the first question never left the page"
    box.fill("zzzz")
    expect(page.locator("#find-results")).to_contain_text("No match.")
    route, response = held[0]
    with contextlib.suppress(Exception):                         # the request was cancelled
        route.fulfill(response=response)
    page.wait_for_timeout(500)
    assert "No match." in page.locator("#find-results").inner_text()
    assert page.locator("#find-results li").count() == 0
    # htmx reports the cancelled request as a console error; that is the only thing allowed through here
    assert all("htmx:" in p for p in page.guard.problems), page.guard.problems
    page.guard.problems.clear()


def test_the_question_is_kept_in_the_address_for_the_way_back(page_phone, waiting_app_url):
    page = page_phone
    page.goto(waiting_app_url + "/status")
    page.locator("#find-q").fill("a")
    expect(page.locator("#find-results li").first).to_be_visible()
    page.wait_for_function("() => location.search.includes('q=a')")
    page.locator("#reasons a").first.click()
    page.wait_for_url(re.compile(r"/status/coverage"))
    page.go_back()
    expect(page.locator("#find-q")).to_have_value("a")
    expect(page.locator("#find-results li").first).to_be_visible()


def test_the_refresh_keeps_focus_and_an_open_details(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/status")
    page.locator("#more > summary").click()
    page.locator("#btn-sync, #btn-clear").first.focus()
    focused = page.evaluate("document.activeElement.id")
    # both refreshes fire together every 5 s: listen for both before waiting on either
    page.evaluate("""() => { window.__swaps = new Set();
      document.body.addEventListener('htmx:afterSettle', (e) => window.__swaps.add(e.target.id)); }""")
    with page.expect_response(lambda r: "/status/details" in r.url, timeout=9000),             page.expect_response(lambda r: "/status/live" in r.url, timeout=9000):
        pass
    page.wait_for_function("() => window.__swaps.has('details-live') && window.__swaps.has('status-live')", timeout=9000)    # both swaps are done
    assert page.evaluate("document.querySelector('#more').open") is True
    assert page.evaluate("document.activeElement.id") == focused


def test_the_refresh_waits_while_a_dialog_is_open_and_while_details_is_closed(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/status")
    calls: list[str] = []
    page.on("request", lambda r: calls.append(r.url) if "/status/details" in r.url else None)
    page.wait_for_timeout(5600)
    assert calls == []                                             # closed Details is not refreshed
    live: list[str] = []
    page.on("request", lambda r: live.append(r.url) if "/status/live" in r.url else None)
    page.evaluate("""() => { const d = document.createElement('dialog'); d.id = 'probe'; d.innerHTML = '<button>Close</button>';
      document.body.append(d); d.showModal(); }""")
    page.wait_for_timeout(5600)
    assert live == []                                              # a dialog is open: the refresh waits
    page.evaluate("document.getElementById('probe').close()")
    with page.expect_response(lambda r: "/status/live" in r.url, timeout=9000):
        pass


def test_the_refresh_waits_while_the_tab_is_hidden_and_runs_when_it_comes_back(page_wide, app_url):
    page = page_wide
    page.goto(app_url + "/status")
    page.evaluate("""() => { Object.defineProperty(document, 'hidden', {configurable: true, get: () => true});
      Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'hidden'});
      document.dispatchEvent(new Event('visibilitychange')); }""")
    live: list[str] = []
    page.on("request", lambda r: live.append(r.url) if "/status/live" in r.url else None)
    page.wait_for_timeout(5600)
    assert live == []                                              # a hidden tab asks for nothing
    page.evaluate("""() => { Object.defineProperty(document, 'hidden', {configurable: true, get: () => false});
      Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'visible'});
      document.dispatchEvent(new Event('visibilitychange')); }""")
    for _ in range(20):
        if live:
            break
        page.wait_for_timeout(100)
    assert live, "coming back to the tab did not refresh"            # at once, not after the next 5 seconds


def test_a_late_refresh_cannot_undo_pause(page_phone, waiting_app_url):
    page = page_phone
    held: list = []

    def hold_the_first(route):
        if not held:
            held.append((route, route.fetch()))                  # a refresh sent before the click, answered late
        else:
            route.continue_()
    page.route("**/status/live", hold_the_first)
    page.goto(waiting_app_url + "/status")
    page.evaluate("() => { htmx.ajax('GET', document.querySelector('#status-live').getAttribute('hx-get'), "
                  "{target: '#status-live', swap: 'innerHTML'}); }")                    # a refresh, sent now
    for _ in range(40):
        if held:
            break
        page.wait_for_timeout(100)
    assert held, "no refresh was sent"
    page.locator("#btn-pause").click()
    expect(page.locator("#live")).to_have_text("Paused.")
    route, response = held[0]
    page.evaluate("""() => { window.__late = 0;
      document.body.addEventListener('htmx:afterRequest', (e) => { if (e.detail.xhr && e.detail.xhr.actionsAtSend === 0) window.__late++; }); }""")
    route.fulfill(response=response)                              # the old answer arrives after the new one
    page.wait_for_function("() => window.__late >= 1")            # the page has handled it, and kept or dropped it
    assert "Paused." in page.locator("#status-live .note").inner_text()      # the old answer did not replace it
    resume = page.request.post(waiting_app_url + "/api/crawler/resume", headers={"origin": waiting_app_url})
    assert resume.ok                                              # leave the shared server as found


def test_a_look_that_cannot_be_saved_is_not_kept(page_wide, scratch_app_url):
    page = page_wide
    page.goto(scratch_app_url + "/settings")
    start = page.evaluate("document.documentElement.dataset.theme")
    other = "amber" if start != "amber" else "mint"
    page.route("**/settings/look", lambda route: route.abort())
    page.locator(f"#theme-{other}").click()
    page.wait_for_function(f"() => document.documentElement.dataset.theme === {start!r}")
    assert all("htmx:" in p or "ERR_FAILED" in p for p in page.guard.problems), page.guard.problems
    page.guard.problems.clear()                                   # the refused request is the point of this test
    expect(page.locator(f"#theme-{start}")).to_have_attribute("aria-pressed", "true")


def test_pause_and_resume_swap_in_place_and_are_announced(page_phone, waiting_app_url):
    page = page_phone
    page.goto(waiting_app_url + "/status")
    assert "titles are searchable." in page.locator(".lead").inner_text()
    assert page.locator("#reasons a").count() >= 1
    page.locator("#btn-pause").click()
    expect(page.locator("#live")).to_have_text("Paused.")
    expect(page.locator("#btn-pause")).to_have_text("Resume")
    assert page.locator("#reasons a").count() >= 1                  # the list stays and follows each refresh
    page.locator("#btn-pause").click()
    expect(page.locator("#live")).to_have_text("Reading again.")


# ---- first run ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/setup/connect", "/setup/server", "/setup/libraries", "/setup/files", "/setup/start"])
def test_each_setup_step_has_one_question_and_one_main_button(page_phone, servers_app_url, path):
    page = page_phone
    page.goto(servers_app_url + path)
    assert page.locator("main h1").count() == 1
    assert page.locator(".btn.main").count() == 1
    assert re.fullmatch(r"\d of 5", page.locator(".bar .t").inner_text().strip())
    assert not BANNED.search(page.locator("main").inner_text()), path
    for box in page.locator("main button:visible, main a.btn:visible, .bar a:visible").all():
        assert box.bounding_box()["height"] >= 44, (path, box.inner_text())
    for label in page.locator("main button:visible, main a.btn:visible").all_inner_texts():
        assert words(label.replace("(opens in a new tab)", "")) <= 3, label
    assert words(page.locator("main").inner_text()) <= 40, path
    assert page.locator("main p:not(.note):not(.problem):not(.row):not(.acts):not(.lead):not(.pin-code)").count() == 0


@pytest.mark.parametrize("path", ["/setup/server", "/setup/libraries", "/setup/files", "/setup/start"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_setup_steps_pass_axe(browser, servers_app_url, path, scheme):
    for size, mobile in ((PHONE, True), (WIDE, False)):
        options = {"viewport": size, "color_scheme": scheme, "device_scale_factor": 1}
        if mobile:
            options.update(has_touch=True, is_mobile=True)
        context = browser.new_context(**options)
        try:
            page = context.new_page()
            page.goto(servers_app_url + path)
            page.wait_for_load_state("networkidle")
            bad = [v for v in AXE.run(page, options=OPTIONS).response["violations"] if v["impact"] in ("critical", "serious")]
            assert not bad, [(v["id"], [n["target"] for n in v["nodes"][:2]]) for v in bad]
        finally:
            context.close()


def test_libraries_step_continues_to_files_and_the_back_arrow_goes_back(page_phone, connected_app_url):
    page = page_phone
    page.goto(connected_app_url + "/setup/libraries")
    with page.expect_navigation():
        page.locator("button.main").click()
    page.wait_for_load_state("networkidle")
    assert page.url.split("/setup/")[1] in ("libraries", "files")        # the demo libraries are already read
    page.goto(connected_app_url + "/setup/start")
    page.get_by_role("link", name="Back").click()
    expect(page).to_have_url(re.compile(r"/setup/files$"))


def test_pin_page_shows_the_code_and_keeps_one_main_button(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/setup/connect?pin=5&code=ABCD")
    expect(page.locator(".pin-code [aria-hidden]")).to_have_text("ABCD")
    expect(page.locator(".pin-code .vh")).to_have_text("The code is A B C D")     # read out letter by letter
    assert page.locator(".btn.main").count() == 1
    link = page.locator("a.btn.main")
    assert link.get_attribute("href") == "https://plex.tv/link" and link.get_attribute("target") == "_blank"


def test_a_malformed_address_gets_the_apps_sentence(page_phone, app_url):
    """The form is sent, and the answer is the app's sentence beside the field, not the browser's own bubble."""
    page = page_phone
    page.goto(app_url + "/setup/connect", wait_until="domcontentloaded")
    page.locator("summary").click()
    page.locator("#m-url").fill("not an address")
    page.locator("#m-token").fill("token")
    with page.expect_navigation():
        page.locator("form[action$='/setup/connect/manual'] button[type=submit]").click()
    expect(page.locator("#m-url-err")).to_be_visible()
    expect(page.locator("#m-url")).to_have_attribute("aria-invalid", "true")
    assert page.locator("#m-url-err").inner_text().strip() != "Error:"


def test_a_refused_server_address_puts_focus_on_the_field(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/setup/connect", wait_until="domcontentloaded")
    page.locator("summary").click()
    page.locator("#m-url").fill("not an address")
    page.locator("#m-token").fill("token")
    with page.expect_navigation():
        page.locator("form[action$='/setup/connect/manual'] button[type=submit]").click()
    expect(page.locator("#m-url-err")).to_be_visible()
    expect(page.locator("#m-url")).to_be_focused()


def _focused_field_is_clear_of_the_bar(page, error: str) -> None:
    """The refused field has focus, sits at or below the bottom of the sticky bar, and its error line is on screen."""
    box = page.evaluate("""(sel) => {
      const field = document.activeElement, err = document.querySelector(sel), bar = document.querySelector('.bar');
      const f = field.getBoundingClientRect(), e = err.getBoundingClientRect();
      return { id: field.id, top: f.top, bar: bar ? bar.getBoundingClientRect().bottom : 0,
               errTop: e.top, errBottom: e.bottom, height: innerHeight };
    }""", error)
    assert box["id"], "a field has focus"
    assert box["top"] >= box["bar"], f"the focused field is under the bar: {box}"
    assert box["errTop"] >= 0 and box["errBottom"] <= box["height"], f"the error line is off screen: {box}"


def test_the_refused_connect_field_with_focus_is_not_under_the_bar(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/setup/connect", wait_until="domcontentloaded")
    page.locator("summary").click()
    page.locator("#m-url").fill("not an address")
    page.locator("#m-token").fill("token")
    with page.expect_navigation():
        page.locator("form[action$='/setup/connect/manual'] button[type=submit]").click()
    expect(page.locator("#m-url-err")).to_be_visible()
    expect(page.locator("#m-url")).to_be_focused()
    _focused_field_is_clear_of_the_bar(page, "#m-url-err")


def test_the_refused_web_address_field_with_focus_is_not_under_the_bar(page_phone, scratch_app_url):
    page = page_phone
    page.goto(scratch_app_url + "/settings/web", wait_until="domcontentloaded")
    page.locator("#l-public_url").fill("not an address")
    with page.expect_navigation():
        page.locator("button.btn.main").click()
    expect(page.locator("#l-public_url-err")).to_be_visible()
    expect(page.locator("#l-public_url")).to_be_focused()
    _focused_field_is_clear_of_the_bar(page, "#l-public_url-err")


def test_a_malformed_web_address_gets_the_apps_sentence(page_phone, scratch_app_url):
    page = page_phone
    page.goto(scratch_app_url + "/settings/web", wait_until="domcontentloaded")
    page.locator("#l-public_url").fill("not an address")
    with page.expect_navigation():
        page.locator("button.btn.main").click()
    expect(page.locator("#l-public_url-err")).to_be_visible()


def test_every_admin_page_is_in_the_page_list():
    assert set(ADMIN_PAGES) <= {c.name for c in PAGES}


def test_choosing_a_reading_pace_saves_and_is_announced(page_wide, scratch_app_url):
    page = page_wide
    page.goto(scratch_app_url + "/settings")
    pressed = page.locator("#sec-reading [aria-pressed=true]")
    expect(pressed).to_have_count(1)
    for pace, label in (("fast", "Fast"), ("gentle", "Gentle")):
        page.evaluate("document.getElementById('live').textContent = ''")   # the second click must announce afresh
        page.locator(f"#pace-{pace}").click()
        expect(page.locator(f"#pace-{pace}")).to_have_attribute("aria-pressed", "true")
        expect(pressed).to_have_count(1)
        expect(page.locator("#live")).to_have_text("Reading pace saved.")
        assert page.locator(f"#pace-{pace}").inner_text() == label
    assert page.url.endswith("/settings")                      # swapped in place, no page load
    page.reload()
    expect(page.locator("#pace-gentle")).to_have_attribute("aria-pressed", "true")
    page.locator("#pace-normal").click()
    expect(page.locator("#pace-normal")).to_have_attribute("aria-pressed", "true")


def test_a_language_is_chosen_and_the_list_stays_open(page_phone, scratch_app_url):
    page = page_phone
    page.goto(scratch_app_url + "/settings")
    page.locator("#lang-summary").click()
    for code in ("en", "es"):
        assert page.locator(f"label[for=lang-{code}]").bounding_box()["height"] >= 44
    page.locator("#lang-es").click()
    expect(page.locator("#live")).to_have_text("Languages saved.")
    expect(page.locator("#lang-es")).to_be_checked()
    expect(page.locator("#lang-summary")).to_have_text("English, Spanish")
    expect(page.locator("#sec-languages .note")).to_have_text("Languages saved.")
    page.locator("#lang-es").click()
    expect(page.locator("#lang-summary")).to_have_text("English")


def test_the_language_fold_shows_it_opens_and_the_counts_line_up(page_phone, app_url):
    page = page_phone
    page.goto(app_url + "/settings")
    marker = page.locator("#lang-summary svg")
    expect(marker).to_be_visible()
    closed = marker.evaluate("e => getComputedStyle(e).transform")
    page.locator("#lang-summary").click()
    assert marker.evaluate("e => getComputedStyle(e).transform") != closed
    # a count under a name starts where the name does (the demo library has no other language, so one is added here)
    name = page.locator("label[for=lang-de] > span")
    name.evaluate("e => e.insertAdjacentHTML('beforeend', ' <span class=\"dim n\">1 title</span>')")
    assert name.locator(".n").bounding_box()["x"] == name.bounding_box()["x"]
    assert name.locator(".n").bounding_box()["width"] <= name.bounding_box()["width"]
    assert page.locator("label[for=lang-de]").bounding_box()["height"] >= 56      # room around two lines
