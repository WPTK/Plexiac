"""Extract one embedded subtitle stream with ffmpeg, entirely in memory."""
from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from plexiac.media.chains import input_threads, output_threads
from plexiac.media.runner import ffmpeg_argv


class ExtractError(RuntimeError):
    """ffmpeg is missing or could not read the stream."""


def build_command(ffmpeg: str, path: Path, stream_index: int, readrate: float | None) -> list[str]:
    """The argument list (never a shell string). The media is only an input; output goes to stdout."""
    args = ["-readrate", str(readrate)] if readrate is not None else []
    return ffmpeg_argv(ffmpeg, [*args, *input_threads(1), "-i", str(path), "-map", f"0:{stream_index}", "-c:s", "srt",
                                     *output_threads(1), "-f", "srt", "pipe:1"])


async def extract_embedded(path: Path, stream_index: int, *, readrate: float | None, timeout_s: float) -> bytes:
    """Return the stream as SRT bytes. `readrate` slows reading (times real time) while someone is watching.
    The process is killed on timeout (TimeoutError) and on cancellation."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise ExtractError("ffmpeg was not found on PATH")
    proc = await asyncio.create_subprocess_exec(
        *build_command(ffmpeg, path, stream_index, readrate),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except BaseException:
        proc.kill()
        await proc.communicate()   # reap it and close its pipes
        raise
    if proc.returncode != 0:
        raise ExtractError(f"ffmpeg exited with {proc.returncode}: {err.decode(errors='replace').strip()[-300:]}")
    return out
