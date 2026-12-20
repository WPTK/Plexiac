"""The colour themes the appearance picker offers. The colours themselves live in static/css/tokens.css;
tests/test_themes.py checks that this list and the CSS agree and that every theme meets the contrast targets."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Theme:
    id: str
    name: str


THEMES: tuple[Theme, ...] = (
    Theme("amber", "Amber"),
    Theme("cobalt", "Cobalt"),
    Theme("violet", "Violet"),
    Theme("graphite", "Graphite"),
    Theme("slate", "Slate"),
    Theme("midnight", "Midnight"),
    Theme("forest", "Forest"),
    Theme("teal", "Teal"),
    Theme("mint", "Mint"),
    Theme("lime", "Lime"),
    Theme("gold", "Gold"),
    Theme("tangerine", "Tangerine"),
    Theme("coral", "Coral"),
    Theme("crimson", "Crimson"),
    Theme("rose", "Rose"),
    Theme("magenta", "Magenta"),
    Theme("plum", "Plum"),
    Theme("indigo", "Indigo"),
    Theme("sky", "Sky"),
    Theme("coffee", "Coffee"),
    Theme("sand", "Sand"),
    Theme("paper", "Paper"),
    Theme("mono", "Mono"),
    Theme("contrast", "High contrast"),
)

LAYOUTS: tuple[Theme, ...] = (
    Theme("rows", "Rows"),
    Theme("cards", "Cards"),
    Theme("panels", "Panels"),
)

THEME_IDS = frozenset(t.id for t in THEMES)
LAYOUT_IDS = frozenset(t.id for t in LAYOUTS)
