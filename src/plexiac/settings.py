"""Settings a user can change at runtime. Stored as JSON values in the meta table; defaults live here."""
from __future__ import annotations

import builtins
import json
import sqlite3
from typing import Any

DEFAULTS: dict[str, Any] = {
    # indexing
    "scene_gap_ms": 6000,              # a silence longer than this separates scenes; phrases cannot match across it
    "strip_sdh": False,                # remove sound descriptions and speaker labels when indexing
    "prefer_sdh": False,
    # search
    "near_distance": 12,               # "all words close together" fallback: how many tokens apart
    "rank_length_normalisation": 0.15, # BM25 b; low so long films are not penalised against short episodes
    "max_cue_span": 3,                 # a phrase may run across at most this many neighbouring cues
    "index_refresh_s": 5,              # the searcher looks for new index generations at most this often (seconds)
    # plex
    "path_mappings": [],               # [[plex prefix, local prefix], ...]
    # crawler
    "crawler_enabled": True,
    "slow_at_streams": 1,
    "pause_at_streams": 3,
    "pause_on_transcode": True,
    "slow_readrate": 16,               # read speed while slowed, as a multiple of real time
    "idle_workers": 2,
    "quiet_hours": [],                 # ["18:00-23:30", ...]: the embedded lane does not run in these ranges
    "sessions_poll_s": 20,
    "embedded_lane_enabled": True,     # false: the crawler never reads subtitles inside video files (needs FFmpeg runs)
    # media
    "ffmpeg_workers": 3,               # FFmpeg processes allowed to run at once
    "ffmpeg_threads": 4,               # decoder threads per process
    "still_timeout_s": 20,
    "clip_timeout_s": 120,
    "cache_cap_mb": 5000,              # frames and renders; saved history is not counted
    "auto_crop": True,                 # remove black bars when detection is confident
    "tonemap": "hable",                # hable | mobius | reinhard
    "still_height": 720,
    "clip_max_s": {"gif": 8, "webp": 10, "mp4": 20},
    "saved_cap_mb": 2000,              # the saved gallery in total; saving is refused beyond it
    # web ui: the household theme, written by the server as data-theme on every page
    "default_theme": "amber",
    # network: how this app is reached. The web layer holds these in memory and a change applies at once.
    "allowed_hosts": [],               # extra names the app answers to; numbers and private names always work
    "trusted_proxies": [],             # addresses or ranges whose forwarded headers are believed; empty = this machine only
    "root_path": "",                   # a sub-path a proxy serves the app under, like /plexiac
    # time: the household's zone, an IANA name like America/New_York. Empty until the first visit to Settings fills it
    # in from the browser; empty means the server's own clock (UTC in the image). "At night" is read in this zone.
    "time_zone": "",
}
NETWORK_KEYS = ("allowed_hosts", "trusted_proxies", "root_path")

GENERATION_KEY = "item_generation"     # bumped whenever items or the index change; caches watch it


def get(con: sqlite3.Connection, name: str) -> Any:
    row = con.execute("SELECT value FROM meta WHERE key = ?", ("setting:" + name,)).fetchone()
    if row is not None:
        return json.loads(row[0])
    if name not in DEFAULTS:
        raise KeyError(name)
    return DEFAULTS[name]


# name -> (smallest, largest) for numbers. A bound is a plain-language promise: the message names it.
BOUNDS: dict[str, tuple[float, float]] = {
    "scene_gap_ms": (0, 3_600_000),
    "near_distance": (1, 100),
    "rank_length_normalisation": (0, 1),
    "max_cue_span": (1, 10),
    "index_refresh_s": (0, 3600),
    "slow_at_streams": (0, 50),
    "pause_at_streams": (1, 50),
    "slow_readrate": (1, 1000),
    "idle_workers": (1, 16),
    "sessions_poll_s": (1, 3600),
    # media: the media code clamps what it reads to these same bounds (media/knobs.py)
    "ffmpeg_workers": (1, 8),
    "ffmpeg_threads": (1, 16),
    "still_timeout_s": (5, 120),
    "clip_timeout_s": (10, 600),
    "cache_cap_mb": (100, 200_000),
    "still_height": (90, 1080),
    "saved_cap_mb": (50, 200_000),
}
CLIP_FORMATS = ("gif", "webp", "mp4")
CLIP_MAX_S = (1, 60)
MEDIA_INTEGERS = frozenset({"ffmpeg_workers", "ffmpeg_threads", "cache_cap_mb",
                            "still_height", "saved_cap_mb"})


