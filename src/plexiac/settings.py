"""Settings a user can change at runtime. Stored as JSON values in the meta table; defaults live here."""
from __future__ import annotations

import builtins
import json
import sqlite3
from typing import Any, cast

from plexiac.models import READER_SETTING

DEFAULTS: dict[str, Any] = {
    # indexing
    "scene_gap_ms": 6000,              # a silence longer than this separates scenes; phrases cannot match across it
    "strip_sdh": False,                # remove sound descriptions and speaker labels when indexing
    "prefer_sdh": False,
    "subtitle_languages": ["en"],       # read these, first one preferred (subtitles/langs.py)
    # search
    "near_distance": 12,               # "all words close together" fallback: how many tokens apart
    "rank_length_normalisation": 0.15, # BM25 b; low so long films are not penalised against short episodes
    "max_cue_span": 3,                 # a phrase may run across at most this many neighbouring cues
    "index_refresh_s": 5,              # the searcher looks for new index generations at most this often (seconds)
    # plex
    "path_mappings": [],               # [[plex prefix, local prefix], ...]
    # crawler
    "crawler_enabled": True,
    "reading_pace": "normal",          # gentle | normal | fast: the table in crawler/throttle.py has the numbers
    "sessions_poll_s": 20,
    "embedded_lane_enabled": True,     # false: the crawler never reads subtitles inside video files (needs FFmpeg runs)
    # more ways to get text for a title with no usable subtitle track; each runs on this machine, takes a long time and
    # is off until switched on (crawler/readers.py says which of them this version has)
    "read_pictures": False,            # subtitles that are pictures (Blu-ray and DVD), read with text recognition
    "read_captions": False,            # closed captions carried inside the video
    "read_speech": False,              # titles with no subtitles at all, written out from the sound
    # media
    "ffmpeg_workers": 3,               # FFmpeg processes allowed to run at once
    "ffmpeg_threads": 4,               # threads per FFmpeg process (decode, filter, encode)
    "still_timeout_s": 20,
    "clip_timeout_s": 120,
    "cache_cap_mb": 5000,              # frames and renders; saved history is not counted
    "auto_crop": True,                 # remove black bars when detection is confident
    "tonemap": "hable",                # hable | mobius | reinhard
    "still_height": 720,
    "clip_max_s": {"gif": 8, "webp": 10, "mp4": 20},
    "saved_cap_mb": 5000,              # the saved gallery in total; past it the oldest entries are removed to make room
    # web ui: the household theme, written by the server as data-theme on every page
    "default_theme": "amber",
    # network: how this app is reached. The web layer holds these in memory and a change applies at once.
    "allowed_hosts": [],               # extra names the app answers to; numbers and private names always work
    "trusted_proxies": [],             # addresses or ranges whose forwarded headers are believed; empty = this machine only
    "root_path": "",                   # a sub-path a proxy serves the app under, like /plexiac
    # share links (media/links.py): all five must be set, or the feature is off and nothing is sent anywhere
    "links_endpoint": "",              # the bucket's S3 address, https only, no path
    "links_bucket": "",
    "links_key_id": "",
    "links_secret": "",                # write-only: never shown, never returned, never logged
    "links_public_url": "",            # the address that serves the bucket, https only, no path
}
READER_SWITCHES = frozenset(READER_SETTING.values())
LINK_KEYS = ("links_endpoint", "links_bucket", "links_key_id", "links_secret", "links_public_url")
SECRET_KEYS = frozenset({"links_secret"})
NETWORK_KEYS = ("allowed_hosts", "trusted_proxies", "root_path")

GENERATION_KEY = "item_generation"     # bumped when item metadata or the library selection changes
INDEX_GENERATION_KEY = "index_generation"    # bumped when a title is indexed or removed from the index
READING_STARTED_KEY = "reading_started"   # a meta row, not a setting: set once Start reading or Resume has been pressed


