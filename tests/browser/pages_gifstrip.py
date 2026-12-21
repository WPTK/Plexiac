"""The editor in Strip and GIF mode, and the states of it a link or one press can reach. Each lane has its own pages_*.py."""
from __future__ import annotations

from .conftest import ITEM, PageCase

MADE = 90_000


def _four_frames(page) -> None:
    # a reload brings the frames back, so a second run finds them already there
    while page.locator("#panels .pan").count() < 4:
        before = page.locator("#panels .pan").count()
        page.locator("#panels .btn.add").click()
        page.wait_for_function("n => document.querySelectorAll('#panels .pan').length > n", arg=before)
    page.locator("#panels .rm").wait_for()


def _options(page) -> None:
    page.locator("[data-open-sheet=options]").click()
    page.locator("#options").wait_for(state="visible")


def _making(page) -> None:
    """The request is held, so the screen stays on "Making GIF" and Cancel."""
    page.route("**/api/clip", lambda route: None)
    page.locator("#make-gif").click()
    page.locator("#cancel-gif").wait_for(state="visible")


def _made(page) -> None:
    page.locator("#make-gif").click()
    page.locator("#kind").wait_for(state="visible", timeout=MADE)
    page.wait_for_load_state("networkidle")


def _failed(page) -> None:
    page.route("**/api/clip", lambda route: route.fulfill(
        status=422, content_type="application/json", body='{"error": "The video file can\'t be read."}'))
    with page.expect_response(lambda r: r.url.endswith("/api/clip") and r.status == 422):
        page.locator("#make-gif").click()
    page.locator("#make-error").wait_for(state="visible")
    page.guard.problems[:] = [p for p in page.guard.problems if "status of 422" not in p]   # the failure is the point


CASES = [
    PageCase("editor-strip", f"/edit/{ITEM}?t=2000&mode=strip", ready="#panels .pan"),
    PageCase("editor-strip-four", f"/edit/{ITEM}?t=2000&mode=strip", ready="#panels .pan", act=_four_frames),
    PageCase("editor-strip-options", f"/edit/{ITEM}?t=2000&mode=strip", ready="#panels .pan", act=_options),
    PageCase("editor-gif", f"/edit/{ITEM}?t=2000&mode=gif", ready="#gif-thumbs img", theme=True),
    PageCase("editor-gif-options", f"/edit/{ITEM}?t=2000&mode=gif", ready="#gif-thumbs img", act=_options),
    PageCase("editor-gif-making", f"/edit/{ITEM}?t=2000&mode=gif", ready="#gif-thumbs img", act=_making),
    PageCase("editor-gif-made", f"/edit/{ITEM}?t=2000&mode=gif", ready="#gif-thumbs img", act=_made),
    PageCase("editor-gif-failed", f"/edit/{ITEM}?t=2000&mode=gif", ready="#gif-thumbs img", act=_failed),
]
