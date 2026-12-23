"""Add the optional readers' titles to a running gate container. Runs INSIDE the product container (`docker exec`).

    python /tmp/gate/seed_readers.py --media /media --data /data

The readers' fixtures (the manifest entries tagged "reader") are not in the first seed, so every earlier step runs on the
library it always ran on. Here they become a library of their own through the app's own sync: a stand-in for the Plex
client hands `sync_library` one item per fixture, and the sync decides the track, the reader and the job exactly as it does
for a real library (`choose_track`, `with_audio`, then the fingerprint and the job row). Nothing here picks a reader.

The gate has no Plex server, so the connection stored is an address nothing listens on. The crawler needs an address to
start; with nobody to ask about playback it reads slowly ("Plex is out of sight"), which is a state the product supports.
shortcut: no fake Plex server; upgrade only if a step must see the crawler react to a stream.

Prints one JSON line: item ids by file name and the lane each title's job was queued on (null: no job).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from plexiac import db, demo
from plexiac.models import PlexItem, SubtitleTrack
from plexiac.plex import connection
from plexiac.plex.sync import sync_library
from plexiac.subtitles.select import english_audio_index

LIBRARY_KEY = "gate-readers"
NOWHERE = "http://127.0.0.1:9"          # the discard port: connection refused at once


def item_from(f: dict, number: int) -> PlexItem:
    """One manifest entry as Plex would describe it: tracks as streams of the file, closed captions as a flag."""
    tracks = [SubtitleTrack(stream_id=str(t["index"]), codec=t["codec"], language=t["language"], title=None, forced=False,
                            hearing_impaired=False, key=None, index=t["index"], external=False) for t in f["subtitles"]]
    plex_path = f"{demo.PLEX_PREFIX}/{f['name']}"
    audio = english_audio_index([{"streamType": 2, "index": a["index"], "languageCode": a.get("language") or ""}
                                 for a in f.get("audio", [])])
    media = {"container": Path(f["name"]).suffix[1:], "size": f["bytes"], "file": plex_path, "video_codec": f["codec"],
             "width": f["width"], "height": f["height"], "audio_index": audio}
    return PlexItem(rating_key=f"gate-reader-{number}", library_key=LIBRARY_KEY, kind="movie",
                    title=Path(f["name"]).stem.replace("_", " "), year=2020, duration_ms=int(f["duration"] * 1000),
                    resolution="SD", file=plex_path, file_size=f["bytes"], media=media, subtitle_tracks=tracks,
                    has_closed_captions="closed-captions" in f["tags"])


class StandIn:
    """The one call `sync_library` makes of a Plex client."""

    def __init__(self, items: list[PlexItem]) -> None:
        self._items = items

    async def items(self, library_key: str, kind: str, page_size: int = 500):
        for item in self._items:
            yield item


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--media", type=Path, required=True)
    ap.add_argument("--data", type=Path, required=True)
    a = ap.parse_args()
    manifest = json.loads((a.media / "manifest.json").read_text(encoding="utf-8"))
    files = [f for f in sorted(manifest["files"], key=lambda x: x["name"]) if "reader" in f["tags"]]
    con = db.connect(a.data / "plexiac.db")
    try:
        row = con.execute("SELECT id FROM library WHERE plex_key = ?", (LIBRARY_KEY,)).fetchone()
        if row is None:
            with db.transaction(con):
                lib = con.execute("INSERT INTO library(plex_key, title, kind, enabled, locations, path_ok) VALUES (?, 'Readers', "
                                  "'movie', 1, ?, 1)", (LIBRARY_KEY, json.dumps([demo.PLEX_PREFIX]))).lastrowid
        else:
            lib = row["id"]
        asyncio.run(sync_library(con, StandIn([item_from(f, n) for n, f in enumerate(files)]), lib))  # pyright: ignore[reportArgumentType] - a stand-in for Plex; lib is set either way
        connection.save(con, NOWHERE, "gate", {"name": "gate"})
        ids = {r["rating_key"]: r["id"] for r in con.execute("SELECT id, rating_key FROM item WHERE library_id = ?", (lib,))}
        jobs = {r["item_id"]: r["lane"] for r in con.execute("SELECT item_id, lane FROM job")}
        out = {"items": {f["name"]: ids.get(f"gate-reader-{n}") for n, f in enumerate(files)}}
        out["jobs"] = {name: jobs.get(i) for name, i in out["items"].items()}
    finally:
        con.close()
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
