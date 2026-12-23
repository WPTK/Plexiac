# ruff: noqa: F811
"""What a person can reach, on every page, by finger, in both engines.

A scripted click scrolls its target into view first, so it cannot tell a button that a hand could touch from one that
slid behind a pinned picture. Every action here goes through `reach.py`: it presses only where `seen` says the point is
on the screen and on top, and it never scrolls. A failing check on the current build is marked xfail(strict) with the
sentence of what a person cannot reach, and is listed in the pull request; it is not weakened."""
from __future__ import annotations

import contextlib

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from .conftest import ITEM, Guard, cases
from .pages_saved import go, seed
from .reach import (
    a_line_on_screen,
    covered_controls,
    finger_drag,
    finger_tap,
    flick,
    pinned_fits,
    seen,
    stays_under_the_finger,
)
from .search_support import tiny_frames, wait_wall, wall_app_url  # noqa: F401  (wall_app_url is a fixture)

pytestmark = pytest.mark.browser

PHONES = [pytest.param((390, 664), id="390x664"), pytest.param((412, 780), id="412x780")]
EDITOR_SIZES = [pytest.param((390, 664), id="390x664"), pytest.param((430, 740), id="430x740")]
TALL = "document.getElementById('script').style.setProperty('min-height', '1600px')"   # room to scroll, whatever the film

# (page case, size) -> what a person cannot reach. Strict: the test must fail until the page is fixed.
PAGE_FINDINGS: dict[tuple[str, str], str] = {}
EDITOR_FINDINGS: dict[tuple[str, str], str] = {}
STAY_FINDINGS: dict[tuple[str, str], str] = {}
OTHER_FINDINGS: dict[str, str] = {}


def known(table: dict, *key: str) -> list:
    reason = table.get(key if len(key) > 1 else key[0])
    return [pytest.mark.xfail(strict=True, reason=reason)] if reason else []


def finding(key: str):
    """The xfail(strict) mark for a named finding, or nothing when the page is fine."""
    reason = OTHER_FINDINGS.get(key)
    return pytest.mark.xfail(strict=True, reason=reason) if reason else (lambda f: f)


# --- every page ---------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def look(browser, base: str, case, width: int, height: int):
    """`case` open on a phone of this size, once its own ready selector and steps are done. It does not wait for the network
    to go quiet (the pictures can take seconds and are not what is measured), so the whole page list stays quick."""
    context = browser.new_context(viewport={"width": width, "height": height}, has_touch=True, is_mobile=True,
                                  device_scale_factor=1, color_scheme="light")
    page = context.new_page()
    page.set_default_timeout(20_000)
    page.guard = Guard(page)   # some page steps drop the console errors that a failure they cause on purpose logs
    try:
        page.goto(base + case.path, wait_until="load")
        if case.ready:
            page.locator(case.ready).first.wait_for(state="attached")
        if case.act:
            case.act(page)
        page.wait_for_timeout(100)
        yield page
    finally:
        context.close()


def _page_params():
    out = []
    for case in cases(phone=True):
        for size in PHONES:
            label = size.id
            out.append(pytest.param(case.values[0], size.values[0], id=f"{case.id}-{label}",
                                    marks=known(PAGE_FINDINGS, case.id, label)))
    return out


@pytest.mark.parametrize("case,size", _page_params())
def test_on_every_page_nothing_pinned_is_taller_than_the_window_and_no_control_is_covered(browser, pages_app_url, case, size):
    width, height = size
    with look(browser, pages_app_url, case, width, height) as page:
        # measured from the top of the page: a case whose steps scrolled it leaves controls under the top bar, and a
        # person brings those back by scrolling; a control covered at the top of the page has no such way out
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(100)
        problems = pinned_fits(page) + covered_controls(page)
        assert not problems, f"{case.name} at {width}x{height}:\n  " + "\n  ".join(problems)


# --- the editor, by finger ---------------------------------------------------------------------------------------

