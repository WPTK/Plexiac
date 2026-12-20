"""Nothing leaves the app's own origin, checked three ways on every page: the Content-Security-Policy only allows the
app itself (plus nonces, blob: and data: where needed), the HTML names no other origin in any URL-carrying place, and
no request the browser makes goes elsewhere. The nonce must also be on every inline script and style element (a JSON
data block does not run, so it needs none)."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

import pytest

from .conftest import PHONE, WIDE, cases, visit

pytestmark = pytest.mark.browser

NONCES = """() => [...document.querySelectorAll('script, style')].map(el => ({
  tag: el.tagName.toLowerCase(), nonce: el.nonce || '', src: el.getAttribute('src') || '', type: el.getAttribute('type') || '',
  text: (el.textContent || '').trim().slice(0, 40)}))"""

# Every URL-carrying attribute and every CSS url(), read from the live DOM and the stylesheets the page carries.
URLS = r"""() => {
  const out = [];
  const add = (where, v) => { if (v) out.push([where, v]); };
  for (const el of document.querySelectorAll('[src], [href], [action], [poster], [srcset], [formaction], [data]')) {
    const tag = el.tagName.toLowerCase();
    for (const a of ['src', 'action', 'poster', 'formaction']) add(tag + '[' + a + ']', el.getAttribute(a));
    if (['link', 'script', 'a', 'area', 'base'].includes(tag)) add(tag + '[href]', el.getAttribute('href'));
    if (el.tagName === 'OBJECT') add('object[data]', el.getAttribute('data'));
    for (const part of (el.getAttribute('srcset') || '').split(',')) add(tag + '[srcset]', part.trim().split(/\s+/)[0]);
  }
  const css = [...document.querySelectorAll('style')].map(s => s.textContent);
  for (const el of document.querySelectorAll('[style]')) css.push(el.getAttribute('style'));
  for (const text of css) for (const m of text.matchAll(/url\(\s*(['"]?)(.*?)\1\s*\)/g)) add('css url()', m[2]);
  return out;
}"""

FETCH_DIRECTIVES = ("default-src", "script-src", "style-src", "img-src", "media-src", "font-src", "connect-src",
                    "frame-src", "child-src", "worker-src", "object-src", "manifest-src", "form-action", "base-uri")
SAFE_SOURCES = re.compile(r"^('self'|'none'|'nonce-[A-Za-z0-9_\-+/=]+')$")
# blob: and data: are allowed only where the app really needs them: generated images and previews.
EXTRA_OK = {"img-src": {"blob:", "data:"}, "media-src": {"blob:"}}


def own_origin(url: str, base: str) -> bool:
    if url.startswith(("#", "/")) and not url.startswith("//"):
        return True
    parts = urlsplit(url)
    if parts.scheme in ("blob", "data"):
        return True
    if not parts.scheme and not parts.netloc:
        return True   # a relative reference
    return f"{parts.scheme}://{parts.netloc}" == base


def parse_policy(header: str) -> dict[str, list[str]]:
    policy: dict[str, list[str]] = {}
    for directive in header.split(";"):
        words = directive.split()
        if words:
            policy[words[0].lower()] = words[1:]
    return policy


# Ordinary links a person clicks and the page never fetches. The request check below stays strict for them too.
CLICKED_LINKS = {"a[href]=https://plex.tv/link"}


def policy_problems(header: str) -> list[str]:
    """Anything in the policy that lets content come from beyond the app, or leaves a fetch directive unrestricted."""
    policy = parse_policy(header)
    problems: list[str] = []
    if "default-src" not in policy:
        problems.append("no default-src")
    for name in FETCH_DIRECTIVES:
        for source in policy.get(name, []):
            if not SAFE_SOURCES.match(source) and source not in EXTRA_OK.get(name, set()):
                problems.append(f"{name} allows {source}")
    for name, sources in policy.items():
        if name in FETCH_DIRECTIVES or name in ("frame-ancestors",):
            continue
        for source in sources:
            if re.match(r"^(https?:|wss?:|\*)", source):
                problems.append(f"{name} allows {source}")
    return problems


@pytest.mark.parametrize("size,mobile", [pytest.param(PHONE, True, id="phone"), pytest.param(WIDE, False, id="wide")])
@pytest.mark.parametrize("case", cases(phone=True))
def test_nothing_comes_from_another_origin(browser, pages_app_url, case, size, mobile):
    if case.phone_only and not mobile:
        pytest.skip("the filters sheet exists on phones only")
    seen: list[str] = []
    with visit(browser, pages_app_url, case, **size, mobile=mobile) as page:
        header = page.response.headers.get("content-security-policy", "")
        elements = page.evaluate(NONCES)
        urls = list(page.evaluate(URLS))
        # The first load is over. Reload with the listener on so that load's requests count too.
        page.on("request", lambda r: seen.append(r.url))
        page.reload()
        page.wait_for_load_state("networkidle")
        if case.act:
            case.act(page)
        urls += page.evaluate(URLS)   # again, with the dialogs and sheets open and after the reload
        # The checks run inside the block, before the console guard speaks, so each fails on its own message.
        assert header, f"{case.name}: no Content-Security-Policy header"
        assert not policy_problems(header), f"{case.name}: the policy allows more than the app itself: {policy_problems(header)}\n{header}"

        assert urls, f"{case.name}: found no URL-carrying attributes at all, so the scan saw nothing"
        elsewhere = sorted({f"{where}={value}" for where, value in urls if not own_origin(value, pages_app_url)} - CLICKED_LINKS)
        assert not elsewhere, f"{case.name}: the page names another origin: {elsewhere}"

        assert seen, "the page made no requests at all, so the listener saw nothing"
        foreign = sorted({u for u in seen if not own_origin(u, pages_app_url)})
        assert not foreign, f"{case.name} asked other origins for: {foreign}"

        match = re.search(r"script-src[^;]*'nonce-([A-Za-z0-9_\-+/=]+)'", header)
        assert match, f"no nonce in the Content-Security-Policy: {header!r}"
        nonce = match.group(1)
        bare = [e for e in elements if e["nonce"] != nonce and not (e["tag"] == "script" and (e["src"] or e["type"] == "application/json"))]
        assert not bare, f"{case.name}: script or style elements without the page's nonce: {bare[:3]}"
