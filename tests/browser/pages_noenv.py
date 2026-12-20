"""Settings, Web address: the page, and its error state (a bad value typed and saved, which stores nothing)."""
from __future__ import annotations

from .conftest import PageCase


def _bad_name(page) -> None:
    page.locator("#w-hosts").fill("bad name")
    page.locator("button.btn.main").click()
    page.locator("#w-hosts-err").wait_for()


CASES = [
    PageCase("web-address", "/settings/web", ready="#w-hosts", theme=True),
    PageCase("web-address-error", "/settings/web", ready="#w-hosts", act=_bad_name),
]
