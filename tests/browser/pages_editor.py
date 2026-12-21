"""The editor, and the states of it a link or one press can reach. Each lane has its own pages_*.py."""
from __future__ import annotations

from .conftest import ITEM, PageCase


def _options(page) -> None:
    page.locator("[data-open-sheet=options]").click()
    page.locator("#options").wait_for(state="visible")


def _picture_failed(page) -> None:
    """The server cannot make the frame: one sentence and Try again, the old picture still on screen."""
    page.route("**/api/meme", lambda route: route.fulfill(status=502, content_type="application/json",
                                                           body='{"error": "The file for this title could not be read. Try again."}'))
    with page.expect_response(lambda r: r.url.endswith("/api/meme") and r.status == 502):
        page.locator("#caption").fill("a new caption")
    page.locator("#pic-fail").wait_for(state="visible")
    page.wait_for_load_state("networkidle")
    page.guard.problems[:] = [p for p in page.guard.problems if "status of 502" not in p]   # the failure is the point


CASES = [
    PageCase("editor", f"/edit/{ITEM}?t=5000", ready="#script button", theme=True),
    PageCase("editor-late", f"/edit/{ITEM}?t=19500", ready="#script button"),
    PageCase("editor-options", f"/edit/{ITEM}?t=5000", ready="#script button", act=_options),
    PageCase("editor-picture-failed", f"/edit/{ITEM}?t=5000", ready="#script button", act=_picture_failed),
]
