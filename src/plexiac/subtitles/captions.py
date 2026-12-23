"""Read the closed captions carried inside a video stream, with the FFmpeg that is already in the image.

Captions (EIA-608, and 708 where FFmpeg exposes it) ride inside the video packets, so FFmpeg's video decoder has to
decode every frame to hand them over. The route is the `movie` source filter with its `subcc` output. That filter opens
the media inside the filter graph, where the whitelists `media.runner.guard` puts before `-i` do not apply: a playlist
or concat script renamed to a video extension would be followed to other files. So the whole command is built in ONE
function (`filter_graph`), and it is safe only with all three parts together:

1. the demuxer is forced (`f=`) from a fixed table of container to demuxer name, every entry of which is on
   `runner.MEDIA_FORMATS`; the content of the file never chooses it, and an unknown container is refused before any
   process starts;
2. `format_opts` carries both whitelists, in the one quoted form that FFmpeg applies to both (any other form silently
   applies the first pair only), so even a nested open is held to them;
3. the file is given through a symbolic link with a random name, in a private folder of its own, and the process runs
   in that folder, so the graph holds a bare name and the real path (colons, commas, quotes, brackets) never needs
   escaping. The folder and link are removed in `finally`.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from plexiac.media.admission import captions_mb
from plexiac.media.runner import MEDIA_FORMATS, PROTOCOLS, communicate_tail, ffmpeg_argv, spawn_low_priority

if TYPE_CHECKING:
    from plexiac.crawler.readers import ReadNow, ReadOpts


class CaptionsError(RuntimeError):
    """The captions cannot be read from this file; the message says why in plain words."""


# Plex's container name -> the FFmpeg demuxer it is read with. Every value must be on `MEDIA_FORMATS`
# (tests/test_subtitles_captions.py). Never add hls, dash or concat: they name other files. `mov` is safe because
# external data references are off by default.
DEMUXERS: dict[str, str] = {
    "mkv": "matroska", "matroska": "matroska", "webm": "matroska",
    "mp4": "mov", "m4v": "mov", "mov": "mov",
    "ts": "mpegts", "mpegts": "mpegts", "m2ts": "mpegts", "mts": "mpegts",
    "mpeg": "mpeg", "mpg": "mpeg", "vob": "mpeg",
    "m2v": "mpegvideo", "mpegvideo": "mpegvideo",
    "avi": "avi", "asf": "asf", "wmv": "asf", "flv": "flv",
}
MAX_HEIGHT = 1080            # a larger picture takes too long to decode here
POLL_S = 5.0                 # how often a running read asks whether someone started watching
KILL_GRACE_S = 2.0


def demuxer_for(container: Any) -> str:
    name = DEMUXERS.get(str(container or "").strip().lower())
    if name is None:
        raise CaptionsError("Closed captions cannot be read from this kind of file.")
    return name


def filter_graph(link_name: str, demuxer: str, threads: int) -> str:
    """The `movie` graph. The only place it is written; see the module text for why all three parts are needed."""
    if demuxer not in MEDIA_FORMATS.split(",") or demuxer in ("hls", "concat", "dash"):
        raise CaptionsError("Closed captions cannot be read from this kind of file.")
    opts = f"protocol_whitelist={PROTOCOLS.replace(',', chr(92) + ',')}\\:format_whitelist={demuxer}"
    return f"movie={link_name}:f={demuxer}:dec_threads={max(1, threads)}:format_opts='{opts}'[out0+subcc]"


def build_command(ffmpeg: str, link_name: str, demuxer: str, now: ReadNow) -> list[str]:
    """The argument list (never a shell string). `-readrate` before the input slows reading; `dec_threads` in the
    graph is the thread control (`-threads` does not reach the filter's decoder). `-c:s text`, not `srt`: the srt
    encoder wraps every cue in font and position markup."""
    rate = ["-readrate", str(now.readrate)] if now.readrate is not None else []
    return ffmpeg_argv(ffmpeg, [*rate, "-f", "lavfi", "-i", filter_graph(link_name, demuxer, now.threads),
                                "-map", "0:s:0", "-c:s", "text", "-f", "srt", "pipe:1"])


def _slower(new: ReadNow, old: ReadNow) -> bool:
    rate = new.readrate is not None and (old.readrate is None or new.readrate < old.readrate)
    return rate or new.threads < old.threads


async def _stop(proc: asyncio.subprocess.Process, done: asyncio.Future) -> None:
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    await asyncio.wait({done}, timeout=KILL_GRACE_S)


async def _run(argv: list[str], cwd: str, started: ReadNow, opts: ReadOpts, deadline: float) -> bytes | None:
    """One FFmpeg run. Returns its output, or None when the allowed pace dropped meanwhile (the caller starts again at
    the new pace). Killed on timeout and on cancellation."""
    proc = await spawn_low_priority(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                    stderr=asyncio.subprocess.PIPE, cwd=cwd)
    done = asyncio.ensure_future(communicate_tail(proc))
    try:
        while True:
            finished, _ = await asyncio.wait({done}, timeout=min(POLL_S, max(0.01, deadline - time.monotonic())))
            if finished:
                break
            if time.monotonic() >= deadline:
                await _stop(proc, done)
                raise TimeoutError("reading the captions took too long")
            if _slower(opts.now(), started):
                await _stop(proc, done)
                return None
    except BaseException:
        await _stop(proc, done)
        raise
    out, err = done.result()
    if proc.returncode != 0:
        raise CaptionsError(f"ffmpeg exited with {proc.returncode}: {err.decode(errors='replace').strip()[-300:]}")
    return out


def _lines(block: str) -> tuple[str, str, list[str]] | None:
    parts = block.strip().split("\n")
    if len(parts) < 2 or "-->" not in parts[1]:
        return None
    start, _, end = parts[1].partition("-->")
    return start.strip(), end.strip(), [p.strip() for p in parts[2:] if p.strip()]


def merge_roll_up(srt: bytes) -> bytes:
    """Roll-up captions show the last line again in the next cue (`A`, then `A` over `B`). A line a cue shares with
    the end of the cue before it is dropped, and a cue left with nothing lengthens the one before it, so a person
    searching does not meet every line twice."""
    cues: list[list] = []
    shown: list[str] = []               # the lines the cue before showed, as FFmpeg gave them (not what was kept)
    for block in srt.decode("utf-8", errors="replace").replace("\r\n", "\n").split("\n\n"):
        got = _lines(block)
        if got is None:
            continue
        start, end, lines = got
        before, shown = shown, lines
        if cues:
            shared = next((k for k in range(min(len(before), len(lines)), 0, -1) if before[-k:] == lines[:k]), 0)
            lines = lines[shared:]
            if not lines:
                cues[-1][1] = end
                continue
        cues.append([start, end, lines])
    return "".join(f"{i}\n{s} --> {e}\n" + "\n".join(t) + "\n\n" for i, (s, e, t) in enumerate(cues, 1)).encode("utf-8")


async def read_captions(deps: Any, path: Path, track: dict, opts: ReadOpts) -> bytes:
    """The captions of one file as SRT bytes. `track` carries the title's media facts as `media` (container, height)."""
    media = track.get("media") or {}
    demuxer = demuxer_for(media.get("container"))
    if (media.get("height") or 0) > MAX_HEIGHT:
        raise CaptionsError("The picture is too large to decode here, so its captions are not read.")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise CaptionsError("ffmpeg was not found on PATH")
    left = opts.timeout_s          # FFmpeg's running time: waiting for memory and a stopped run are not counted
    folder = tempfile.mkdtemp(prefix="plexiac-cc-")         # private (owner only), never in or beside the media folder
    name = f"cc{secrets.token_hex(8)}"
    link = Path(folder) / name
    try:
        try:
            os.symlink(path, link)
        except OSError as exc:
            raise CaptionsError(f"Could not open the file for reading captions: {exc.strerror or exc}") from exc
        while True:
            threads = opts.now().threads              # weighed and run with the same count

            async def read(threads: int = threads, left: float = left) -> tuple[bytes | None, float]:
                began = time.monotonic()
                now = dataclasses.replace(opts.now(), threads=threads)     # the rate is asked when the child starts
                out = await _run(build_command(ffmpeg, name, demuxer, now), folder, now, opts, began + left)
                return out, time.monotonic() - began

            out, took = await opts.room.beside(captions_mb(threads), read)
            left -= took
            if out is not None:
                return merge_roll_up(out)
    finally:
        with contextlib.suppress(OSError):
            link.unlink()
        shutil.rmtree(folder, ignore_errors=True)
