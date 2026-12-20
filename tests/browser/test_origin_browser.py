"""Nothing leaves the app's own origin: every request a page makes goes to the app, or is a blob: or data: URL.
The response also carries a Content-Security-Policy with a nonce, and every inline script and every style element has it (a JSON data block does not run, so it needs none)."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

import pytest

from .conftest import PHONE, WIDE, cases, visit

pytestmark = pytest.mark.browser

NONCES = """() => [...document.querySelectorAll('script, style')].map(el => ({
  tag: el.tagName.toLowerCase(), nonce: el.nonce || '', src: el.getAttribute('src') || '', type: el.getAttribute('type') || '',
  text: (el.textContent || '').trim().slice(0, 40)}))"""


def own_origin(url: str, base: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme in ("blob", "data"):
        return True
    return f"{parts.scheme}://{parts.netloc}" == base


@pytest.mark.parametrize("size,mobile", [pytest.param(PHONE, True, id="phone"), pytest.param(WIDE, False, id="wide")])
@pytest.mark.parametrize("case", cases(phone=True))
def test_nothing_comes_from_another_origin(browser, pages_app_url, case, size, mobile):
    if case.phone_only and not mobile:
        pytest.skip("the filters sheet exists on phones only")
    seen: list[str] = []
    with visit(browser, pages_app_url, case, **size, mobile=mobile) as page:
        header = page.response.headers.get("content-security-policy", "")
        elements = page.evaluate(NONCES)
        # The first load is over. Reload with the listener on so that load's requests count too.
        page.on("request", lambda r: seen.append(r.url))
        page.reload()
        page.wait_for_load_state("networkidle")
        if case.act:
            case.act(page)
    assert seen, "the page made no requests at all, so the listener saw nothing"
    foreign = sorted({u for u in seen if not own_origin(u, pages_app_url)})
    assert not foreign, f"{case.name} asked other origins for: {foreign}"

    match = re.search(r"script-src[^;]*'nonce-([A-Za-z0-9_\-+/=]+)'", header)
    assert match, f"no nonce in the Content-Security-Policy: {header!r}"
    nonce = match.group(1)
    bare = [e for e in elements if e["nonce"] != nonce and not (e["tag"] == "script" and (e["src"] or e["type"] == "application/json"))]
    assert not bare, f"{case.name}: script or style elements without the page's nonce: {bare[:3]}"
