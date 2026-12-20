"""The only place that starts FFmpeg: worker limit, queue limit, single flight, timeout and cancellation."""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field

TAIL_BYTES = 2048
KILL_GRACE_S = 2.0
WINDOWS_BELOW_NORMAL = 0x00004000

_FFMPEG_PREFIX = ["-nostdin", "-hide_banner", "-loglevel", "error"]
_FFPROBE_PREFIX = ["-hide_banner", "-loglevel", "error"]   # ffprobe has no -nostdin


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
    def __init__(self, workers: int, queue_limit: int = 24, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe"):
        if workers < 1:
            raise ValueError("workers must be at least 1")
        self.workers = workers
        self.queue_limit = queue_limit
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self._sem = asyncio.Semaphore(workers)
        self._flights: dict[str, _Flight] = {}
        self._pending = 0     # started runs that have not got a worker yet
        self._running = 0
        self._counts = {"completed": 0, "failed": 0, "cancelled": 0}

    def stats(self) -> dict:
        return {"running": self._running, "waiting": self._pending, **self._counts}

    async def run(self, args: list[str], *, timeout_s: float, cancel: asyncio.Event | None = None,
                  key: str | None = None, capture_stdout: bool = False, low_priority: bool = True,
                  on_start: Callable[[int], None] | None = None) -> bytes:
        """Run ffmpeg with `args`. Returns stdout when asked for, else b"".

        `on_start(pid)` is called once the process exists (only for the caller that started a shared run);
        the benchmark uses it to sample the process's memory.
        """
        return await self._submit(self.ffmpeg, _FFMPEG_PREFIX, args, timeout_s, cancel, key, capture_stdout, low_priority,
                                  on_start)

    async def probe_json(self, args: list[str], *, timeout_s: float = 15) -> dict:
        """Run ffprobe with JSON output and return the parsed document."""
        out = await self._submit(self.ffprobe, _FFPROBE_PREFIX, ["-of", "json", *args], timeout_s, None, None, True, True,
                                 None)
        return json.loads(out)

    async def _submit(self, binary: str, prefix: list[str], args: list[str], timeout_s: float,
                      cancel: asyncio.Event | None, key: str | None, capture_stdout: bool, low_priority: bool,
                      on_start: Callable[[int], None] | None) -> bytes:
        flight = self._flights.get(key) if key else None
        if flight is None:
            if self._running + self._pending >= self.workers + self.queue_limit:
                raise Busy("the FFmpeg queue is full")
            flight = _Flight(key)
            self._pending += 1
            flight.task = asyncio.ensure_future(
                self._execute(flight, [binary, *prefix, *args], args, timeout_s, capture_stdout, low_priority, on_start))
            flight.task.add_done_callback(lambda t: t.cancelled() or t.exception())   # mark the error as seen
            if key:
                self._flights[key] = flight
        return await self._wait(flight, cancel)

    async def _wait(self, flight: _Flight, cancel: asyncio.Event | None) -> bytes:
        """Wait for the run or for this caller's cancel event. The last caller to leave stops the process."""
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

    async def _acquire(self, stop: asyncio.Event) -> None:
        """Take a worker slot unless `stop` fires first."""
        acquire = asyncio.ensure_future(self._sem.acquire())
        stopped = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait({acquire, stopped}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopped.cancel()
        if stop.is_set():
            if acquire.done() and not acquire.cancelled():
                self._sem.release()
            acquire.cancel()
            raise Cancelled("cancelled while waiting for a worker")

    async def _execute(self, flight: _Flight, cmd: list[str], args: list[str], timeout_s: float,
                       capture_stdout: bool, low_priority: bool, on_start: Callable[[int], None] | None) -> bytes:
        try:
            try:
                await self._acquire(flight.stop)
            finally:
                self._pending -= 1
            self._running += 1
            try:
                out = await self._spawn(flight, cmd, args, timeout_s, capture_stdout, low_priority, on_start)
            finally:
                self._running -= 1
                self._sem.release()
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
                     capture_stdout: bool, low_priority: bool, on_start: Callable[[int], None] | None) -> bytes:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
            stderr=subprocess.PIPE, **_process_kwargs(low_priority))
        if low_priority:
            _lower_priority(proc.pid)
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
            raise FFmpegError(proc.returncode, tail, _redact(cmd))
        return out or b""
