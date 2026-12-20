"""Media settings as the media code reads them: always inside the bounds `settings.validate` enforces.

A value stored by an older version (or edited by hand) may be outside them; reading it here clamps it, or falls back
to the default when it is the wrong kind, so a bad stored value can neither stop start-up nor lift a cap.
"""
from __future__ import annotations

import math
import sqlite3
from typing import Any

from plexiac import settings
from plexiac.media.chains import CURVES


def _number(value: Any, low: float, high: float, default: float, whole: bool) -> float:
    if type(value) not in (int, float):
        return default
    try:
        if not math.isfinite(value):
            return default
        value = min(max(value, low), high)
        return round(value) if whole else value
    except (OverflowError, ValueError):     # an integer too large for a float
        return default


def clamp(name: str, value: Any) -> Any:
    """`value` as a safe setting `name`; the default when it is not usable at all. Never raises."""
    try:
        return _clamp(name, value)
    except Exception:
        return settings.DEFAULTS[name]


def _clamp(name: str, value: Any) -> Any:
    default = settings.DEFAULTS[name]
    if name in settings.BOUNDS:
        low, high = settings.BOUNDS[name]
        return _number(value, low, high, default, name in settings.MEDIA_INTEGERS)
    if name == "tonemap":
        return value if isinstance(value, str) and value in CURVES else default
    if name == "auto_crop":
        return value if isinstance(value, bool) else default
    if name == "clip_max_s":
        low, high = settings.CLIP_MAX_S
        raw = value if isinstance(value, dict) else {}
        return {fmt: _number(raw.get(fmt), low, high, default[fmt], False) for fmt in settings.CLIP_FORMATS}
    return value


def get(con: sqlite3.Connection, name: str) -> Any:
    """One media setting, clamped."""
    try:
        raw = settings.get(con, name)
    except ValueError:                      # stored text that is not JSON
        raw = None
    return clamp(name, raw)
