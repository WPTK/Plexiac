"""The only place that starts FFmpeg: memory-weighted admission, queue limit, single flight, timeout and cancellation."""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import subprocess
import sys
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from plexiac.media.admission import DEFAULT_BUDGET_MB, PROBE_MB, Admission

TAIL_BYTES = 2048
KILL_GRACE_S = 2.0
WINDOWS_BELOW_NORMAL = 0x00004000

_FFMPEG_PREFIX = ["-nostdin", "-hide_banner", "-loglevel", "error"]
_FFPROBE_PREFIX = ["-hide_banner", "-loglevel", "error"]   # ffprobe has no -nostdin

# What an input may make FFmpeg open. Both are per-input options (FFmpeg 7.1 resets them after each `-i`), so `guard`
# puts them before every input, never once at the front.
#  -protocol_whitelist: a media file reaches the network or another file only through a protocol. Local files and
#    pipes are all the app reads; this refuses http, tcp, data, subfile, concat: and the rest for every nested open
#    (HLS and DASH segments, playlist entries) as well as the input itself.
#  -format_whitelist: names the demuxers the input may use, whatever its extension or content says. Containers that
#    reference other files (HLS, DASH, concat scripts, image sequences, SDP) are not on the list, so a playlist
#    renamed `.mkv` is refused outright. The mov family's external data references are off by default (`enable_drefs`).
PROTOCOLS = "file,pipe"
# Every single-file video container FFmpeg can demux and that cannot name another file or an address. Left off on
# purpose: hls, dash, concat, image2, image2pipe, sdp, rtp, rtsp, imf, dvdvideo, avisynth, vobsub, webm_dash_manifest,
# ffmetadata (they reference other files or open addresses) and the audio-only, subtitle-only and image-pipe demuxers.
MEDIA_FORMATS = ",".join((
    "matroska,webm", "mov", "mp4", "m4a", "3gp", "3g2", "mj2",                       # the Matroska and mov families
    "mpegts", "mpegtsraw", "mpeg", "mpegvideo", "avi", "asf", "asf_o", "ogg", "flv", "live_flv",
    "rm", "mxf", "dv", "nut", "wtv", "gxf", "lxf", "ty", "pva", "nsv", "nuv", "swf", "ivf", "thp", "bink", "smk",
    "yuv4mpegpipe", "mjpeg", "mjpeg_2000", "dnxhd",                                  # containers and intra-frame files
    "h261", "h263", "h264", "hevc", "vvc", "evc", "av1", "obu", "m4v", "vc1", "vc1test", "cavsvideo", "avs2", "avs3",
    "dirac"))                                                                        # raw elementary streams
IMAGE_FORMATS = "image2,png_pipe"       # the palette and the caption overlay
SYNTHETIC_FORMATS = "lavfi"             # start-up self-test source


def guard(args: list[str]) -> list[str]:
    """`args` with the protocol and demuxer whitelists in front of every `-i`. The only place they are added."""
    out: list[str] = []
    for i, arg in enumerate(args):
        if arg == "-i" and i + 1 < len(args):
            forced = args[i - 1] if i >= 2 and args[i - 2] == "-f" else ""
            if forced == "lavfi":
                formats = SYNTHETIC_FORMATS
            elif args[i + 1].lower().endswith(".png"):
                formats = IMAGE_FORMATS
            else:
                formats = MEDIA_FORMATS
            out += ["-protocol_whitelist", PROTOCOLS, "-format_whitelist", formats]
        out.append(arg)
    return out


def ffmpeg_argv(binary: str, args: list[str]) -> list[str]:
    """The full FFmpeg command line: the one function every FFmpeg start goes through."""
    return [binary, *_FFMPEG_PREFIX, *guard(args)]


def ffprobe_argv(binary: str, args: list[str]) -> list[str]:
    return [binary, *_FFPROBE_PREFIX, *guard(args)]


class Cancelled(Exception):
    """The caller's cancel event fired, or every caller of a shared run went away."""


class Busy(Exception):
    """Too many runs are waiting; the API answers 429."""


class FFmpegError(Exception):
    """A run failed. `stderr_tail` is the last 2 kB of stderr and `cmd` the arguments, both with input paths removed.

    A timeout is reported the same way, with returncode -1, so callers that fall back on failure need one except.
    """

    def __init__(self, returncode: int, stderr_tail: str, cmd: list[str]):
        self.returncode = returncode
        self.stderr_tail = stderr_tail
        self.cmd = cmd
        super().__init__(f"ffmpeg failed with code {returncode}: {stderr_tail.strip()[-300:]}")


def _redact(args: list[str]) -> list[str]:
    """Replace every `-i` argument; media paths only ever appear there."""
    out: list[str] = []
    hide = False
    for arg in args:
        out.append("<input>" if hide else arg)
        hide = arg == "-i"
    return out


