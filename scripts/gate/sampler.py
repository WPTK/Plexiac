"""Memory sampler. Runs INSIDE the product container (started with `docker exec`), every 100 ms.

One JSON line per sample on stdout, and the same lines in /tmp/gate-samples.jsonl:
  ts        wall clock seconds
  ffmpeg    resident set size in KiB of every ffmpeg and ffprobe process (a list, empty when none)
  ffn       how many of those are ffmpeg itself (ffprobe not counted): the number of renders in flight
  prog      resident set size in KiB of every process of the optional readers' own programs (Tesseract and the speech
            program; a list, empty when none)
  app_kb    resident set size in KiB of the app process (0 when it is gone)
  cur, peak container cgroup memory.current / memory.peak in bytes (null when the file is missing)
  held, held_peak  bytes the kernel cannot drop to make room (memory.current less the file cache and the
            reclaimable slab; shared memory stays counted), now and at its highest since the sampler started
            (null when memory.current or memory.stat is missing)
  oom_kill  the oom_kill counter from memory.events (null when missing)
  pids, pids_peak  container cgroup pids.current / pids.peak: processes and threads (null when missing; pids.peak
            needs Linux 6.1)
Plain standard library, reads /proc only.
"""
from __future__ import annotations

import json
import os
import sys
import time

CG = "/sys/fs/cgroup"
OUT = "/tmp/gate-samples.jsonl"  # noqa: S108 - a path inside the test container
READER_PROGRAMS = ("tesseract", "whisper-cli")      # the process names (comm) of the picture and speech programs


def _int(path: str) -> int | None:
    try:
        with open(path, encoding="ascii") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def held_bytes(cg: str = CG) -> int | None:
    """Container memory the kernel cannot drop: memory.current less clean file cache and reclaimable slab. Pages still
    waiting to be written (dirty, writeback) stay counted."""
    current = _int(f"{cg}/memory.current")
    try:
        with open(f"{cg}/memory.stat", encoding="ascii") as f:
            stat = {k: int(v) for k, _, v in (line.partition(" ") for line in f)}
        clean = stat["file"] - stat["shmem"] - stat["file_dirty"] - stat["file_writeback"]
        return None if current is None else current - clean - stat["slab_reclaimable"]
    except (OSError, ValueError, KeyError):
        return None


def _oom_kill() -> int | None:
    try:
        with open(f"{CG}/memory.events", encoding="ascii") as f:
            for line in f:
                key, _, value = line.partition(" ")
                if key == "oom_kill":
                    return int(value)
    except (OSError, ValueError):
        pass
    return None


def _rss_kb(pid: str) -> int:
    try:
        with open(f"/proc/{pid}/status", encoding="ascii", errors="replace") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


def sample() -> dict:
    ffmpeg: list[int] = []
    ffn = 0
    prog: list[int] = []
    app = 0
    me = str(os.getpid())
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or pid == me:
            continue
        try:
            with open(f"/proc/{pid}/comm", encoding="ascii", errors="replace") as f:
                comm = f.read().strip()
        except OSError:
            continue
        if comm in ("ffmpeg", "ffprobe"):
            kb = _rss_kb(pid)
            if kb:
                ffmpeg.append(kb)
                ffn += comm == "ffmpeg"
        elif comm in READER_PROGRAMS:
            kb = _rss_kb(pid)
            if kb:
                prog.append(kb)
        elif comm.startswith("python") or comm == "plexiac":
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if "plexiac" in cmd and "serve" in cmd:
                app = max(app, _rss_kb(pid))
    return {"ts": time.time(), "ffmpeg": ffmpeg, "ffn": ffn, "prog": prog, "app_kb": app, "cur": _int(f"{CG}/memory.current"), "held": held_bytes(),
            "peak": _int(f"{CG}/memory.peak"), "oom_kill": _oom_kill(), "pids": _int(f"{CG}/pids.current"),
            "pids_peak": _int(f"{CG}/pids.peak")}


def app_fds(proc: str = "/proc") -> int | None:
    """Open file descriptors of the app process (None when there is none). Asked for by the nightly soak run, not part of the sample lines."""
    me = str(os.getpid())
    best: int | None = None
    for pid in os.listdir(proc):
        if not pid.isdigit() or pid == me:
            continue
        try:
            with open(f"{proc}/{pid}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
            if "plexiac" in cmd and "serve" in cmd:
                best = max(best or 0, len(os.listdir(f"{proc}/{pid}/fd")))
        except OSError:
            continue
    return best


def main() -> int:
    interval = 0.1
    nxt = time.monotonic()
    with open(OUT, "w", encoding="utf-8") as log:
        held_peak: int | None = None
        while True:
            now = sample()
            if now["held"] is not None:
                held_peak = max(now["held"], held_peak or 0)
            line = json.dumps(now | {"held_peak": held_peak}, separators=(",", ":"))
            log.write(line + "\n")
            log.flush()
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except (BrokenPipeError, OSError):
                return 0
            nxt += interval
            time.sleep(max(0.0, nxt - time.monotonic()))


if __name__ == "__main__":
    sys.exit(main())
