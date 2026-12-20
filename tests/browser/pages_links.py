"""Settings, Web address with the Links part: filled in and saved (links on), and a refused address (the error state).
The saved GIF page with Copy link joins this list when the saved pages arrive on this branch."""
from __future__ import annotations

from .conftest import PageCase

FIELDS = {"#l-endpoint": "https://storage.example", "#l-bucket": "links-bucket", "#l-key_id": "AKIDEXAMPLE0000000001",
          "#l-secret": "example-secret-key-value", "#l-public_url": "https://links.example"}


def _fill(page, **over) -> None:
    for selector, value in {**FIELDS, **{"#l-" + k: v for k, v in over.items()}}.items():
        page.locator(selector).fill(value)


def _save_all(page) -> None:
    _fill(page)
    page.locator("button.btn.main").click()
    page.locator("#web-saved").wait_for()
    page.locator("#links-state").get_by_text("Links are on.").wait_for()


def _refused(page) -> None:
    _fill(page, endpoint="http://storage.example")
    page.locator("button.btn.main").click()
    page.locator("#l-endpoint-err").wait_for()


CASES = [
    PageCase("web-address-links-on", "/settings/web", ready="#l-endpoint", act=_save_all),
    PageCase("web-address-links-error", "/settings/web", ready="#l-endpoint", act=_refused),
]
