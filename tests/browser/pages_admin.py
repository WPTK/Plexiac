"""Pages of the settings, status and first-run lane. The steps after "Sign in" need a connected Plex server and are
checked in test_admin_browser.py on a server that has one."""
from __future__ import annotations

from .conftest import PageCase


def _open_details(page) -> None:
    page.locator("#more > summary").click()
    page.locator("#more[open]").wait_for()


def _open_manual(page) -> None:
    page.locator("details > summary").click()
    page.locator("#m-url").wait_for(state="visible")


CASES = [
    PageCase("settings", "/settings", ready="#sec-look", theme=True),
    PageCase("status", "/status", ready="#status-live", theme=True),
    PageCase("status-find", "/status?q=a", ready="#find-results"),
    PageCase("status-details", "/status", ready="#more", act=_open_details),
    PageCase("coverage-empty", "/status/coverage?state=failed", ready="h1"),
    PageCase("coverage-list", "/status/coverage?state=pending", ready="h1"),
    PageCase("setup-connect", "/setup/connect", ready="h1"),
    PageCase("setup-connect-pin", "/setup/connect?pin=5&code=ABCD", ready="h1"),
    PageCase("setup-connect-manual", "/setup/connect", ready="h1", act=_open_manual),
]
