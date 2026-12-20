"""Settings a user can change at runtime. Stored as JSON values in the meta table; defaults live here."""
from __future__ import annotations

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
}

GENERATION_KEY = "item_generation"     # bumped whenever items or the index change; caches watch it


def get(con: sqlite3.Connection, name: str) -> Any:
    row = con.execute("SELECT value FROM meta WHERE key = ?", ("setting:" + name,)).fetchone()
    if row is not None:
        return json.loads(row[0])
    if name not in DEFAULTS:
        raise KeyError(name)
    return DEFAULTS[name]


def set(con: sqlite3.Connection, name: str, value: Any) -> None:
    if name not in DEFAULTS:
        raise KeyError(name)
    if type(value) is not type(DEFAULTS[name]) and not (isinstance(value, int | float) and isinstance(DEFAULTS[name], int | float) and not isinstance(DEFAULTS[name], bool)):
        raise TypeError(f"{name} expects {type(DEFAULTS[name]).__name__}")
    con.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("setting:" + name, json.dumps(value)))


def all(con: sqlite3.Connection) -> dict[str, Any]:
    out = dict(DEFAULTS)
    for key, value in con.execute("SELECT key, value FROM meta WHERE key LIKE 'setting:%'"):
        out[key[len("setting:"):]] = json.loads(value)
    return out


def generation(con: sqlite3.Connection) -> int:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (GENERATION_KEY,)).fetchone()
    return int(row[0]) if row else 0


def bump_generation(con: sqlite3.Connection) -> None:
    con.execute("INSERT INTO meta(key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1",
                (GENERATION_KEY,))
