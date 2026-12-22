"""Times reading one embedded subtitle track directly and through the piped read, and compares the text.

    python bench/subtitle_pipe_bench.py PATH [--stream N] [--repeat 3] [--readrate X]

Run it inside the shipped container against one real file. It prints numbers and yes or no only: seconds for each
read, the speed-up, and whether the text of the two results is identical. No title, line or file name is printed.
The file is only read. With no --stream it uses the first text subtitle stream FFmpeg lists (bitmap tracks cannot
become SRT). The repeats leave the file in the operating system's cache, so for a cold-read figure use --repeat 1
on a file not read recently.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

from plexiac.media.runner import ffprobe_argv
from plexiac.subtitles import extract
from plexiac.subtitles.parse import parse

TEXT_CODECS = ("subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text")


def first_subtitle_stream(path: Path) -> int | None:
    cmd = ffprobe_argv("ffprobe", ["-select_streams", "s", "-show_entries", "stream=index,codec_name", "-of", "json",
                                   "-i", str(path)])
    out = subprocess.run(cmd, capture_output=True, check=False, timeout=120).stdout
    streams = json.loads(out or b"{}").get("streams") or []
    return next((s["index"] for s in streams if s.get("codec_name") in TEXT_CODECS), None)


async def timed(path: Path, stream: int, piped: bool, readrate: float | None) -> tuple[float, bytes]:
    extract.PIPED_READ = piped
    start = time.perf_counter()
    data = await extract.extract_embedded(path, stream, readrate=readrate, timeout_s=3600)
    return time.perf_counter() - start, data


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("path", type=Path)
    ap.add_argument("--stream", type=int)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--readrate", type=float)
    args = ap.parse_args()
    stream = args.stream if args.stream is not None else first_subtitle_stream(args.path)
    if stream is None:
        print("text_subtitle_stream=no")
        return 1
    with open(args.path, "rb") as f:
        container = extract.container_of(f.read(400))
    print(f"container={container or 'other'}  piped_used={'yes' if container else 'no'}")
    direct, piped, same = [], [], True
    reference = None
    for i in range(args.repeat):
        for mode in ((False, True) if i % 2 == 0 else (True, False)):   # alternate so neither always runs cold
            try:
                seconds, data = await timed(args.path, stream, mode, args.readrate)
            except (extract.ExtractError, TimeoutError):   # the message may carry the file's path: print nothing of it
                print("ok=no")
                extract.PIPED_READ = True
                return 1
            (piped if mode else direct).append(seconds)
            text = [c.text for c in parse(data, "srt")]
            reference = text if reference is None else reference
            same = same and text == reference
    extract.PIPED_READ = True
    d, p = statistics.median(direct), statistics.median(piped)
    print("direct_s=" + " ".join(f"{s:.2f}" for s in direct))
    print("piped_s=" + " ".join(f"{s:.2f}" for s in piped))
    print(f"median_direct_s={d:.2f}  median_piped_s={p:.2f}  speedup={d / p:.2f}")
    print(f"same_text={'yes' if same else 'no'}  adopt={'yes' if container and same and d / p >= 1.3 else 'no'}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