MODES = {
    "meme": {"query": "", "main": ".make .btn.main", "ready": "#script button", "scrub": ["#scrubber"], "track": "#track", "step": "[data-step='1']"},
    "strip": {"query": "&mode=strip", "main": ".make .btn.main", "ready": "#panels .pan", "scrub": ["#scrubber"],
              "track": "#track", "step": "[data-step='1']"},
    "gif": {"query": "&mode=gif", "main": "#make-gif", "ready": "#gif-thumbs img", "scrub": ["#gif-span .h.l", "#gif-span .h.r"],
            "track": "#gif-track", "step": "[data-end=start][data-gif-step='1']"},
}
def needed(mode: str) -> list[str]:
    return ["#caption", MODES[mode]["main"], "[data-options]"]


def open_mode(page, base: str, mode: str) -> None:
    spec = MODES[mode]
    page.goto(f"{base}/edit/{ITEM}?t=5000{spec['query']}", wait_until="domcontentloaded")
    page.locator("#script button").first.wait_for()
    page.locator(spec["ready"]).first.wait_for()
    page.wait_for_function("() => { const i = document.getElementById('pic'); return i.src.startsWith('blob:') && i.complete && i.naturalWidth > 1; }")
    page.evaluate(TALL)
    page.wait_for_timeout(200)


def drag_every_handle(page, mode: str) -> None:
    """A finger on each handle of the mode's scrubber: the head, or the start and then the end of the clip."""
    if mode == "gif":
        finger_drag(page, MODES[mode]["scrub"][0], dx=40)
        finger_drag(page, MODES[mode]["scrub"][1], dx=-40)
    else:
        finger_drag(page, MODES[mode]["scrub"][0], dx=60)


@pytest.fixture(scope="module", autouse=True)
def warm_frames(browser, app_url):
    """The first picture of each page is cut from the film, which takes seconds on a cold cache. Cut them once, here, with
    room to spare, so no test below waits on it."""
    context = browser.new_context(viewport={"width": 390, "height": 664}, has_touch=True, is_mobile=True)
    page = context.new_page()
    page.set_default_timeout(90_000)
    try:
        for query in ("", "&mode=strip", "&mode=gif"):
            page.goto(f"{app_url}/edit/{ITEM}?t=5000{query}", wait_until="domcontentloaded")
            with contextlib.suppress(PlaywrightTimeout):   # best effort: a page that never goes quiet is the test's to report
                page.wait_for_load_state("networkidle", timeout=30_000)
    finally:
        context.close()


def _stay_params():
    return [pytest.param(mode, size.values[0], id=f"{mode}-{size.id}", marks=known(STAY_FINDINGS, mode, size.id))
            for mode in MODES for size in EDITOR_SIZES]


@pytest.mark.parametrize("mode,size", _stay_params())
def test_in_the_editor_what_the_finger_is_on_stays_put_while_it_moves_the_scrubber_or_presses_a_step_arrow(browser, app_url, mode, size):
    """The script may scroll under the pinned block to follow the current line; the scrubber and the arrow may not move."""
    width, height = size
    context = browser.new_context(viewport={"width": width, "height": height}, has_touch=True, is_mobile=True,
                                  device_scale_factor=1, color_scheme="light")
    page = context.new_page()
    page.set_default_timeout(10_000)
    problems: list[str] = []
    try:
        open_mode(page, app_url, mode)
        for step, held, action in (("dragging the scrubber", MODES[mode]["track"], lambda: drag_every_handle(page, mode)),
                                   ("pressing a step arrow", MODES[mode]["step"], lambda: finger_tap(page, MODES[mode]["step"]))):
            try:
                with stays_under_the_finger(page, held, step):
                    action()
                    page.wait_for_timeout(250)
            except AssertionError as e:
                problems.append(str(e))
        assert not problems, f"{mode} at {width}x{height}: " + "; ".join(problems)
    finally:
        context.close()


def _editor_params():
    out = []
    for mode in MODES:
        for size in EDITOR_SIZES:
            out.append(pytest.param(mode, size.values[0], id=f"{mode}-{size.id}", marks=known(EDITOR_FINDINGS, mode, size.id)))
    return out


