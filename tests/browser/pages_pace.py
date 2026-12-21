"""The reading pace control after a choice: the pressed button and the saved note must pass the same checks as the
page they sit on (the plain Settings page is in pages_admin.py)."""
from __future__ import annotations

from .conftest import PageCase


def _choose_fast(page) -> None:
    page.locator("#pace-fast").click()
    page.locator("#pace-fast[aria-pressed=true]").wait_for()


CASES = [
    PageCase("settings-pace-fast", "/settings", ready="#sec-reading", act=_choose_fast),
]
