"""Settings, Web address with the Links part. A state that is reached by saving (links on, a refused address) changes
the page's nonce when the form posts, which the origin check of the page list cannot follow, so those two states
are checked in test_links_browser.py (axe, light and dark, phone, desktop and 320 px). The saved GIF page with Copy
link joins this list when the saved pages arrive on this branch."""
from __future__ import annotations

from .conftest import PageCase

FIELDS = {"#l-endpoint": "https://storage.example", "#l-bucket": "links-bucket", "#l-key_id": "AKIDEXAMPLE0000000001",
          "#l-secret": "example-secret-key-value", "#l-public_url": "https://links.example"}


def _typed(page) -> None:
    """The five boxes filled in and not yet saved."""
    for selector, value in FIELDS.items():
        page.locator(selector).fill(value)
    page.locator("#l-public_url").blur()


CASES = [
    PageCase("web-address-saved", "/settings/web?saved=1", ready="#l-endpoint"),
    PageCase("web-address-links-typed", "/settings/web", ready="#l-endpoint", act=_typed),
]