def _scrub(text: str, args: list[str]) -> str:
    """FFmpeg repeats the input path in its messages; drop it, in either slash style."""
    for path in (b for a, b in itertools.pairwise(args) if a == "-i"):
        for form in {path, path.replace("\\", "/"), path.replace("/", "\\")}:
            text = text.replace(form, "<input>")
    return text


def _process_kwargs(low_priority: bool) -> dict:
    """Spawn arguments. Windows lowers the priority at creation; elsewhere `_lower_priority` does it after the spawn,
    because `preexec_fn` runs between fork and exec and is unsafe in a process with threads."""
    if low_priority and sys.platform == "win32":
        return {"creationflags": WINDOWS_BELOW_NORMAL}
    return {}


def _lower_priority(pid: int) -> None:
    """Niceness 10 for a running child on POSIX; a failure is ignored (the render is just not deprioritised)."""
    if sys.platform != "win32":
        with contextlib.suppress(OSError, AttributeError):
            os.setpriority(os.PRIO_PROCESS, pid, 10)


async def spawn_low_priority(*argv: str, low_priority: bool = True, **kwargs: Any) -> asyncio.subprocess.Process:
    """Start a child process below normal priority. The one place a process is started and deprioritised: the FFmpeg
    runner uses it, and so does every reader of the crawler that starts a child of its own."""
    proc = await asyncio.create_subprocess_exec(*argv, **kwargs, **_process_kwargs(low_priority))
    if low_priority:
        _lower_priority(proc.pid)
    return proc


STDERR_KEEP = 4096


async def communicate_tail(proc: asyncio.subprocess.Process, data: bytes | None = None) -> tuple[bytes, bytes]:
    """`communicate()` for a child that may write without end to stderr: all of stdout, the last `STDERR_KEEP` bytes of
    stderr."""
    tail: deque[int] = deque(maxlen=STDERR_KEEP)

    async def feed() -> None:
        if proc.stdin is None:
            return
        if data is not None:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write(data)
                await proc.stdin.drain()
        proc.stdin.close()      # as communicate() does, with or without data

    async def drain() -> None:
        while chunk := await proc.stderr.read(65536):  # pyright: ignore[reportOptionalMemberAccess] - spawned with a pipe
            tail.extend(chunk[-STDERR_KEEP:])

    _, out, _ = await asyncio.gather(feed(), proc.stdout.read(), drain())  # pyright: ignore[reportOptionalMemberAccess] - spawned with a pipe
    await proc.wait()
    return out, bytes(tail)


