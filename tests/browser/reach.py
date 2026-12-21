"""What a person can reach, as helpers with no test in them.

Playwright scrolls a control into view before it clicks it, so a scripted test never notices a button that a real
finger could not touch: it slid behind a pinned picture, or sits below the fold of a window the page keeps moving.
These helpers act the way a hand does. `finger_tap` and `finger_drag` press at the centre of an element only when
`seen` says that point is on the screen and on top, and they never scroll. Used by `test_reach_browser.py`.
"""
from __future__ import annotations

import contextlib
from collections.abc import Iterator

# One visible match per selector; a plain sentence for each thing a person could not touch.
SEEN = """(selectors) => {
  const out = [];
  const vw = innerWidth, vh = innerHeight;
  const shown = (el) => {
    const b = el.getBoundingClientRect();
    if (b.width <= 0 || b.height <= 0) return false;
    for (let p = el; p; p = p.parentElement) {
      const cs = getComputedStyle(p);
      if (cs.display === 'none' || cs.visibility === 'hidden') return false;
    }
    return true;
  };
  const name = (el) => el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') +
      (typeof el.className === 'string' && el.className.trim() ? '.' + el.className.trim().split(/\\s+/).join('.') : '');
  const label = (el) => name(el) + ((el.innerText || el.getAttribute('aria-label') || '').trim() ?
      ' "' + (el.innerText || el.getAttribute('aria-label')).trim().slice(0, 24) + '"' : '');
  const range = (el) => el.matches('input[type=range]') ? el : null;
  for (const sel of selectors) {
    const el = [...document.querySelectorAll(sel)].find(shown);
    if (!el) { out.push(sel + ' is not on the page or is hidden'); continue; }
    const b = el.getBoundingClientRect();
    if (b.x < -1 || b.y < -1 || b.right > vw + 1 || b.bottom > vh + 1) {
      out.push(label(el) + ' is not wholly inside the window (top ' + Math.round(b.y) + ', bottom ' + Math.round(b.bottom) +
               ', window ' + vh + ' px high; left ' + Math.round(b.x) + ', right ' + Math.round(b.right) + ', window ' + vw + ' px wide)');
      continue;
    }
    const at = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
    if (!at) { out.push(label(el) + ' has nothing at its centre'); continue; }
    const mine = at === el || el.contains(at) ||
        (el.labels && [...el.labels].includes(at)) ||                                   // a field under its own label
        (range(at) && at.closest('.track') && at.closest('.track') === el.closest('.track'));   // a handle: its slider sits on it
    if (!mine) out.push(label(el) + ' is under ' + label(at) + ' at its centre (y ' + Math.round(b.y + b.height / 2) + ')');
  }
  return out;
}"""

PINNED = """() => {
  const out = [];
  const vh = innerHeight;
  for (const el of document.querySelectorAll('body *')) {
    if (el.closest('dialog')) continue;
    const cs = getComputedStyle(el);
    if (cs.position !== 'sticky' && cs.position !== 'fixed') continue;
    const b = el.getBoundingClientRect();
    if (b.width <= 0 || b.height <= 0 || cs.display === 'none' || cs.visibility === 'hidden') continue;
    if (b.height > vh) out.push(el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') +
        (typeof el.className === 'string' && el.className.trim() ? '.' + el.className.trim().split(/\\s+/).join('.') : '') +
        ' is pinned and ' + Math.round(b.height) + ' px high in a window ' + vh + ' px high');
  }
  return out;
}"""

CONTROLS = ("a[href], button, input:not([type=hidden]), select, textarea, summary")

# Every control whose centre is in the window and that a person could meet: not under an open sheet, not hidden.
COVERED = """(controls) => {
  const out = [];
  const vw = innerWidth, vh = innerHeight;
  const open = document.querySelector('dialog[open]');
  const name = (el) => el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') +
      (typeof el.className === 'string' && el.className.trim() ? '.' + el.className.trim().split(/\\s+/).join('.') : '') +
      ((el.innerText || el.getAttribute('aria-label') || '').trim() ?
        ' "' + (el.innerText || el.getAttribute('aria-label')).trim().slice(0, 24) + '"' : '');
  for (const el of document.querySelectorAll(controls)) {
    if (el.closest('.skip-link, .vh, [inert]')) continue;
    if (getComputedStyle(el).pointerEvents === 'none') continue;   // not a target by itself (a slider whose thumb is the target)
    const closed = el.closest('details:not([open])');
    if (closed && !(el.tagName === 'SUMMARY' && el.parentElement === closed)) continue;   // folded away, not on screen
    if (open && !open.contains(el)) continue;                 // under an open sheet or dialog on purpose
    let hidden = false;
    for (let p = el; p; p = p.parentElement) {
      const cs = getComputedStyle(p);
      if (cs.display === 'none' || cs.visibility === 'hidden') { hidden = true; break; }
    }
    const b = el.getBoundingClientRect();
    if (hidden || b.width < 2 || b.height < 2) continue;
    const x = b.x + b.width / 2, y = b.y + b.height / 2;
    if (x < 0 || y < 0 || x > vw || y > vh) continue;          // below the fold: a person scrolls to it
    const at = document.elementFromPoint(x, y);
    if (!at) continue;
    const track = at.matches('input[type=range]') && at.closest('.track') && at.closest('.track') === el.closest('.track');
    if (at === el || el.contains(at) || (el.labels && [...el.labels].includes(at)) || track) continue;
    out.push(name(el) + ' is under ' + name(at) + ' at (' + Math.round(x) + ', ' + Math.round(y) + ')');
  }
  return out;
}"""

