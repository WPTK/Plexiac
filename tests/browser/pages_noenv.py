"""Settings, Web address. Its error state is reached by saving a wrong value, not by a link, so it is checked in
test_noenv_browser.py (axe, light and dark, phone and desktop) rather than listed here."""
from __future__ import annotations

from .conftest import PageCase

CASES = [
    PageCase("web-address", "/settings/web", ready="#w-hosts", theme=True),
]