async def _stop(proc: asyncio.subprocess.Process) -> None:
    """terminate(), then kill() when it has not exited after the grace period."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), KILL_GRACE_S)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


@dataclass
class _Flight:
    """One process shared by every caller that used the same key."""
    key: str | None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    waiters: int = 0
    task: asyncio.Task | None = None


class Runner:
    def __init__(self, workers: int, queue_limit: int = 24, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                 budget_mb: int = DEFAULT_BUDGET_MB):
        """`workers` is the most processes at once (CPU); `budget_mb` is the memory they may use together."""
        if workers < 1:
            raise ValueError("workers must be at least 1")
        self.workers = workers
        self.queue_limit = queue_limit
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.admission = Admission(budget_mb, workers)
        self._flights: dict[str, _Flight] = {}
        self._pending = 0     # started runs that have not got a worker yet
        self._running = 0
        self._counts = {"completed": 0, "failed": 0, "cancelled": 0}

    def stats(self) -> dict:
        return {"running": self._running, "waiting": self._pending, "memory_mb": self.admission.used_mb,
                **self._counts}

    async def run(self, args: list[str], *, weight_mb: int, timeout_s: float, cancel: asyncio.Event | None = None,
                  key: str | None = None, capture_stdout: bool = False, low_priority: bool = True,
                  on_start: Callable[[int], None] | None = None,
                  on_stderr: Callable[[str], None] | None = None) -> bytes:
        """Run ffmpeg with `args`. Returns stdout when asked for, else b"".

        `weight_mb` is the job's estimated peak (`admission.estimate_mb`); the job starts when it fits the budget.

        `on_start(pid)` is called once the process exists (only for the caller that started a shared run);
        the benchmark uses it to sample the process's memory.

        `on_stderr(tail)` is called with the scrubbed end of FFmpeg's error output when a run that exits 0 wrote some
        (a failed run carries it in the error). Only for the caller that started a shared run.
        """
        return await self._submit(ffmpeg_argv(self.ffmpeg, args), args, weight_mb, timeout_s, cancel, key,
                                  capture_stdout, low_priority, on_start, on_stderr)

    async def probe_json(self, args: list[str], *, timeout_s: float = 15) -> dict:
        """Run ffprobe with JSON output and return the parsed document."""
        probe_args = ["-of", "json", *args]
        out = await self._submit(ffprobe_argv(self.ffprobe, probe_args), probe_args, PROBE_MB, timeout_s, None, None,
                                 True, True, None)
        return json.loads(out)

    async def _submit(self, cmd: list[str], args: list[str], weight_mb: int, timeout_s: float,
                      cancel: asyncio.Event | None, key: str | None, capture_stdout: bool, low_priority: bool,
                      on_start: Callable[[int], None] | None, on_stderr: Callable[[str], None] | None = None) -> bytes:
        flight = self._flights.get(key) if key else None
        if flight is None:
            if self._running + self._pending >= self.workers + self.queue_limit:
                raise Busy("the FFmpeg queue is full")
            flight = _Flight(key)
            self._pending += 1
            flight.task = asyncio.ensure_future(
                self._execute(flight, cmd, args, weight_mb, timeout_s, capture_stdout, low_priority, on_start, on_stderr))
            flight.task.add_done_callback(lambda t: t.cancelled() or t.exception())   # mark the error as seen
            if key:
                self._flights[key] = flight
        return await self._wait(flight, cancel)

    async def _wait(self, flight: _Flight, cancel: asyncio.Event | None) -> bytes:
        """Wait for the run or for this caller's cancel event. The last caller to leave stops the process."""
        assert flight.task is not None  # noqa: S101 - set by _submit before anyone waits
        flight.waiters += 1
        watcher = asyncio.ensure_future(cancel.wait()) if cancel else None
        try:
            await asyncio.wait({flight.task, *([watcher] if watcher else [])}, return_when=asyncio.FIRST_COMPLETED)
            if not flight.task.done():
                raise Cancelled("cancelled by the caller")
            return flight.task.result()
        finally:
            if watcher:
                watcher.cancel()
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.task.done():
                self._forget(flight)
                flight.stop.set()
                await asyncio.wait({flight.task})       # return only once the process is gone, so its files can go too

    def _forget(self, flight: _Flight) -> None:
        if flight.key and self._flights.get(flight.key) is flight:
            del self._flights[flight.key]

    async def _execute(self, flight: _Flight, cmd: list[str], args: list[str], weight_mb: int, timeout_s: float,
                       capture_stdout: bool, low_priority: bool, on_start: Callable[[int], None] | None,
                       on_stderr: Callable[[str], None] | None) -> bytes:
        try:
            try:
                held = await self.admission.acquire(weight_mb, flight.stop)
            finally:
                self._pending -= 1
            if not held:
                raise Cancelled("cancelled while waiting for memory")
            self._running += 1
            try:
                out = await self._spawn(flight, cmd, args, timeout_s, capture_stdout, low_priority, on_start, on_stderr)
            finally:
                self._running -= 1
                self.admission.release(held)
            self._counts["completed"] += 1
            return out
        except Cancelled:
            self._counts["cancelled"] += 1
            raise
        except Exception:
            self._counts["failed"] += 1
            raise
        finally:
            self._forget(flight)

    async def _spawn(self, flight: _Flight, cmd: list[str], args: list[str], timeout_s: float,
                     capture_stdout: bool, low_priority: bool, on_start: Callable[[int], None] | None,
                     on_stderr: Callable[[str], None] | None) -> bytes:
        proc = await spawn_low_priority(
            *cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
            stderr=subprocess.PIPE, low_priority=low_priority)
        if on_start is not None:
            with contextlib.suppress(Exception):      # a faulty observer must not fail the render
                on_start(proc.pid)
        talk = asyncio.ensure_future(proc.communicate())
        stopped = asyncio.ensure_future(flight.stop.wait())
        try:
            await asyncio.wait({talk, stopped}, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
            if not talk.done():
                timed_out = not flight.stop.is_set()
                await _stop(proc)
                await asyncio.gather(talk, return_exceptions=True)      # let the pipes close cleanly
                if not timed_out:
                    raise Cancelled("cancelled while running")
                raise FFmpegError(-1, f"timed out after {timeout_s:g} s", _redact(cmd))
            out, err = talk.result()
        finally:
            stopped.cancel()
            talk.cancel()
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
        if proc.returncode != 0:
            tail = _scrub(err.decode("utf-8", "replace"), args)[-TAIL_BYTES:]
            raise FFmpegError(proc.returncode, tail, _redact(cmd))  # pyright: ignore[reportArgumentType] - the process has ended
        if on_stderr is not None and err.strip():
            on_stderr(_scrub(err.decode("utf-8", "replace"), args)[-TAIL_BYTES:])
        return out or b""
