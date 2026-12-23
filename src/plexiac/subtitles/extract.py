"""Extract one embedded subtitle stream with ffmpeg, entirely in memory."""
from __future__ import annotations

import asyncio
import contextlib
import shutil
import threading
import time
from pathlib import Path

from plexiac.media.chains import input_threads, output_threads
from plexiac.media.runner import ffmpeg_argv

# The one switch for the piped read. On, a Matroska or MPEG-TS file is read by this module in large pieces and fed to
# FFmpeg on standard input, instead of FFmpeg reading it in its own small reads (slow on a network share).
PIPED_READ = True
PIECE = 4 * 1024 * 1024   # bytes per read and per write; small reads are what is slow on a share
_HEAD = 400               # bytes looked at to recognise the container
_EBML = b"\x1a\x45\xdf\xa3"


class ExtractError(RuntimeError):
    """ffmpeg is missing or could not read the stream."""


def container_of(head: bytes) -> str | None:
    """FFmpeg's name for a container that can be read in order from the front ("matroska" or "mpegts"), else None.
    MP4 and MOV keep their index at the end and FFmpeg must seek there, so they (and everything unknown) stay on the
    direct read."""
    if head.startswith(_EBML):
        return "matroska"
    for offset in (0, 4):   # 188-byte packets, or 192-byte packets with a 4-byte time stamp in front
        step = 188 + offset
        if len(head) > offset + 2 * step and all(head[offset + k * step] == 0x47 for k in range(3)):
            return "mpegts"
    return None


def build_command(ffmpeg: str, path: Path, stream_index: int, readrate: float | None, *,
                  container: str | None = None) -> list[str]:
    """The argument list (never a shell string). The media is only an input; output goes to stdout.
    With `container` the input is standard input, read as that one named format; the path never reaches FFmpeg."""
    args = ["-readrate", str(readrate)] if readrate is not None else []
    source = ["-f", container, "-i", "pipe:0"] if container else ["-i", str(path)]
    return ffmpeg_argv(ffmpeg, [*args, *input_threads(1), *source, "-map", f"0:{stream_index}", "-c:s", "srt",
                                *output_threads(1), "-f", "srt", "pipe:1"])


class _Source:
    """The media file, opened read-only on the first read and closed exactly once, even if a read is still running
    in a worker thread when the caller gives up (close waits for that read)."""

    def __init__(self, path: Path):
        self.path, self.closed = path, False
        self._file = None
        self._lock = threading.Lock()

    def head(self) -> bytes:
        with self._lock:
            return self._open().read(_HEAD)

    def read(self) -> bytes:
        with self._lock:
            return b"" if self.closed else self._open().read(PIECE)

    def _open(self):
        if self._file is None:
            self._file = open(self.path, "rb", buffering=0)  # noqa: SIM115  read-only; closed by close()
        return self._file

    def close(self) -> None:
        with self._lock:
            self.closed = True
            if self._file is not None:
                self._file.close()


class _PipeFailed(Exception):
    """The piped read did not work (the file could not be read, or FFmpeg refused the piped input)."""


async def _feed(source: _Source, stdin: asyncio.StreamWriter) -> None:
    """Write the file to FFmpeg's standard input, then close it. An early exit of FFmpeg is not an error here:
    its return code decides. A failed read of the file is: raised, so the caller does not trust a short result."""
    try:
        while piece := await asyncio.to_thread(source.read):
            stdin.write(piece)
            await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        return
    finally:
        with contextlib.suppress(OSError):
            stdin.close()


async def _collect(proc: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
    """Output and errors until the process ends. Not `communicate()`: that closes standard input at once."""
    out, err, _ = await asyncio.gather(proc.stdout.read(), proc.stderr.read(), proc.wait())  # pyright: ignore[reportOptionalMemberAccess] - spawned with pipes
    return out, err


async def _run(cmd: list[str], source: _Source | None, timeout_s: float) -> bytes:
    """Run one FFmpeg, killing it (and stopping the feeder, closing the file) on timeout and on cancellation."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.PIPE if source else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    feeder = asyncio.create_task(_feed(source, proc.stdin)) if source else None  # pyright: ignore[reportArgumentType] - stdin is a pipe whenever there is a source
    try:
        try:
            out, err = await asyncio.wait_for(_collect(proc), timeout_s)
        except BaseException:
            proc.kill()
            await _collect(proc)   # reap it and close its pipes
            raise
        finally:
            if feeder is not None:
                feeder.cancel()
                results = await asyncio.gather(feeder, return_exceptions=True)
    finally:
        if source is not None:
            await asyncio.to_thread(source.close)
    # Any failure of the reading, whatever its kind, means FFmpeg may have been given only part of the file and may
    # still have exited cleanly with the lines it found. (A cancelled feeder is not a failure: FFmpeg had finished.)
    if source is not None and isinstance(results[0], Exception) and not isinstance(
            results[0], (BrokenPipeError, ConnectionResetError)):
        raise _PipeFailed(str(results[0]))
    if proc.returncode != 0:
        message = f"ffmpeg exited with {proc.returncode}: {err.decode(errors='replace').strip()[-300:]}"
        raise (_PipeFailed(message) if source is not None else ExtractError(message))
    return out


async def extract_embedded(path: Path, stream_index: int, *, readrate: float | None, timeout_s: float) -> bytes:
    """Return the stream as SRT bytes. `readrate` slows reading (times real time) while someone is watching.
    The process is killed on timeout (TimeoutError) and on cancellation. Matroska and MPEG-TS files are fed to FFmpeg
    in large pieces; if that does not work the file is read directly, as before (the error then comes from there)."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise ExtractError("ffmpeg was not found on PATH")
    deadline = time.monotonic() + timeout_s
    if PIPED_READ:
        source = _Source(path)
        try:
            container = container_of(await asyncio.to_thread(source.head))
        except OSError:
            container = None   # unreadable: the direct read reports it
        finally:
            await asyncio.to_thread(source.close)
        if container is not None:
            try:
                return await _run(build_command(ffmpeg, path, stream_index, readrate, container=container),
                                  _Source(path), timeout_s)
            except _PipeFailed:
                pass
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return await _run(build_command(ffmpeg, path, stream_index, readrate), None, remaining)
