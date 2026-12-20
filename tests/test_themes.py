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
TOKENS = ["bg", "surface", "field", "line", "text", "muted", "accent", "on-accent", "accent-text", "mark-bg",
          "mark-fg", "nav", "danger", "ok", "warn", "focus"]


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


PAIRS_45 = [("text", "bg"), ("text", "surface"), ("text", "field"), ("muted", "bg"), ("muted", "surface"),
            ("muted", "field"), ("on-accent", "accent"), ("accent-text", "bg"), ("accent-text", "surface"),
            ("mark-fg", "mark-bg"), ("danger", "bg"), ("danger", "surface"), ("ok", "bg"), ("warn", "bg"),
            ("text", "nav"), ("muted", "nav")]
PAIRS_3 = [("line", "bg"), ("line", "surface"), ("line", "field"), ("focus", "bg"), ("focus", "surface")]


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
    assert not failures, f"{theme} ({'dark' if dark else 'light'}): " + "; ".join(failures)


def test_amber_is_the_default_seed_row() -> None:
    root = next(d for sels, d in _rules() if sels == [":root"] and "--ah" in d)
    amber = next(d for sels, d in _rules() if ':root[data-theme="amber"]' in sels)
    for seed in ("--ah", "--ac", "--al", "--ad", "--nc"):
        assert float(root[seed]) == float(amber[seed])
