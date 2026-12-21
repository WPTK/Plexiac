"""Settings, Web address with the Links part. A state that is reached by saving (links on, a refused address) changes
the page's nonce when the form posts, which the origin check of the page list cannot follow, so those two states
are checked in test_links_browser.py (axe, light and dark, phone, desktop and 320 px). The saved GIF page with Copy
link turns links on through the settings route (no form, so the page's nonce is the one the check reads)."""
from __future__ import annotations

from .conftest import PageCase
from .pages_saved import base_of, clear, go, make

FIELDS = {"#l-endpoint": "https://storage.example", "#l-bucket": "links-bucket", "#l-key_id": "AKIDEXAMPLE0000000001",
          "#l-secret": "example-secret-key-value", "#l-public_url": "https://links.example"}


def _typed(page) -> None:
    """The five boxes filled in and not yet saved."""
    for selector, value in FIELDS.items():
        page.locator(selector).fill(value)
    page.locator("#l-public_url").blur()


def _saved_gif_with_links(page) -> None:
    """Links on (made-up values, nothing is uploaded by opening a page), one saved GIF, its page open."""
    base = base_of(page)
    page.request.put(f"{base}/api/settings", data={name: value for name, value in (
        ("links_endpoint", "https://storage.example"), ("links_bucket", "links-bucket"),
        ("links_key_id", "AKIDEXAMPLE0000000001"), ("links_secret", "example-secret-key-value"),
        ("links_public_url", "https://links.example"))})
    clear(page)
    gif = make(page, kind="clip", mime="image/gif", title="Moving", caption="Moving caption")
    go(page, f"/saved/{gif}")
    page.locator("[data-act=copy-link]").wait_for()


CASES = [
    PageCase("web-address-saved", "/settings/web?saved=1", ready="#l-endpoint"),
    PageCase("web-address-links-typed", "/settings/web", ready="#l-endpoint", act=_typed),
    PageCase("saved-gif-links-on", "/saved", act=_saved_gif_with_links),
]
