#!/usr/bin/env python3
"""Build a demo data directory: invented shows and films, invented subtitles, generated video, no Plex server.

    python scripts/demo_library.py --data-dir ./demo-data [--episodes 3] [--from-dir ./my-clips]

Then serve it with `python scripts/screenshots.py` or point `PLEXIAC_DATA_DIR` at it. With --from-dir the folder holds
video files with a .srt (or .<lang>.srt) of the same base name and an optional films.json describing them by base name:
{"name": {"title", "year", "genres", "directors", "studio", "credit", "show", "episodes": [{"title", "start", "end"}]}}.
A film with "episodes" (seconds) is cut into parts by stream copy and shown as a show; nothing is re-encoded.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from plexiac import demo


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--episodes", type=int, default=3, help="episodes per season (default 3)")
    parser.add_argument("--from-dir", type=Path, default=None, help="use real video files with sidecar .srt files")
    args = parser.parse_args()
    summary = demo.build(args.data_dir, episodes=args.episodes, from_dir=args.from_dir)
    print(f"Built {summary['items']} items with {summary['cues']} lines of dialogue in {args.data_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
