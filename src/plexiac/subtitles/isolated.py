"""Read a subtitle file in another process, with a hard time limit.

Why: a subtitle file comes from the library, and the reader libraries behind `parse` are not ours. A pattern that takes
quadratic time on one long line holds the interpreter lock for the whole match, so no thread, timeout or `wait_for` in
this process can interrupt it, and the web server on the same process stops answering until it ends. The only limit
that holds is one set from outside: a second process that is stopped by its own process id when the time is up.

How: one kept process (`python -c ... serve`) reads requests from its standard input and answers on its standard
output; a start per file costs about half a second on the server, a request to the kept one a few milliseconds. A
request is framed bytes in, framed JSON cues out (never pickle: the answer comes from the less trusted side). The
process is stopped at the limit, on any failure and at exit, and the next file starts a new one. Nothing is written to
disk, and the process is given only the two pipes, no other open handle of the server.

Limits of the protection: the audit hook below refuses network and program starts by name, which stops a mistake, not
a determined attacker; the container (read-only root, no shell, process and memory limits) is the wall for that."""
from __future__ import annotations

import atexit
import contextlib
import json
import struct
import subprocess
import sys
import threading
from typing import Any

from plexiac.models import Cue

DEFAULT_TARGET = "plexiac.subtitles.parse:parse"

# Time one file may take. A long film's subtitles parse in well under a second here and a few seconds on a slow disk-bound
# container; the quadratic pattern costs about 15 minutes on 1 MB. 15 s is several times the slowest honest file, and short
# enough that a corrupt one does not hold up the queue behind it for long.
PARSE_LIMIT_S = 15.0
# Added to that for every MiB of the file, so a big honest file on a slow processor is not stopped. The worst measured file
# needs 0.4 s per MiB (and short records up to 1.5 s); the largest file gets 63 s.
LIMIT_S_PER_MIB = 3.0
START_LIMIT_S = 30.0          # a cold start imports the readers; it is allowed longer than one file
WATCHDOG_SLACK_S = 5.0        # the process ends itself this long after a request's limit, if the server is gone

# One subtitle file. A long film's text subtitles are well under 1 MB; a heavily typeset ASS file runs to several MB, much
# of it drawing commands. Bigger is refused with a plain reason, not read. Measured at 16 MiB of ASS on four 2020s desktop
# processor cores: short lines 6.4 s and 225 MiB resident (the worst case), typeset 3.4 s and 176 MiB, drawings 0.5 s; at
# 24 MiB of short lines the cues no longer fit MAX_REPLY_BYTES.
MAX_INPUT_BYTES = 16 * 2**20
MAX_REPLY_BYTES = 16 * 2**20  # cues as JSON; the text of a file cannot grow much when cleaned
# The reader's address space (Linux only, which is what the image runs). The input cap does not bound memory: a file of
# very short records makes one object each. Measured at 16 MiB: MicroDVD 597 MiB, TTML 519, SRT 500, against 246 for
# ordinary short ASS lines. A file that needs more fails its own title as too large, and the container keeps its memory.
MAX_CHILD_BYTES = 512 * 2**20


class SubtitleReadError(Exception):
    """The file could not be read; the message is one plain sentence fit for the Status page."""


class ReaderStopped(SubtitleReadError):
    def __init__(self) -> None:
        super().__init__("the file took too long to read.")


class TooLarge(SubtitleReadError):
    def __init__(self) -> None:
        super().__init__("the file is too large to read.")


class ReaderFailed(SubtitleReadError):
    """The reader failed. The message is the plain sentence; `kind` and `detail` are for the log only."""

    def __init__(self, message: str, kind: str = "", detail: str = "") -> None:
        self.kind, self.detail = kind, detail
        super().__init__(message)


_HEADER = struct.Struct(">I")
_BOOT = ("import sys, json\nsys.path[:0] = json.loads(sys.argv[1])\n"
         "from plexiac.subtitles.isolated import serve\nserve(sys.argv[2])")
