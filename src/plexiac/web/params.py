"""The one set of bounded number types every route in the web package uses.

SQLite stores 64-bit integers and a larger value raises OverflowError, which used to surface as a 500. Every number a
client can send (path, query, form, JSON body) is bounded here, where the route declares it, so an out-of-range value is
answered 422 with the normal error page. The bound is far above anything real (2^31 - 1 milliseconds is 24 days) and
far below the point where `t * 1000` or `page * page_size` could overflow.
"""
from __future__ import annotations

from typing import Annotated

from pydantic import Field

MAX_INT = 2**31 - 1
# Form keys that carry a row number (`map_plex_12`, `ptext-3`) match `\d{1,3}`: at most three digits.

#: Any whole number a client sends; routes keep their own meaning checks (>= 1, within 50 and so on) on top.
Whole = Annotated[int, Field(ge=-MAX_INT, le=MAX_INT)]


def whole_or_none(value: object) -> int | None:
    """A form value as a whole number, None when it is missing, not a number or outside the allowed range."""
    try:
        number = int(str(value))
    except (TypeError, ValueError):
        return None
    return number if -MAX_INT <= number <= MAX_INT else None


# ---- the `params` of a saved entry ----------------------------------------------------------------------------------
# What a saved entry remembers so the editor can reopen it as it was. An upload may carry only these keys. Entries
# made before `caption`, `position` and `size` existed stay valid: every key is optional.

MAX_PARAMS_CHARS = 4096
PARAM_KEYS = frozenset({"t", "start", "end", "panels", "caption", "position", "size", "format", "sound"})
FORMATS = ("gif", "webp", "mp4")
POSITIONS = ("top", "bottom")
SIZES = ("small", "medium", "large")
MAX_PANELS = 4
MAX_CAPTION = 300


def is_ms(value: object) -> bool:
    """A whole number of milliseconds a saved entry may hold."""
    return type(value) is int and 0 <= value <= MAX_INT


_ms = is_ms


def saved_params_problem(params: object) -> str | None:
    """Why `params` cannot be stored, or None. The message names the part that is wrong."""
    if not isinstance(params, dict):
        return "it must be a JSON object."
    for key in params:
        if key not in PARAM_KEYS:
            return f"'{key}' is not a setting a saved item keeps."
    for key in ("t", "start", "end"):
        if key in params and not _ms(params[key]):
            return f"'{key}' must be a whole number of milliseconds."
    if "caption" in params and not (isinstance(params["caption"], str) and len(params["caption"]) <= MAX_CAPTION):
        return f"'caption' must be text of at most {MAX_CAPTION} characters."
    if "position" in params and params["position"] not in POSITIONS:
        return "'position' must be top or bottom."
    if "size" in params and params["size"] not in SIZES:
        return "'size' must be small, medium or large."
    if "format" in params and params["format"] not in FORMATS:
        return "'format' must be gif, webp or mp4."
    if "sound" in params and type(params["sound"]) is not bool:
        return "'sound' must be true or false."
    if "panels" in params:
        panels = params["panels"]
        if not isinstance(panels, list) or len(panels) > MAX_PANELS:
            return f"'panels' must be a list of at most {MAX_PANELS} panels."
        if not all(isinstance(p, dict) and _ms(p.get("t")) for p in panels):
            return "every panel needs a whole-number 't'."
        for panel in panels:
            if set(panel) - {"t", "caption"}:
                return "a panel keeps only 't' and 'caption'."
            if "caption" in panel and not (isinstance(panel["caption"], str) and len(panel["caption"]) <= MAX_CAPTION):
                return f"a panel's 'caption' must be text of at most {MAX_CAPTION} characters."
    return None


def scene_time(params: object) -> int | None:
    """The moment the scene link should open at (milliseconds), 0 when the entry names none, None when a stored value
    is malformed. Rows saved before the check may hold anything, so this never raises."""
    if not isinstance(params, dict):
        return None
    for key in ("t", "start"):
        if key in params:
            return params[key] if _ms(params[key]) else None
    panels = params.get("panels")
    if panels:
        first = panels[0] if isinstance(panels, list) else None
        t = first.get("t") if isinstance(first, dict) else None
        return t if _ms(t) else None
    return 0
