"""Copy what Plex knows about a library into the item table, cheaply and idempotently.

A second sync of unchanged data writes nothing, so it is safe to run often.
"""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
import posixpath
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import cast

from plexiac import settings
from plexiac.db import transaction
from plexiac.models import PlexItem, TrackChoice
from plexiac.plex.client import PlexClient
from plexiac.subtitles.select import with_audio

SAMPLE_FILES = 5   # how many files check_paths tries per library

# The item columns sync owns. The subtitle columns are decided only when the fingerprint changes.
_META = ("library_id", "kind", "title", "show_title", "season", "episode", "year", "air_date", "duration_ms",
         "added_at", "plex_updated_at", "last_viewed_at", "watched", "facets", "resolution", "hdr", "media", "gone")
_WINDOWS_PATH = re.compile(r"^(?:[A-Za-z]:|[\\/]{2})")


MANY_GONE = 20     # a small library may be emptied on purpose; reading a few titles again costs little


class MostlyGone(Exception):
    """Plex drops the titles of a drive that is offline. Removing them here would throw away days of reading."""

    def __init__(self, n: int):
        super().__init__(f"Plex no longer lists {n:,} titles of one library, more than half of it. They were kept. "
                         "If that is right, press Sync libraries.")


@dataclass
class SyncStats:
    added: int = 0
    changed: int = 0
    gone: int = 0
    unchanged: int = 0


def _facets(item: PlexItem) -> str:
    facets: dict = {"genre": item.genres, "actor": item.actors, "director": item.directors,
                    "collection": item.collections}
    if item.studio:
        facets["studio"] = item.studio
    return json.dumps(facets, sort_keys=True)


def _sub_source(choice: TrackChoice) -> str | None:
    if choice.track is None or choice.state not in ("api", "embedded"):
        return None
    if choice.state == "embedded":
        return "embedded"
    return "sidecar" if choice.track.external else "plex"


def _fingerprint(item: PlexItem, choice: TrackChoice) -> str:
    track = choice.track.stream_id if choice.track else None
    parts = [item.file, item.file_size, track, choice.state]
    if choice.reader:       # only a row a reader is set for: every other row keeps the fingerprint it had before readers
        parts.append(choice.reader)
    if choice.languages:    # likewise: only a foreign row, so that it is decided once more and records them
        parts.append(choice.languages)
    raw = json.dumps(parts)
    return hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()


def _priority(item: PlexItem) -> int:
    """Recently watched or added items first: days since the epoch of the newer of the two dates."""
    return max(item.last_viewed_at or 0, item.added_at or 0) // 86400