@pytest.mark.parametrize("mode,size", _editor_params())
def test_in_the_editor_the_caption_the_main_button_and_options_stay_in_reach_after_every_step(browser, app_url, mode, size):
    width, height = size
    context = browser.new_context(viewport={"width": width, "height": height}, has_touch=True, is_mobile=True,
                                  device_scale_factor=1, color_scheme="light")
    page = context.new_page()
    page.set_default_timeout(10_000)
    spec = MODES[mode]
    problems: list[str] = []

    def check(step: str) -> None:
        for sentence in seen(page, needed(mode)):
            problems.append(f"after {step}: {sentence}")

    def attempt(step: str, action) -> None:
        try:
            action()
        except AssertionError as e:
            problems.append(f"{step}: {e}")
        check(step)

    try:
        open_mode(page, app_url, mode)
        check("opening")

        def drag_head() -> None:
            drag_every_handle(page, mode)
            page.wait_for_timeout(250)
        attempt("dragging the scrubber", drag_head)

        def press_step() -> None:
            finger_tap(page, spec["step"])
            page.wait_for_timeout(250)
        attempt("pressing a step arrow", press_step)

        attempt("tapping a script line", lambda: (finger_tap(page, a_line_on_screen(page)), page.wait_for_timeout(250)))

        flick(page, 400)
        check("flicking the page 400 px down")
        flick(page, -400)
        check("flicking the page back")

        def options() -> None:
            finger_tap(page, "[data-options]")
            page.locator("#options").wait_for(state="visible")
            page.wait_for_function("() => document.getAnimations().length === 0")
            finger_tap(page, "#options [data-close-sheet]")
            page.locator("#options").wait_for(state="hidden")
            page.wait_for_function("() => document.getAnimations().length === 0")
        attempt("opening and closing Options", options)
        assert not problems, f"{mode} at {width}x{height}:\n  " + "\n  ".join(problems)
    finally:
        context.close()


# --- results ------------------------------------------------------------------------------------------------------

@finding("results-flick")
def test_in_results_after_a_long_flick_the_search_box_is_still_in_reach(browser, wall_app_url):
    context = browser.new_context(viewport={"width": 390, "height": 664}, has_touch=True, is_mobile=True, device_scale_factor=1)
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        tiny_frames(page)
        page.goto(wall_app_url + "/search?q=you")
        wait_wall(page)
        flick(page, 1200)
        assert page.evaluate("scrollY") > 400, "the wall is too short to scroll 1200 px"
        problems = seen(page, ["#q"])
        assert not problems, "; ".join(problems)
    finally:
        context.close()


@finding("results-lines")
def test_in_results_opening_n_lines_leaves_the_opened_lines_on_screen(browser, wall_app_url):
    context = browser.new_context(viewport={"width": 390, "height": 664}, has_touch=True, is_mobile=True, device_scale_factor=1)
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        tiny_frames(page)
        page.goto(wall_app_url + "/search?q=you")
        wait_wall(page)
        finger_tap(page, "#wall .hit a.lk")
        page.wait_for_function("() => new URL(location.href).searchParams.has('item')")
        wait_wall(page)
        page.wait_for_timeout(300)
        assert page.locator("#wall .hit").count() > 1
        problems = seen(page, ["#wall .hit a.go"])
        assert not problems, "the opened lines are not on screen: " + "; ".join(problems)
    finally:
        context.close()


# --- a saved piece and its Remove dialog -------------------------------------------------------------------------

@pytest.mark.parametrize("size", [pytest.param((390, 664), id="390x664", marks=known(OTHER_FINDINGS, "remove-390x664")),
                                  pytest.param((740, 340), id="740x340", marks=known(OTHER_FINDINGS, "remove-740x340"))])
