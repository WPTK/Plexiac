"""Facts about the machine and the tools, for the About page. FFmpeg is asked once per process."""
from __future__ import annotations

import functools
import re
import sqlite3
import subprocess
import sys

FFMPEG_TIMEOUT_S = 5


@functools.cache
def ffmpeg_info() -> dict[str, object]:
    """{"available": bool, "version": str | None}. A missing or broken FFmpeg is reported, never raised."""
    try:
        out = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=FFMPEG_TIMEOUT_S,  # noqa: S607 - argument list built by our own code, no shell; the program is found on PATH on purpose
                             check=False, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return {"available": False, "version": None}
    m = re.match(r"ffmpeg version (\S+)", out or "")
    return {"available": m is not None, "version": m.group(1) if m else None}


def python_version() -> str:
    return ".".join(str(n) for n in sys.version_info[:3])


def sqlite_version() -> str:
    return sqlite3.sqlite_version