def validate(name: str, value: Any) -> Any:
    """The value to store, or TypeError (wrong kind of value) / ValueError (right kind, not allowed) with a plain
    message. Every setting is checked here so no caller can store something that breaks search or the crawler."""
    if name not in DEFAULTS:
        raise KeyError(name)
    default = DEFAULTS[name]
    if type(value) is not type(default) and not (isinstance(value, int | float) and isinstance(default, int | float)
                                                 and not isinstance(default, bool) and not isinstance(value, bool)):
        raise TypeError(f"{name} expects {type(default).__name__}")
    if isinstance(default, int) and not isinstance(default, bool):
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f"{name} must be a whole number.")
        value = int(value)
    if name in BOUNDS:
        low, high = BOUNDS[name]
        if not low <= value <= high:
            raise ValueError(f"{name} must be between {low:g} and {high:g}.")
    if name in MEDIA_INTEGERS and isinstance(value, float) and value != int(value):
        raise ValueError(f"{name} must be a whole number.")
    if name == "tonemap":
        from plexiac.media.chains import CURVES
        if value not in CURVES:
            raise ValueError(f"tonemap must be one of {', '.join(sorted(CURVES))}.")
    if name == "clip_max_s":
        low, high = CLIP_MAX_S
        ok = (isinstance(value, dict) and builtins.set(value) == builtins.set(CLIP_FORMATS)
              and builtins.all(type(v) in (int, float) and low <= v <= high for v in value.values()))
        if not ok:
            raise ValueError(f"clip_max_s needs gif, webp and mp4, each a number of seconds between {low} and {high}.")
    if name == "quiet_hours":
        if not isinstance(value, list) or not builtins.all(isinstance(x, str) for x in value):
            raise ValueError("quiet_hours expects a list of ranges like 22:00-06:00.")
        from plexiac.crawler.throttle import parse_range
        for text in value:
            parse_range(text)      # ValueError with a plain message
    if name == "default_theme":
        from plexiac.web import themes
        if value not in themes.THEME_IDS:
            raise ValueError(f"{name} must be one of: {', '.join(sorted(themes.THEME_IDS))}.")
    if name == "tonemap":
        from plexiac.media.chains import CURVES
        if value not in CURVES:
            raise ValueError(f"tonemap must be one of: {', '.join(sorted(CURVES))}.")
    if name == "clip_max_s":
        low, high = CLIP_MAX_S
        if builtins.set(value) != builtins.set(CLIP_FORMATS) or not builtins.all(
                isinstance(v, int | float) and not isinstance(v, bool) and low <= v <= high for v in value.values()):
            raise ValueError(f"clip_max_s needs a number of seconds from {low} to {high} for each of "
                             f"{', '.join(CLIP_FORMATS)}.")
    if name == "path_mappings":
        ok = isinstance(value, list) and builtins.all(
            isinstance(m, list | tuple) and len(m) == 2 and builtins.all(isinstance(x, str) and x.strip() for x in m)
            for m in value)
        if not ok:
            raise ValueError("path_mappings expects a list of [Plex folder, folder here] pairs, both filled in.")
        return [[a.strip(), b.strip()] for a, b in value]
    if name in ("allowed_hosts", "trusted_proxies"):
        if not isinstance(value, list) or not builtins.all(isinstance(x, str) for x in value):
            raise ValueError("Enter names separated by commas.")
        from plexiac import config
        parse = config.parse_allowed_hosts if name == "allowed_hosts" else config.parse_trusted_proxies
        return list(parse(",".join(value)))
    if name == "time_zone":
        value = value.strip()
        if value:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError, OSError):
                raise ValueError("That time zone is not known. Use a name like America/New_York.") from None
        return value
    if name == "root_path":
        from plexiac import config
        return config.normalise_root_path(value)
    return value


def cross_check(values: dict[str, Any], changed: builtins.set[str] | frozenset[str] = frozenset()) -> tuple[str, str] | None:
    """Rules that involve more than one setting, on the full set of values as they would be stored. Returns
    (the field to blame, a plain message) or None. The field is a changed one when there is one to choose."""
    if values["slow_at_streams"] > values["pause_at_streams"]:
        field = "slow_at_streams" if "slow_at_streams" in changed or "pause_at_streams" not in changed else "pause_at_streams"
        return field, ("slow_at_streams must not be more than pause_at_streams: "
                       "file reading cannot be slowed after indexing has already paused.")
    return None


def set(con: sqlite3.Connection, name: str, value: Any) -> None:
    value = validate(name, value)
    con.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("setting:" + name, json.dumps(value)))


def all(con: sqlite3.Connection) -> dict[str, Any]:
    out = dict(DEFAULTS)
    for key, value in con.execute("SELECT key, value FROM meta WHERE key LIKE 'setting:%'"):
        name = key[len("setting:"):]
        if name in DEFAULTS:       # a stored value for a setting that no longer exists (default_layout) is ignored
            out[name] = json.loads(value)
    return out


def generation(con: sqlite3.Connection) -> int:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (GENERATION_KEY,)).fetchone()
    return int(row[0]) if row else 0


def bump_generation(con: sqlite3.Connection) -> None:
    con.execute("INSERT INTO meta(key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1",
                (GENERATION_KEY,))
