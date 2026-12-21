"""The search pages and every state of them that a link can reach. (Start is in pages_shell.py.)

The pages that need the app in a special state (search still warming up, nothing to search yet) cannot be reached
by a link; they are covered by test_search_history_browser.py and tests/test_pages_search.py."""
from __future__ import annotations

from .conftest import PageCase


def open_filter(page) -> None:
    page.locator("#filter-open").click()
    page.locator("#filter-sheet[open] [data-show]").wait_for(state="visible")
    page.wait_for_function("() => document.getAnimations().length === 0")


CASES = [
    PageCase("results", "/search?q=you", ready="#wall .hit", theme=True),
    PageCase("results-lines", "/search?q=you&item=1", ready="#wall .hit"),
    PageCase("results-filtered", "/search?q=you&f.kind=episode", ready="#wall .hit"),
    PageCase("results-corrected", "/search?q=kiding", ready="#wall .hit"),
    PageCase("results-nothing", "/search?q=flurbington", ready=".empty .none"),
    PageCase("results-error", "/search?q=you&f.nonsense=x", ready=".empty .none"),
    PageCase("filter-sheet", "/search?q=you", ready="#wall .hit", act=open_filter, theme=True),
    PageCase("filter-page", "/search/filter?q=you", ready=".picks"),
]
