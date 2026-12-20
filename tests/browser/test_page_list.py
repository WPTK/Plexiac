"""The page list that the accessibility, reflow, origin and contrast tests run over must not shrink without a failure."""
from __future__ import annotations

from .conftest import PAGES


def test_the_page_list_has_the_start_page_the_error_page_and_a_theme_checked_page():
    names = {c.name for c in PAGES}
    assert {"start", "error-page"} <= names, names
    assert any(c.theme for c in PAGES)
    assert any(c.phone_only is False for c in PAGES)
