"""Automated accessibility checks: axe-core on every page, at phone and wide size, in light and dark.

A violation of impact critical or serious fails the test. Lower impacts are printed (run with -s to see them).
axe runs through `page.evaluate`, which the page's Content-Security-Policy does not block."""
from __future__ import annotations

import pytest

axe_playwright = pytest.importorskip("axe_playwright_python.sync_playwright", reason="install the 'browser' extra")

from .conftest import PHONE, WIDE, cases, visit  # noqa: E402

pytestmark = pytest.mark.browser

TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]
OPTIONS = {"runOnly": {"type": "tag", "values": TAGS}, "resultTypes": ["violations"]}
BLOCKING = {"critical", "serious"}
# Lightest, darkest, highest contrast and a mid-tone theme (see static/css/tokens.css).
THEME_SAMPLE = ["paper", "midnight", "contrast", "teal"]

AXE = axe_playwright.Axe()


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


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("theme", THEME_SAMPLE)
def test_axe_search_results_in_other_themes(browser, pages_app_url, theme, scheme):
    case = next(c.values[0] for c in cases(phone=False) if c.values[0].name == "search-results")
    with visit(browser, pages_app_url, case, **WIDE, scheme=scheme, theme=theme) as page:
        check(page, f"search-results wide {scheme} theme {theme}")