def test_the_remove_dialog_shows_both_its_buttons(browser, pages_app_url, size):
    context = browser.new_context(viewport={"width": size[0], "height": size[1]}, has_touch=True, is_mobile=True,
                                  device_scale_factor=1)
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        page.goto(pages_app_url + "/saved", wait_until="networkidle")
        made = seed(page)
        go(page, f"/saved/{made['picture']}")
        page.locator("a[data-open-sheet=remove]").click()          # opening it is not what is measured
        page.locator("#remove[open]").wait_for(state="visible")
        page.wait_for_function("() => document.getAnimations().length === 0")
        problems = seen(page, ["#remove [data-close-sheet]", "#remove button[type=submit]"])
        assert not problems, f"{size[0]}x{size[1]}: " + "; ".join(problems)
    finally:
        context.close()


# --- Settings > Web address with a keyboard up -------------------------------------------------------------------

FIELDS = ["#w-hosts", "#w-proxies", "#w-path"]


def reached(page, selectors: list[str]) -> list[str]:
    """Seen now, or after one flick of the page (a person may scroll once)."""
    problems = seen(page, selectors)
    if problems:
        flick(page, 250)
        problems = seen(page, selectors)
    return problems


@pytest.mark.parametrize("field", FIELDS)
def test_with_a_keyboard_up_the_focused_field_is_on_screen_and_save_can_be_scrolled_to(browser, scratch_app_url, field):
    """The form is longer than a phone with its keyboard up, so the field and Save are not asked to share one screen:
    the field that has the focus is whole and on top, and Save is whole and on top once a person scrolls down to it."""
    context = browser.new_context(viewport={"width": 390, "height": 664 - 300}, has_touch=True, is_mobile=True,
                                  device_scale_factor=1)
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        page.goto(scratch_app_url + "/settings/web", wait_until="networkidle")
        page.locator(field).focus()
        page.wait_for_timeout(200)
        problems = seen(page, [field])
        page.evaluate("() => { const b = document.querySelector('button.btn.main').getBoundingClientRect();"
                      " window.scrollBy(0, b.top + b.height / 2 - innerHeight / 2); }")
        page.wait_for_timeout(150)
        problems += seen(page, ["button.btn.main"])
        assert not problems, f"{field} has focus with the keyboard up: " + "; ".join(problems)
    finally:
        context.close()


@finding("web-refused")
def test_with_a_keyboard_up_a_refused_values_sentence_is_seen_next_to_its_field(browser, scratch_app_url):
    context = browser.new_context(viewport={"width": 390, "height": 664 - 300}, has_touch=True, is_mobile=True,
                                  device_scale_factor=1)
    page = context.new_page()
    page.set_default_timeout(15_000)
    try:
        page.goto(scratch_app_url + "/settings/web", wait_until="networkidle")
        page.locator("#w-proxies").fill("nonsense")
        with page.expect_navigation():
            page.locator("button.btn.main").click()                 # sending the form is not what is measured
        page.locator("#w-proxies-err").wait_for()
        problems = reached(page, ["#w-proxies-err", "#w-proxies"])
        assert not problems, "the refusal is not on the screen beside its field: " + "; ".join(problems)
    finally:
        context.close()


# --- a fast double tap on an arrow or a button does not zoom the page ---------------------------------------------------

TOUCH = """(selectors) => selectors.map((sel) => [sel, [...document.querySelectorAll(sel)].map((el) => getComputedStyle(el).touchAction)])"""


def test_buttons_and_arrows_do_not_zoom_on_a_double_tap(browser, app_url):
    """`manipulation` keeps pan and pinch and drops the double-tap zoom. The scrubber is left alone: it takes its own drag."""
    context = browser.new_context(viewport={"width": 390, "height": 664}, has_touch=True, is_mobile=True, device_scale_factor=1)
    page = context.new_page()
    try:
        page.goto(f"{app_url}/edit/{ITEM}?t=5000", wait_until="domcontentloaded")
        page.locator(".step").first.wait_for()
        seen = dict(page.evaluate(TOUCH, [".step", ".btn", ".tabs button", ".seg button", ".chip", ".icon"]))
        for sel, values in seen.items():
            assert all(v == "manipulation" for v in values), (sel, values)
        assert seen[".step"] and seen[".btn"] and seen[".tabs button"]
        assert page.evaluate("getComputedStyle(document.getElementById('scrubber')).touchAction") != "manipulation"
    finally:
        context.close()
