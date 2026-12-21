"""Reflow: every page still works at 320 px wide and in a 640x400 window (200 % zoom on a 1280x800 screen).

Checks: no sideways scroll on the page, no visible control outside the window sideways, and no heading, button
or label whose text is cut off by a box that is too narrow. Cramped builders in short windows are known (issue 60),
so nothing here asserts vertical comfort."""
from __future__ import annotations

import pytest

from .conftest import cases, visit

pytestmark = pytest.mark.browser

SIZES = [pytest.param((320, 640), id="320x640"), pytest.param((640, 400), id="640x400")]

FOCUSABLE = "a[href], button, input:not([type=hidden]), select, textarea, summary, [tabindex]:not([tabindex='-1'])"

MEASURE = """(focusable) => {
  const root = document.documentElement;
  const vw = root.clientWidth;
  const out = {overflow: root.scrollWidth - vw, outside: [], clipped: []};
  const name = (el) => el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') +
      (el.className && typeof el.className === 'string' ? '.' + el.className.trim().split(/\\s+/).join('.') : '') +
      ' "' + (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 30) + '"';
  const shown = (el) => {
    const s = getComputedStyle(el), r = el.getBoundingClientRect();
    return s.visibility !== 'hidden' && s.display !== 'none' && r.width > 1 && r.height > 1;
  };
  const scrollsSideways = (el) => {
    for (let p = el.parentElement; p && p !== document.body && p !== root; p = p.parentElement) {
      const o = getComputedStyle(p).overflowX;
      if ((o === 'auto' || o === 'scroll') && p.scrollWidth > p.clientWidth) return true;
    }
    return false;
  };
  for (const el of document.querySelectorAll(focusable)) {
    if (!shown(el) || el.closest('.skip-link, .visually-hidden')) continue;
    if (scrollsSideways(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.left < -1 || r.right > vw + 1) out.outside.push(name(el) + ' left=' + Math.round(r.left) + ' right=' + Math.round(r.right));
  }
  for (const el of document.querySelectorAll('h1, h2, button, a.btn, label')) {
    if (!shown(el) || el.closest('.visually-hidden')) continue;
    if (getComputedStyle(el).display === 'inline') continue;   // an inline box has no width of its own
    if (el.scrollWidth > el.clientWidth + 1) out.clipped.push(name(el) + ' scrollWidth=' + el.scrollWidth + ' clientWidth=' + el.clientWidth);
  }
  return out;
}"""


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("case", cases(phone=True))
def test_page_reflows(browser, pages_app_url, case, size):
    width, height = size
    with visit(browser, pages_app_url, case, width=width, height=height) as page:
        result = page.evaluate(MEASURE, FOCUSABLE)
        problems = []
        if result["overflow"] > 0:
            problems.append(f"the page scrolls sideways by {result['overflow']} px")
        problems += [f"control outside the window: {x}" for x in result["outside"][:5]]
        problems += [f"text cut off: {x}" for x in result["clipped"][:5]]
        assert not problems, f"{case.name} at {width}x{height}:\n  " + "\n  ".join(problems)
