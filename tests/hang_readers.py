"""Readers for the tests of the isolated subtitle reader. The reader process imports them by name ("hang_readers:spin"),
so they are plain top-level functions and import nothing from the app."""
from __future__ import annotations

import re

from plexiac.models import Cue


def spin(data, codec=None, *, strip_sdh=False):
    """Never returns, and never lets go of the interpreter lock: one regular-expression match that takes for ever.
    A busy `while True` loop would give the lock up every few milliseconds; this does not."""
    re.match(r"(a+)+$", "a" * 60 + "b")
    return []


def echo(data, codec=None, *, strip_sdh=False):
    return [Cue(0, 0, 1000, f"{len(data)} {codec} {strip_sdh}")]


def sleepy(data, codec=None, *, strip_sdh=False):
    import time
    time.sleep(0.4)
    return [Cue(0, 0, 1000, "slow but fine")]


def not_found(data, codec=None, *, strip_sdh=False):
    raise ValueError("unrecognised subtitle format")


def broken(data, codec=None, *, strip_sdh=False):
    raise KeyError("end")


def huge_answer(data, codec=None, *, strip_sdh=False):
    return [Cue(0, 0, 1, "x" * 20_000_000)]


def hungry(data, codec=None, *, strip_sdh=False):
    import time
    time.sleep(0.08)          # slow enough to be measured, as the fuzz script does only for slow inputs
    block = bytearray(40 * 2**20)
    return [Cue(0, 0, 1, str(len(block)))]


def dies(data, codec=None, *, strip_sdh=False):
    import os
    os._exit(3)


def open_a_socket(data, codec=None, *, strip_sdh=False):
    import socket
    socket.create_connection(("127.0.0.1", 9), timeout=1)
    return [Cue(0, 0, 1, "connected")]


def start_a_program(data, codec=None, *, strip_sdh=False):
    import subprocess
    import sys
    subprocess.run([sys.executable, "-c", "pass"], check=True)
    return [Cue(0, 0, 1, "started")]


def fails_to_import_name(data, codec=None, *, strip_sdh=False):
    return []


_kept: list[str] = []


def what_is_kept(data, codec=None, *, strip_sdh=False):
    """The first call starts a look at the reader's own loop, taken while it waits for the next file; the second call
    answers with the names of what the first file left there."""
    import sys
    import threading
    import time

    if _kept:
        return [Cue(0, 0, 1, _kept[0])]
    main = threading.get_ident()

    def look():
        time.sleep(0.2)
        frame = sys._current_frames()[main]
        while frame.f_code.co_name != "serve":
            frame = frame.f_back
        _kept.append("kept:" + ",".join(n for n in ("data", "cues", "body") if frame.f_locals.get(n)))

    threading.Thread(target=look, daemon=True).start()
    return [Cue(0, 0, 1, "first")]


def allocates(data, codec=None, *, strip_sdh=False):
    """Asks for more memory than the reader process may have (zeroed pages, so nothing is really touched)."""
    block = bytearray(700 * 2**20)
    return [Cue(0, 0, 1, str(len(block)))]