_DENIED = ("socket.", "subprocess.", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork", "ctypes.")


class _TooBig(Exception):
    pass


def _send(stream: Any, *frames: bytes) -> None:
    for f in frames:
        stream.write(_HEADER.pack(len(f)))
        stream.write(f)
    stream.flush()


def _read_exactly(stream: Any, n: int) -> bytes:
    buf = stream.read(n) if n else b""
    if len(buf) != n:
        raise EOFError
    return buf


def _recv(stream: Any, cap: int) -> bytes | None:
    """One frame, or None at a clean end of the stream."""
    first = stream.read(_HEADER.size)
    if not first:
        return None
    if len(first) != _HEADER.size:
        raise EOFError
    (n,) = _HEADER.unpack(first)
    if n > cap:
        raise _TooBig
    return _read_exactly(stream, n)


# --- the process that reads ---------------------------------------------------------------------------------------------

def _forbid() -> None:
    def hook(event: str, args: tuple) -> None:
        if event.startswith(_DENIED):
            raise PermissionError(f"the reader may not use {event}")
    sys.addaudithook(hook)


def _limit_memory() -> None:
    if sys.platform != "win32":
        import resource
        with contextlib.suppress(OSError, ValueError):     # a lower limit set from outside stays
            resource.setrlimit(resource.RLIMIT_AS, (MAX_CHILD_BYTES, MAX_CHILD_BYTES))


def serve(target: str) -> None:
    """The reader process: answer requests on the standard streams until the server closes them."""
    import faulthandler
    import importlib
    import tracemalloc
    out, inp = sys.stdout.buffer, sys.stdin.buffer
    _limit_memory()
    sys.stdout = sys.stderr           # a stray print must not land in the answer stream
    try:
        module, _, name = target.partition(":")
        reader = getattr(importlib.import_module(module), name)
        _forbid()
    except BaseException as e:      # whatever it was, the server is told and the process ends
        _send(out, json.dumps({"status": "start", "kind": type(e).__name__}).encode(), b"")
        return
    _send(out, b'{"status": "ready"}', b"")
    while True:
        head = _recv(inp, 1 << 16)
        if head is None:
            return
        data = _recv(inp, MAX_INPUT_BYTES)
        req = json.loads(head)
        # the process ends itself if the server that should stop it is gone; the watchdog needs no lock to do so.
        # Without a usable standard error the server's own timer is the only limit.
        with contextlib.suppress(Exception):
            faulthandler.dump_traceback_later(req["limit"] + WATCHDOG_SLACK_S, exit=True, file=sys.__stderr__)  # pyright: ignore[reportArgumentType] - None raises, which is suppressed
        reply: dict[str, Any] = {"status": "ok"}
        body = b""
        cues = None
        if req["trace"]:
            tracemalloc.start()
        try:
            cues = reader(data, req["codec"], strip_sdh=req["strip_sdh"], **({"fps": req["fps"]} if req.get("fps") else {}))
            body = json.dumps([[c.seq, c.start_ms, c.end_ms, c.text] for c in cues],
                              ensure_ascii=False).encode("utf-8", "surrogatepass")
        except MemoryError:
            reply = {"status": "memory"}
        except ValueError as e:
            reply = {"status": "value", "detail": str(e)[:200]}
        except Exception as e:
            reply = {"status": "error", "kind": type(e).__name__, "detail": str(e)[:200]}
        if req["trace"]:
            reply["peak"] = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
        faulthandler.cancel_dump_traceback_later()
        _send(out, json.dumps(reply).encode(), body)
        data = cues = body = None      # the process waits here for the next file: it keeps nothing of this one


# --- the server's side --------------------------------------------------------------------------------------------------

class ParseWorker:
    """One kept reader process, used by one file at a time. `parse` has the signature of `plexiac.subtitles.parse.parse`."""

    def __init__(self, target: str = DEFAULT_TARGET, *, limit_s: float = PARSE_LIMIT_S) -> None:
        self.target = target
        self.limit_s = limit_s
        self.last_pid: int | None = None
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    def parse(self, data: bytes, codec_hint: str | None = None, *, strip_sdh: bool = False,
              fps: float | None = None) -> list[Cue]:
        return self.run(data, codec_hint, strip_sdh, fps=fps)[0]

    def run(self, data: bytes, codec_hint: str | None, strip_sdh: bool, *, trace: bool = False,
            limit_s: float | None = None, fps: float | None = None) -> tuple[list[Cue], int | None]:
        """(cues, peak bytes allocated when `trace`). Raises ValueError for a format nobody recognises, a SubtitleReadError
        for a file that is too large, took too long or broke the reader."""
        if len(data) > MAX_INPUT_BYTES:
            raise TooLarge
        limit = self.limit_s + len(data) / 2**20 * LIMIT_S_PER_MIB if limit_s is None else limit_s
        with self._lock:
            proc = self._proc if self._proc is not None and self._proc.poll() is None else self._start()
            expired = threading.Event()
            timer = threading.Timer(limit, self._expire, (proc, expired))
            timer.daemon = True
            timer.start()
            try:
                request = json.dumps({"codec": codec_hint, "strip_sdh": strip_sdh, "trace": trace, "limit": limit,
                                      "fps": fps}).encode()
                _send(proc.stdin, request, data)
                head, body = _recv(proc.stdout, 1 << 16), _recv(proc.stdout, MAX_REPLY_BYTES)
                if head is None or body is None:
                    raise EOFError
            except _TooBig:
                self._discard(proc)
                raise ReaderFailed("the result was too large to keep.") from None
            except (OSError, EOFError, ValueError):
                self._discard(proc)
                if expired.is_set():
                    raise ReaderStopped from None
                raise ReaderFailed("the reader stopped.") from None
            finally:
                timer.cancel()
        return self._answer(proc, head, body)

    def _answer(self, proc: subprocess.Popen, head: bytes, body: bytes) -> tuple[list[Cue], int | None]:
        reply: Any = {}
        try:
            reply = json.loads(head)
            peak = reply.get("peak")
            if reply["status"] == "memory":
                self._discard(proc)
                raise TooLarge
            if reply["status"] == "value":
                raise ValueError(reply["detail"])
            if reply["status"] == "error":
                raise ReaderFailed("the file is damaged.", str(reply["kind"]), str(reply["detail"]))
            cues = [Cue(int(s), int(a), int(b), str(t)) for s, a, b, t in json.loads(body.decode("utf-8", "surrogatepass"))]
        except (KeyError, TypeError, ValueError) as e:
            if isinstance(e, ValueError) and reply.get("status") == "value":
                raise
            self._discard(proc)
            raise ReaderFailed("the reader gave an answer that made no sense.") from None
        return cues, peak

    def _start(self) -> subprocess.Popen:
        paths = json.dumps([p for p in sys.path if p])
        proc = subprocess.Popen([sys.executable, "-P", "-B", "-c", _BOOT, paths, self.target], stdin=subprocess.PIPE,  # noqa: S603 - argument list built by our own code, no shell
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, close_fds=True)
        self._proc = proc
        self.last_pid = proc.pid
        expired = threading.Event()
        timer = threading.Timer(START_LIMIT_S, self._expire, (proc, expired))
        timer.daemon = True
        timer.start()
        try:
            head = _recv(proc.stdout, 1 << 16)
            _recv(proc.stdout, 1 << 16)
            status = json.loads(head)["status"] if head else None
        except (OSError, EOFError, ValueError, _TooBig, KeyError):
            status = None
        finally:
            timer.cancel()
        if status != "ready":
            self._discard(proc)
            raise ReaderFailed("the reader could not start.")
        return proc

    @staticmethod
    def _expire(proc: subprocess.Popen, expired: threading.Event) -> None:
        expired.set()
        with contextlib.suppress(OSError):
            proc.kill()          # this process's own handle: nothing else is touched

    def _discard(self, proc: subprocess.Popen) -> None:
        """Stop the process (if it is still running), reap it and forget it."""
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):      # not expected after a kill; leave it to the system
            proc.wait(timeout=10)
        for pipe in (proc.stdin, proc.stdout):
            with contextlib.suppress(OSError):
                pipe.close()  # pyright: ignore[reportOptionalMemberAccess] - spawned with both pipes
        if self._proc is proc:
            self._proc = None

    def close(self) -> None:
        proc = self._proc
        if proc is not None:
            self._discard(proc)


_shared: ParseWorker | None = None
_shared_lock = threading.Lock()


def parse_isolated(data: bytes, codec_hint: str | None = None, *, strip_sdh: bool = False,
                   fps: float | None = None) -> list[Cue]:
    """`parse`, run in the server's one kept reader process. The crawler's default `Deps.parse`."""
    global _shared
    if _shared is None:
        with _shared_lock:
            if _shared is None:
                _shared = ParseWorker()
                atexit.register(_shared.close)
    return _shared.parse(data, codec_hint, strip_sdh=strip_sdh, fps=fps)
