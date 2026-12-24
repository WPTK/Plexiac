"""Helpers shared by the crawler and web tests: rows to put in the database, and fakes for the other modules."""
from __future__ import annotations

import json
import sqlite3
import time

from plexiac.models import Cue


def add_library(con: sqlite3.Connection, title: str = "Example Films", kind: str = "movie") -> int:
    return con.execute("INSERT INTO library(plex_key, title, kind) VALUES (?, ?, ?)",
                       (f"key-{title}", title, kind)).lastrowid


def add_item(con: sqlite3.Connection, library_id: int, title: str, *, lane: str | None = "api", state: str = "pending",
             source: str | None = None, priority: int = 0, track: dict | None = None, file: str = "/m/a.mkv",
             gone: int = 0, show: str | None = None) -> int:
    detail = json.dumps({"track": track or {"key": "/k/1", "index": 2, "codec": "srt", "external": True}})
    item_id = con.execute(
        "INSERT INTO item(rating_key, library_id, kind, title, show_title, sub_state, sub_source, media, sub_detail, gone) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (f"rk-{title}", library_id, "episode" if show else "movie", title, show, state, source,
         json.dumps({"file": file}), detail, gone)).lastrowid
    if lane:
        con.execute("INSERT INTO job(item_id, lane, priority, updated_at) VALUES (?, ?, ?, ?)",
                    (item_id, lane, priority, int(time.time())))
    return item_id


class FakeClient:
    def __init__(self, sessions: list[dict] | None = None):
        self.sessions_list = sessions or []
        self.fetched: list[str] = []
        self.cpu: float | None = None

    async def sessions(self) -> list[dict]:
        return self.sessions_list

    async def host_cpu(self) -> float | None:
        return self.cpu

    async def subtitle_bytes(self, stream_key: str) -> bytes:
        self.fetched.append(stream_key)
        return b"data"

    async def libraries(self) -> list[dict]:
        return [{"key": "1", "title": "Example Films", "kind": "movie", "locations": ["/m"]}]


class FakeEngine:
    pass


class FakeDeps:
    """Stands in for subtitles, index and plex.sync. `fail_for` makes extraction raise for those items' files."""

    def __init__(self, fail: bool = False, cues: list[Cue] | None = None):
        self.fail = fail
        self.cues = [Cue(0, 0, 1000, "hello")] if cues is None else cues
        self.indexed: list[int] = []
        self.vocab_calls = 0
        self.extract_calls: list[tuple] = []

    def parse(self, data, codec=None, *, strip_sdh=False):
        if self.fail:
            raise ValueError("bad file")
        return self.cues

    async def extract_embedded(self, path, index, *, readrate, timeout_s):
        self.extract_calls.append((path, index, readrate))
        return b"data"

    async def file_streams(self, path):
        return []

    def index_item(self, con, engine, item_id, cues, *, gap_ms):
        self.indexed.append(item_id)

    def refresh_vocab(self, con, engine):
        self.vocab_calls += 1
        return 0

    def local_path(self, cfg, mappings, plex_path, library_locations=()):
        from pathlib import Path
        return Path(plex_path)

    def deps(self):
        from plexiac.crawler.worker import Deps
        return Deps(self.parse, self.extract_embedded, self.index_item, self.refresh_vocab,
                    lambda con: FakeEngine(), self.local_path, self.file_streams)