LINE = """() => {
  const vw = innerWidth, vh = innerHeight;
  for (const el of document.querySelectorAll('#script button')) {
    const b = el.getBoundingClientRect();
    if (b.width <= 0 || b.height <= 0 || b.x < 0 || b.y < 0 || b.right > vw || b.bottom > vh) continue;
    const at = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
    if (at === el || el.contains(at)) return el.dataset.seq;
  }
  return null;
}"""


def seen(page, selectors: list[str] | str) -> list[str]:
    """For each selector, the first visible match must lie wholly inside the window and be the top element at its
    centre. Returns one plain sentence for everything that is not: an empty list means a finger could touch all of them."""
    if isinstance(selectors, str):
        selectors = [selectors]
    return page.evaluate(SEEN, list(selectors))


def covered_controls(page) -> list[str]:
    """Visible controls whose centre is in the window but under another element. Controls behind an open sheet are exempt."""
    return page.evaluate(COVERED, CONTROLS)


def pinned_fits(page) -> list[str]:
    """Sentences for any visible sticky or fixed element taller than the window (outside a sheet); empty when all fit."""
    return page.evaluate(PINNED)


def a_line_on_screen(page) -> str:
    """A selector for the first script line a finger could touch now (wholly in the window, on top)."""
    seq = page.evaluate(LINE)
    assert seq is not None, "no script line is on the screen where a finger could touch it"
    return f"#script button[data-seq='{seq}']"


def _point(page, selector: str, what: str) -> tuple[float, float]:
    problems = seen(page, [selector])
    assert not problems, f"a person could not {what}: " + "; ".join(problems)
    box = page.evaluate("""(sel) => { const el = [...document.querySelectorAll(sel)].find((e) => {
      const b = e.getBoundingClientRect(); return b.width > 0 && b.height > 0 && getComputedStyle(e).visibility !== 'hidden'; });
      const b = el.getBoundingClientRect(); return [b.x + b.width / 2, b.y + b.height / 2]; }""", selector)
    return box[0], box[1]


def finger_tap(page, selector: str) -> None:
    """Tap the centre of the element, only if `seen` says a finger could touch it. Never scrolls."""
    x, y = _point(page, selector, f"tap {selector}")
    page.touchscreen.tap(x, y)


def finger_drag(page, selector: str, dx: float = 0, dy: float = 0, steps: int = 8) -> None:
    """Press at the element's centre, move by (dx, dy) in small steps and let go; only if a finger could touch it. Never scrolls."""
    x, y = _point(page, selector, f"drag {selector}")
    page.mouse.move(x, y)
    page.mouse.down()
    for i in range(1, steps + 1):
        page.mouse.move(x + dx * i / steps, y + dy * i / steps)
    page.mouse.up()


@contextlib.contextmanager
def stays_under_the_finger(page, selector: str, label: str = "this step", tolerance: float = 4) -> Iterator[None]:
    """Fails if the element moves on the screen inside the block. The page behind may scroll (the script follows the
    current line under a pinned block); what the finger is on may not go anywhere."""
    where = "sel => { const r = document.querySelector(sel).getBoundingClientRect(); return [r.left, r.top]; }"
    before = page.evaluate(where, selector)
    yield
    page.wait_for_timeout(150)   # a scroll the step sets off lands within a frame or two
    after = page.evaluate(where, selector)
    moved = max(abs(after[0] - before[0]), abs(after[1] - before[1]))
    assert moved <= tolerance, f"{selector} moved under the finger during {label}: {before} -> {after}"


def flick(page, dy: int) -> None:
    """The person scrolls the page by dy px (positive is down), then waits until it has stopped moving."""
    page.evaluate("dy => window.scrollBy(0, dy)", dy)
    page.wait_for_timeout(150)
