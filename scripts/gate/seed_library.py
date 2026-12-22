"""Seed a data directory with a library that points at the gate fixtures. Runs INSIDE the product image.

    python /tmp/gate/seed_library.py --media /media --data /data

No Plex server is involved. One item per fixture is written with the same row layout the app's demo library uses
(`plexiac.demo`), the path mapping points at the mounted media, and the subtitle fixture is indexed through the
app's own embedded-subtitle ingest (`extract_embedded` then `parse` then `index_item`, the crawler's own steps).
The optional readers' fixtures are left out (see `first_seed_files`). Prints one JSON line: item ids by file name, plus
what the ingest produced.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from plexiac import db, demo
from plexiac.models import Cue
from plexiac.subtitles.extract import extract_embedded
from plexiac.subtitles.parse import parse


async def ingest(path: Path, stream_index: int) -> list[Cue]:
    data = await extract_embedded(path, stream_index, readrate=None, timeout_s=120)   # the crawler's own call
    return parse(data, "srt")


def first_seed_files(manifest: dict) -> list[dict]:
    """The fixtures every earlier step runs on. The optional readers' fixtures (tagged "reader") are added later, by
    seed_readers.py, so no earlier step sees them."""
    return [f for f in sorted(manifest["files"], key=lambda x: x["name"]) if "reader" not in f["tags"]]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--media", type=Path, required=True)
    ap.add_argument("--data", type=Path, required=True)
    a = ap.parse_args()
    manifest = json.loads((a.media / "manifest.json").read_text(encoding="utf-8"))
    specs: list[demo.Spec] = []
    ingest_report: dict[str, int] = {}
    for f in first_seed_files(manifest):
        spec = demo.Spec(len(specs), "movie", Path(f["name"]).stem.replace("_", " "), year=2020)
        spec.file = f["name"]
        spec.duration_ms = int(f["duration"] * 1000)
        spec.hdr = "HDR" if any(t in f["tags"] for t in ("hdr10", "hlg")) else "SDR"
        spec.media = {"container": Path(f["name"]).suffix[1:], "size": f["bytes"], "file": f"{demo.PLEX_PREFIX}/{f['name']}",
                      "video_codec": f["codec"], "width": f["width"], "height": f["height"]}
        if f["field_order"] not in ("progressive", "unknown"):
            spec.media["scan_type"] = "interlaced"
        if f["sar"] not in ("1:1", "N/A", "0:1"):
            num, _, den = f["sar"].partition(":")
            spec.media["pixel_aspect"] = f"{int(num) / int(den):.3f}"
        for track in f["subtitles"]:
            if track["codec"] in ("subrip", "srt"):
                spec.cues = asyncio.run(ingest(a.media / f["name"], track["index"]))
                ingest_report[f["name"]] = len(spec.cues)
            else:   # the other track goes through the same path, so a broken ASS conversion shows up here
                ingest_report[f"{f['name']}#{track['codec']}"] = len(asyncio.run(ingest(a.media / f["name"], track["index"])))
        specs.append(spec)
    a.data.mkdir(parents=True, exist_ok=True)
    for stale in ("plexiac.db", "plexiac.db-wal", "plexiac.db-shm"):
        (a.data / stale).unlink(missing_ok=True)
    con = db.open_database(a.data / "plexiac.db")
    try:
        demo._write(con, specs, a.media)
        con.execute("UPDATE item SET sub_source = 'embedded' WHERE n_cues > 0")
        con.commit()
        ids = {row["file"]: row["id"] for row in
               ({"file": json.loads(r["media"])["file"].rsplit("/", 1)[-1], "id": r["id"]} for r in con.execute("SELECT id, media FROM item"))}
    finally:
        con.close()
    print(json.dumps({"items": ids, "ingest": ingest_report}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