def reading_started(con: sqlite3.Connection) -> bool:
    """Has reading been started? An install that was reading before this flag existed counts as started: it has a job the
    crawler has already worked on (any state but pending), or a title it has indexed (a finished install may have no job
    row left to show it). Synced titles alone are not enough: a fresh install has those before Start reading. The flag
    is then written (no migration, so a rollback to the previous image stays possible)."""
    if con.execute("SELECT 1 FROM meta WHERE key = ?", (READING_STARTED_KEY,)).fetchone():
        return True
    worked_on = con.execute("SELECT EXISTS(SELECT 1 FROM job WHERE state != 'pending') "
                            "OR EXISTS(SELECT 1 FROM item WHERE indexed_at IS NOT NULL)").fetchone()[0]
    if not worked_on:
        return False
    mark_reading_started(con)
    return True


def mark_reading_started(con: sqlite3.Connection) -> None:
    con.execute("INSERT INTO meta(key, value) VALUES (?, '1') ON CONFLICT(key) DO NOTHING", (READING_STARTED_KEY,))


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
    if name == "reading_pace":
        from plexiac.crawler.throttle import PACE_NAMES
        if value not in PACE_NAMES:
            raise ValueError("Reading pace must be Gentle, Normal or Fast.")
    if name == "default_theme":
        from plexiac.web import themes
        if value not in themes.THEME_IDS:
            raise ValueError(f"{name} must be one of: {', '.join(sorted(themes.THEME_IDS))}.")
    value = cast(Any, value)                  # the membership checks above narrowed its type
    if name in READER_SWITCHES and value:
        from plexiac.crawler.readers import readers_available
        if next(lane for lane, key in READER_SETTING.items() if key == name) not in readers_available():
            raise ValueError("This version cannot read titles this way yet.")
    if name == "subtitle_languages":
        from plexiac.subtitles.langs import CODES, in_order
        if not value or not builtins.all(x in CODES for x in value):
            raise ValueError("Choose a language.")
        return list(in_order(value))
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
        return list(parse(",".join(value), strict=True))
    if name == "root_path":
        from plexiac import config
        return config.normalise_root_path(value)
    if name in LINK_KEYS:
        from plexiac.media import links
        return links.check_setting(name, value)
    return value


def set(con: sqlite3.Connection, name: str, value: Any) -> None:
    value = validate(name, value)
    con.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("setting:" + name, json.dumps(value)))


def all(con: sqlite3.Connection) -> dict[str, Any]:
    """Every setting and its value. A write-only secret is never in the answer: `<name>_set` says whether one is stored,
    so no page and no API response built from this can show it."""
    out = dict(DEFAULTS)
    for key, value in con.execute("SELECT key, value FROM meta WHERE key LIKE 'setting:%'"):
        name = key[len("setting:"):]
        if name in DEFAULTS:       # a stored value for a setting that no longer exists (default_layout) is ignored
            out[name] = json.loads(value)
    for name in SECRET_KEYS:
        out[name + "_set"] = bool(out.pop(name))
    return out


def generation(con: sqlite3.Connection) -> int:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (GENERATION_KEY,)).fetchone()
    return int(row[0]) if row else 0


def generations(con: sqlite3.Connection) -> tuple[int, int]:
    """(item generation, index generation), read in one statement."""
    found = {k: int(v) for k, v in con.execute("SELECT key, value FROM meta WHERE key IN (?, ?)",
                                               (GENERATION_KEY, INDEX_GENERATION_KEY))}
    return found.get(GENERATION_KEY, 0), found.get(INDEX_GENERATION_KEY, 0)


def _bump(con: sqlite3.Connection, key: str) -> None:
    con.execute("INSERT INTO meta(key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1",
                (key,))


def bump_generation(con: sqlite3.Connection) -> None:
    """Item metadata or the library selection changed: the search facets are loaded again."""
    _bump(con, GENERATION_KEY)


def bump_index_generation(con: sqlite3.Connection) -> None:
    """A title was indexed or removed from the index: cached matches are dropped and only the columns an index write
    changes are read again (see index/facets.py)."""
    _bump(con, INDEX_GENERATION_KEY)
