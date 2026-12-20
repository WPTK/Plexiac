"""Files that ship inside the package."""
from __future__ import annotations

from pathlib import Path

_FONTS = Path(__file__).parent / "fonts"
FONT_FILES = {"anton": "Anton-Regular.ttf", "noto": "NotoSans-Regular.ttf"}


def font_path(name: str) -> Path:
    """Path of a bundled font (`anton` or `noto`). Raises KeyError for any other name."""
    return _FONTS / FONT_FILES[name]