async def sync_library(con: sqlite3.Connection, client: PlexClient, library_id: int, *, engine=None, remove=None,
                       choose=None, unattended: bool = False) -> SyncStats:
    """Bring one library's item rows in line with Plex.

    `engine`, `remove` and `choose` default to the real search engine, `index.store.remove_item` and
    `subtitles.select.choose_track`; they are imported here, not at module load, and tests inject fakes.
    An `unattended` sync stops with MostlyGone instead of removing more than half of a library.
    """
    if choose is None:
        from plexiac.subtitles.select import choose_track
        choose = partial(choose_track, languages=settings.get(con, "subtitle_languages"))
    if remove is None:
        from plexiac.index.store import remove_item as remove
    lib = con.execute("SELECT plex_key, kind FROM library WHERE id = ?", (library_id,)).fetchone()
    if lib is None:
        raise KeyError(f"no library {library_id}")
    prefer_sdh = settings.get(con, "prefer_sdh")
    existing = {r["rating_key"]: r for r in con.execute(
        "SELECT id, rating_key, sub_fingerprint, indexed_at, " + ", ".join(_META) + " FROM item WHERE library_id = ?", (library_id,))}  # noqa: S608 - only fixed names from this file are built into the text; values are bound
    stats = SyncStats()
    seen: set[str] = set()
    async for item in client.items(lib["plex_key"], "episode" if lib["kind"] == "show" else "movie"):
        seen.add(item.rating_key)
        choice = with_audio(choose(item.subtitle_tracks, item.has_closed_captions, prefer_sdh), item.media.get("audio_index"))
        values = (library_id, item.kind, item.title, item.show_title, item.season, item.episode, item.year,
                  item.air_date, item.duration_ms, item.added_at, item.updated_at, item.last_viewed_at,
                  int(item.watched), _facets(item), item.resolution, item.hdr, json.dumps(item.media, sort_keys=True), 0)
        fingerprint = _fingerprint(item, choice)
        row = existing.get(item.rating_key)
        redecide = row is None or row["gone"] or row["sub_fingerprint"] != fingerprint
        if row is not None and not redecide and tuple(row[c] for c in _META) == values:
            stats.unchanged += 1
            continue
        with transaction(con):
            if row is None:
                cur = con.execute("INSERT INTO item(rating_key, " + ", ".join(_META) + ") VALUES (?" + ", ?" * len(_META) + ")",  # noqa: S608 - only fixed names from this file are built into the text; values are bound
                                  (item.rating_key, *values))
                item_id = cast(int, cur.lastrowid)  # set by the INSERT above
                stats.added += 1
            else:
                item_id = row["id"]
                con.execute("UPDATE item SET " + ", ".join(f"{c} = ?" for c in _META) + " WHERE id = ?", (*values, item_id))  # noqa: S608 - only fixed names from this file are built into the text; values are bound
                stats.changed += 1
            if redecide:
                if row is not None:
                    # The old text belongs to a track that is gone or changed: out of search in this transaction.
                    # Unconditional, not decided from the snapshot taken at the start of the sync: the crawler may
                    # have indexed the item since, and removing is idempotent.
                    engine = engine if engine is not None else _default_engine(con)
                    remove(con, engine, item_id)
                _decide(con, item_id, item, choice, fingerprint)
            settings.bump_generation(con)
    gone_rows = [r for k, r in existing.items() if k not in seen and not r["gone"]]
    if unattended and len(gone_rows) > MANY_GONE and 2 * len(gone_rows) > sum(not r["gone"] for r in existing.values()):
        raise MostlyGone(len(gone_rows))
    if gone_rows:
        engine = engine if engine is not None else _default_engine(con)
    for row in gone_rows:
        with transaction(con):
            con.execute("UPDATE item SET gone = 1 WHERE id = ?", (row["id"],))
            con.execute("DELETE FROM job WHERE item_id = ?", (row["id"],))
            remove(con, engine, row["id"])  # pyright: ignore[reportArgumentType] - the engine was made above when there are rows
            settings.bump_generation(con)
        stats.gone += 1
    if stats.added or stats.changed or stats.gone:
        con.execute("UPDATE library SET synced_at = ? WHERE id = ?", (int(time.time()), library_id))
    return stats


def _default_engine(con: sqlite3.Connection):
    from plexiac.index.sqlite_engine import SqliteTextIndex
    return SqliteTextIndex(con)


def _decide(con: sqlite3.Connection, item_id: int, item: PlexItem, choice: TrackChoice, fingerprint: str) -> None:
    """Record the subtitle decision and queue the item when there is a track to read, or a reader that can make text.
    A title waiting for a reader keeps the state it was decided to have (the coverage report shows it); its job sits
    pending until the reader's switch is on and the crawler gets to it."""
    lane = choice.reader or (choice.state if choice.state in ("api", "embedded") else None)
    detail = {"state": choice.state, "reason": choice.reason, "track": asdict(choice.track) if choice.track else None}
    if choice.reader:
        detail["reader"] = choice.reader
    if choice.languages:
        detail["languages"] = choice.languages
    con.execute("UPDATE item SET sub_state = ?, sub_source = ?, sub_detail = ?, sub_fingerprint = ? WHERE id = ?",
                ("pending" if lane and not choice.reader else choice.state, _sub_source(choice), json.dumps(detail),
                 fingerprint, item_id))
    con.execute("DELETE FROM job WHERE item_id = ?", (item_id,))
    if lane:
        con.execute("INSERT INTO job(item_id, lane, state, priority, updated_at) VALUES (?, ?, 'pending', ?, ?)",
                    (item_id, lane, _priority(item), int(time.time())))


def _is_windows(path: str) -> bool:
    return bool(_WINDOWS_PATH.match(path)) or "\\" in path


def _norm(path: str) -> str:
    return path.replace("\\", "/").rstrip("/")


def map_path(plex_path: str, mappings: list[tuple[str, str]]) -> Path | None:
    """Translate a path as Plex reports it into a path on this machine, or None when no mapping applies.

    Plex may run on Windows (backslashes, drive letters, case-insensitive) or on a POSIX system. A prefix only
    matches whole path components, and the longest matching prefix wins.
    """
    best: tuple[int, str, str] | None = None
    for plex_prefix, local_prefix in mappings:
        windows = _is_windows(plex_prefix) or _is_windows(plex_path)
        fold: Callable[[str], str] = str.lower if windows else str
        path, prefix = _norm(plex_path), _norm(plex_prefix)
        matches = fold(path) == fold(prefix) or fold(path).startswith(fold(prefix) + "/")
        if matches and (best is None or len(prefix) > best[0]):
            best = (len(prefix), path[len(prefix):].strip("/"), local_prefix)
    if best is None:
        return None
    _, rest, local = best
    return Path(local).joinpath(*[p for p in rest.split("/") if p])


