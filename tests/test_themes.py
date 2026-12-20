"""Every colour theme, in both modes, against the WCAG 2.2 AA targets of the web UI contract.

The test reads static/css/tokens.css, resolves the seeds and the oklch() expressions the way a browser does
(var(), calc(), light-dark(), gamut mapped by reducing chroma) and measures contrast on the resulting sRGB. A theme
that fails gets a per-token override in the CSS; there is no exemption list here.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from plexiac.web.themes import THEMES

CSS = Path(__file__).resolve().parents[1] / "src" / "plexiac" / "web" / "static" / "css" / "tokens.css"
TOKENS = ["bg", "surface", "surface-2", "raise", "line", "ring", "text", "muted", "accent", "on-accent", "accent-edge",
          "danger", "ok", "warn", "focus"]


def _rules() -> list[tuple[list[str], dict[str, str]]]:
    text = re.sub(r"/\*.*?\*/", "", CSS.read_text(encoding="utf-8"), flags=re.S)
    rules = []
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", text):
        decls = {}
        for part in body.split(";"):
            if ":" in part:
                name, _, value = part.partition(":")
                decls[name.strip()] = " ".join(value.split())
        rules.append(([s.strip() for s in sel.split(",")], decls))
    return rules


def _env(theme_id: str) -> dict[str, str]:
    env: dict[str, str] = {}
    rules = _rules()
    for sels, decls in rules:                      # defaults and derivation
        if ":root" in sels or "[data-theme]" in sels:
            env.update(decls)
    for sels, decls in rules:                      # the theme row
        if f':root[data-theme="{theme_id}"]' in sels:
            env.update(decls)
    return env


def _split(text: str, sep: str | None) -> list[str]:
    """Split on top-level commas (sep ',') or whitespace (sep None), respecting parentheses."""
    parts, depth, cur = [], 0, ""
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if depth == 0 and ((sep is None and ch.isspace()) or ch == sep):
            if cur.strip():
                parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur.strip())
    return parts


def _subst(value: str, env: dict[str, str]) -> str:
    while "var(" in value:
        value = re.sub(r"var\((--[\w-]+)\)", lambda m: env[m.group(1)], value)
    return value


def _num(expr: str) -> float:
    expr = expr.replace("calc", "")
    assert re.fullmatch(r"[\d\s.+\-*/()]+", expr), expr
    return float(eval(expr))  # safe: the pattern above allows digits and arithmetic operators only


def _oklch_to_linear(L: float, C: float, h: float) -> tuple[float, float, float]:
    a, b = C * math.cos(math.radians(h)), C * math.sin(math.radians(h))
    l_ = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m_ = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s_ = (L - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
            -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
            -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_)


def _in_gamut(rgb: tuple[float, float, float]) -> bool:
    return all(-1e-4 <= c <= 1 + 1e-4 for c in rgb)


def _oklch(L: float, C: float, h: float) -> tuple[float, float, float]:
    L = min(max(L, 0.0), 1.0)
    rgb = _oklch_to_linear(L, C, h)
    if not _in_gamut(rgb):                         # gamut mapping by reducing chroma, as CSS Color 4 does
        lo, hi = 0.0, C
        for _ in range(30):
            mid = (lo + hi) / 2
            if _in_gamut(_oklch_to_linear(L, mid, h)):
                lo = mid
            else:
                hi = mid
        rgb = _oklch_to_linear(L, lo, h)
    return tuple(min(max(c, 0.0), 1.0) for c in rgb)  # linear sRGB


def _color(expr: str, dark: bool) -> tuple[float, float, float]:
    expr = expr.strip()
    if expr.startswith("light-dark("):
        a, b = _split(expr[len("light-dark("):-1], ",")
        return _color(b if dark else a, dark)
    if expr.startswith("oklch("):
        L, C, h = (_num(p) for p in _split(expr[len("oklch("):-1], None))
        return _oklch(L, C, h)
    m = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", expr)
    assert m, f"cannot evaluate {expr!r}"
    hx = m.group(1) if len(m.group(1)) == 6 else "".join(c * 2 for c in m.group(1))
    chans = [int(hx[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    return tuple(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in chans)


def _lum(rgb: tuple[float, float, float]) -> float:
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]


def _ratio(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def resolve(theme_id: str, dark: bool) -> dict[str, tuple[float, float, float]]:
    env = _env(theme_id)
    return {t: _color(_subst(env[f"--{t}"], env), dark) for t in TOKENS}


# muted on raise is not held to 4.5: the raised (pressed) segment always sets --text.
PAIRS_45 = [("text", "bg"), ("text", "surface"), ("text", "raise"), ("muted", "bg"), ("muted", "surface"),
            ("text", "surface-2"), ("muted", "surface-2"),
            ("on-accent", "accent"), ("danger", "bg"), ("danger", "surface"), ("ok", "bg"), ("warn", "bg")]
# The text-input ring must be seen against the page; the line is only a divider and is not held to 3:1.
PAIRS_3 = [("ring", "bg"), ("focus", "bg"), ("focus", "surface")]

# The approved mock-up's amber colours, (light, dark).
AMBER = {"bg": ("#f7f6f3", "#0e0e0f"), "text": ("#161615", "#f1f0ec"), "muted": ("#5f5e5a", "#a3a29c"),
         "surface": ("#ebeae5", "#1c1c1e"), "surface-2": ("#d9d7d0", "#2c2c2f"), "line": ("#c4c2ba", "#3d3d41"),
         "raise": ("#ffffff", "#3a3a3e"), "accent": ("#f5c400", "#f5c400"), "on-accent": ("#161615", "#161615"),
         "accent-edge": ("#1a1a1a", "#1a1a1a")}


def test_the_theme_list_matches_the_css() -> None:
    ids = [t.id for t in THEMES]
    assert len(ids) >= 24 and len(set(ids)) == len(ids)
    assert ids[:3] == ["amber", "cobalt", "violet"]
    css_ids = {s.split('"')[1] for sels, _ in _rules() for s in sels if s.startswith(":root[data-theme=")}
    assert css_ids == set(ids)
    assert all(t.name for t in THEMES)


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
@pytest.mark.parametrize("theme", [t.id for t in THEMES])
def test_theme_contrast(theme: str, dark: bool) -> None:
    c = resolve(theme, dark)
    failures = [f"{a} on {b}: {_ratio(c[a], c[b]):.2f} < 4.5" for a, b in PAIRS_45 if _ratio(c[a], c[b]) < 4.5]
    failures += [f"{a} on {b}: {_ratio(c[a], c[b]):.2f} < 3" for a, b in PAIRS_3 if _ratio(c[a], c[b]) < 3]
    failures += [f"{a} is not distinct from {b}" for a, b in (("line", "bg"),) if _ratio(c[a], c[b]) < 1.05]
    assert not failures, f"{theme} ({'dark' if dark else 'light'}): " + "; ".join(failures)


def test_amber_is_the_default_seed_row() -> None:
    root = next(d for sels, d in _rules() if sels == [":root"] and "--ah" in d)
    amber = next(d for sels, d in _rules() if ':root[data-theme="amber"]' in sels)
    for seed in ("--ah", "--ac", "--al", "--ad", "--nc"):
        assert float(root[seed]) == float(amber[seed])


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_amber_tokens_are_the_mockup_colours(dark: bool) -> None:
    c = resolve("amber", dark)
    for name, pair in AMBER.items():
        want = _color(pair[1 if dark else 0], dark)
        assert all(abs(x - y) < 1e-6 for x, y in zip(c[name], want, strict=True)), f"{name} differs from the mock-up in {'dark' if dark else 'light'}"


def test_the_default_theme_id_is_amber() -> None:
    from plexiac import settings
    assert settings.DEFAULTS["default_theme"] == "amber"


def test_the_css_has_no_layouts_and_no_manual_mode_override() -> None:
    text = CSS.read_text(encoding="utf-8")
    assert "data-layout" not in text and "layouts" not in text
    assert ":has(" not in text and 'meta[name="color-scheme"]' not in text


def test_type_and_spacing_steps_are_tokens() -> None:
    root = next(d for sels, d in _rules() if sels == [":root"] and "--fs-1" in d)
    assert [root[f"--fs-{i}"] for i in range(1, 6)] == ["13px", "15px", "17px", "22px", "44px"]
    assert [root[f"--space-{i}"] for i in range(1, 8)] == ["4px", "8px", "12px", "16px", "24px", "32px", "48px"]
    assert (root["--fw-1"], root["--fw-2"]) == ("400", "600")


@pytest.mark.parametrize("theme", [t.id for t in THEMES])
def test_every_theme_supplies_the_full_token_set(theme: str) -> None:
    env = _env(theme)
    for token in TOKENS:
        assert f"--{token}" in env, f"{theme} lacks --{token}"
