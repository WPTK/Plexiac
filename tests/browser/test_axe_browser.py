"""Automated accessibility checks: axe-core on every page, at phone and wide size, in light and dark.

A violation of impact critical or serious fails the test. Lower impacts are printed (run with -s to see them).
axe runs through `page.evaluate`, which the page's Content-Security-Policy does not block."""
from __future__ import annotations

import pytest
from axe_playwright_python.sync_playwright import Axe  # the 'browser' extra provides it; a missing package is an error

from plexiac.web.themes import THEMES

from .conftest import PAGES, PHONE, WIDE, cases, visit

pytestmark = pytest.mark.browser

TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]
OPTIONS = {"runOnly": {"type": "tag", "values": TAGS}, "resultTypes": ["violations"]}
BLOCKING = {"critical", "serious"}
CONTRAST_OPTIONS = {"runOnly": {"type": "rule", "values": ["color-contrast"]}, "resultTypes": ["violations"]}

AXE = Axe()


def describe(violation: dict) -> str:
    targets = []
    for node in violation["nodes"][:3]:
        t = node["target"]
        targets.append(", ".join(str(x) for x in t) if isinstance(t, list) else str(t))
    return f"{violation['id']} ({violation['impact']}): {violation['help']}\n      " + "\n      ".join(targets)


def check(page, label: str) -> None:
    violations = AXE.run(page, options=OPTIONS).response["violations"]
    for v in violations:
        if v["impact"] not in BLOCKING:
            print(f"[axe, not failing] {label}: {describe(v)}")
    blocking = [v for v in violations if v["impact"] in BLOCKING]
    assert not blocking, f"axe found {len(blocking)} serious or critical violation(s) on {label}:\n  " + "\n  ".join(
        describe(v) for v in blocking)


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("case", cases(phone=True))
def test_axe_phone(browser, pages_app_url, case, scheme):
    with visit(browser, pages_app_url, case, **PHONE, scheme=scheme, mobile=True) as page:
        check(page, f"{case.name} phone {scheme}")


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("case", cases(phone=False))
def test_axe_wide(browser, pages_app_url, case, scheme):
    with visit(browser, pages_app_url, case, **WIDE, scheme=scheme) as page:
        check(page, f"{case.name} wide {scheme}")


# Every theme, both schemes, on the pages whose CASES entry sets theme=True (the ones that carry the most text on coloured surfaces). A theme that fails
# contrast is listed here with the measured ratio, as a strict xfail, and reported; its colours are not changed here.
KNOWN_CONTRAST_FAILURES: dict[tuple[str, str, str], str] = {}


def _params():
    out = []
    for t in THEMES:
        for scheme in ("light", "dark"):
            for name in [c.name for c in PAGES if c.theme]:
                marks = []
                reason = KNOWN_CONTRAST_FAILURES.get((name, t.id, scheme))
                if reason:
                    marks.append(pytest.mark.xfail(strict=True, reason=reason))
                out.append(pytest.param(name, t.id, scheme, id=f"{name}-{t.id}-{scheme}", marks=marks))
    return out


@pytest.mark.parametrize("name,theme,scheme", _params())
def test_contrast_in_every_theme(browser, pages_app_url, name, theme, scheme):
    case = next(c for c in PAGES if c.name == name)
    with visit(browser, pages_app_url, case, **WIDE, scheme=scheme, theme=theme) as page:
        # app.css transitions colours for 0.12 to 0.15 s; measure only once every transition has finished.
        page.wait_for_function("() => document.getAnimations().length === 0")
        violations = AXE.run(page, options=CONTRAST_OPTIONS).response["violations"]
        assert not violations, f"colour contrast fails on {name} in theme {theme}, {scheme}:\n  " + "\n  ".join(
            describe_contrast(v) for v in violations)


def describe_contrast(violation: dict) -> str:
    lines = []
    for node in violation["nodes"][:3]:
        data = (node.get("any") or [{}])[0].get("data") or {}
        target = node["target"]
        sel = ", ".join(str(x) for x in target) if isinstance(target, list) else str(target)
        lines.append(f"{sel}: ratio {data.get('contrastRatio')} (needs {data.get('expectedContrastRatio')}), "
                     f"{data.get('fgColor')} on {data.get('bgColor')}")
    return "\n  ".join(lines)
