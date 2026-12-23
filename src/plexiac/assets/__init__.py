"""Files that ship inside the package."""
from __future__ import annotations

from pathlib import Path

_FONTS = Path(__file__).parent / "fonts"
FONT_FILES = {
    "anton": "Anton-Regular.ttf",
    "noto": "NotoSans-Regular.ttf",
    "noto-arabic": "NotoSansArabic-Regular.ttf",
    "noto-hebrew": "NotoSansHebrew-Regular.ttf",
    "noto-emoji": "NotoEmoji-Regular.ttf",
}


def font_path(name: str) -> Path:
    """Path of a bundled font (a key of FONT_FILES). Raises KeyError for any other name."""
    return _FONTS / FONT_FILES[name]


def font_chain(primary: str) -> list[str]:
    """Every bundled face in drawing order: the primary first, then the others in FONT_FILES order.

    A character is drawn by the first face in the chain that has a glyph for it. Raises KeyError for an unknown primary.
    """
    if primary not in FONT_FILES:
        raise KeyError(primary)
    return [primary, *(name for name in FONT_FILES if name != primary)]