def check_paths(con: sqlite3.Connection, cfg) -> dict[int, bool]:
    """For each library, whether a sample file (or, with no items yet, the folder) can be read from here."""
    mappings = [(a, b) for a, b in settings.get(con, "path_mappings")]
    result: dict[int, bool] = {}
    for lib in con.execute("SELECT id, locations, path_ok FROM library").fetchall():
        rows = con.execute("SELECT json_extract(media, '$.file') AS f FROM item WHERE library_id = ? AND gone = 0 "
                           "AND f IS NOT NULL LIMIT ?", (lib["id"], SAMPLE_FILES)).fetchall()
        locations = json.loads(lib["locations"])
        samples, want_dir = [r["f"] for r in rows], False
        if not samples:
            samples, want_dir = locations, True
        ok = any((path := local_path(cfg, mappings, p, locations)) is not None and _readable(path, want_dir)
                 for p in samples)
        result[lib["id"]] = ok
        if lib["path_ok"] != int(ok):
            con.execute("UPDATE library SET path_ok = ? WHERE id = ?", (int(ok), lib["id"]))
    return result


def _flavour():
    """The path module of this machine: ntpath on Windows, posixpath elsewhere. Containment is decided lexically with
    its normpath and normcase, never by asking the file system (symlinks are not followed)."""
    return ntpath if os.name == "nt" else posixpath


def _lexical(m, text: str) -> str | None:
    """`text` normalised for this machine's flavour, or None for a form that cannot be placed safely: a `..`
    component (either separator), a component that Windows would strip to `.` or `..` ("..." or ".. "), a stream
    suffix ("a.mkv:x") or a drive-relative path ("Z:foo", relative to a directory this program does not know)."""
    if ".." in re.split(r"[\\/]", text):
        return None
    drive, rest = m.splitdrive(text)
    if m is ntpath:
        if drive and rest[:1] not in ("\\", "/") and not drive.startswith(("\\\\", "//")):
            return None
        if ":" in rest:
            return None
        for part in re.split(r"[\\/]", rest):
            if part not in ("", ".") and not part.strip(" ."):
                return None
    return m.normpath(text)


def _within(m, path: str, root: str) -> bool:
    path, root = m.normcase(path), m.normcase(root)
    return path == root or path.startswith(root if root.endswith(m.sep) else root + m.sep)


def path_failure_reason(cfg, mappings: list[tuple[str, str]], library_locations=()) -> str:
    """The plain-words reason for a None from local_path. It names where it looked, never the file's own path."""
    places = ["the media folder", "the path mappings"] + (["the library folders"] if library_locations else [])
    return f"This file is outside {', '.join(places[:-1])} and {places[-1]}."


def local_path(cfg, mappings: list[tuple[str, str]], plex_path: str, library_locations=()) -> Path | None:
    """The one translation from a Plex path to a file on this machine, shared by the crawler and the coverage page.

    The mapped path when a mapping matches, else the Plex path as given (Plex and Plexiac may share paths). A relative
    result lives under the media root. The answer is None for a path with `..` components and for anything outside the
    allowed roots: the media root (when set), every mapping target and, when no mapping matched, the library's own
    folders as Plex reports them (`library_locations`). The check is lexical on the normalised path: a symlinked
    folder under a root is inside it, and nothing is looked up on disk.
    """
    m = _flavour()
    root = getattr(cfg, "media_root", None)
    root_text = str(root) if root else None

    def prepare(text: str) -> str | None:
        norm = _lexical(m, text)
        if norm is None:
            return None
        drive, rest = m.splitdrive(norm)
        if drive or rest[:1] in ("\\", "/") or root_text is None:
            return norm
        return m.normpath(m.join(root_text, norm))

    mapped = map_path(plex_path, mappings)
    path = prepare(str(mapped) if mapped is not None else plex_path)
    if path is None:
        return None
    candidates = [root_text] if root_text else []
    candidates += [target for _, target in mappings]
    if mapped is None:
        candidates += [str(loc) for loc in library_locations]
    allowed = [r for c in candidates if (r := prepare(c)) is not None]
    return Path(path) if any(_within(m, path, r) for r in allowed) else None


def _readable(path: Path, directory: bool) -> bool:
    try:
        if directory:
            return path.is_dir()
        with open(path, "rb") as f:   # read-only, one byte
            f.read(1)
        return True
    except OSError:
        return False
