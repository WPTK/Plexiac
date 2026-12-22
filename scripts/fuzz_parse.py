#!/usr/bin/env python3
"""A time-boxed random run against the subtitle readers.

    python scripts/fuzz_parse.py [--seconds 300] [--seed N] [--max-inputs N] [--timeout 2] [--memory-mib 200] [--out DIR]

Mutated copies of small synthetic subtitle files (SRT, WebVTT, ASS, MicroDVD, TTML, bracketed-time MPL2) go into `parse` with every format hint.
The contract: `decode` never raises, and `parse` returns cues or raises ValueError ("unrecognised subtitle format"); anything
else is a failure, and so is a call over --timeout seconds or a call that allocates more than --memory-mib at its peak
(tracemalloc, on inputs that take 0.05 s or more). A failing input is saved to --out with its seed and reason, the seed is printed, and the exit code is 1.
Before fuzzing, the self-test checks that the reader came from this checkout's src and replays the inputs that once broke the
readers (random bytes with a TTML hint among them); a reader that fails it stops the run.

Standard library plus the app itself. The per-input time limit runs the call in a worker thread and waits on it, so it works
on Windows (no signal.alarm). A call that hangs cannot be killed: it is reported and the run stops. See docs/qa/nightly.md.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import threading
import time
import tracemalloc
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import Any

# The checkout's own src goes first, so an editable install of some other tree (or an old installed copy) can never be
# the code under test; the self-test checks where the reader really came from.
SRC = Path(__file__).resolve().parents[1] / "src"
if SRC.is_dir():
    sys.path.insert(0, str(SRC))
from plexiac.subtitles import parse as _parse_module  # noqa: E402
from plexiac.subtitles.parse import _FORMATS, decode, parse  # noqa: E402

# What `parse` documents: cues, or ValueError. Nothing else may come out.
DOCUMENTED = (ValueError,)
SLOW_S = 0.05            # an input at least this slow is run again under tracemalloc
TRACED_SLOWDOWN = 10     # the traced run gets this many times the time limit

SEEDS = [
    b"1\n00:00:01,000 --> 00:00:02,000\nHello there\n\n2\n00:00:03,000 --> 00:00:04,500\n<i>General Kenobi</i>\n",
    b"WEBVTT\n\n00:01.000 --> 00:02.000\nHello there\n\n00:03.000 --> 00:04.000 line:90%\nGeneral <c.x>Kenobi</c>\n",
    b"[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\nFormat: Name, Fontname\nStyle: Default,Arial\n\n[Events]\nFormat: Layer, "
    b"Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,"
    b"{\\an8\\b1}Hello\\Nthere\nDialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,{\\p1}m 0 0 l 5 5{\\p0}General\n",
    b'<?xml version="1.0" encoding="utf-8"?><tt xmlns="http://www.w3.org/ns/ttml"><body><div><p begin="00:00:01.000" '
    b'end="00:00:02.000">Hello</p><p begin="00:00:03.000" end="00:00:04.000">General<br/>Kenobi</p></div></body></tt>',
    b"{10}{20}Hello there\n{30}{40}General Kenobi\n",
    b"[00:01.00]Hello there\n[00:03.00]General Kenobi\n",
]
HINTS: list[str | None] = [None, *sorted(_FORMATS)]
NOISE = [b"\x00", b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\r", b"\r\n", b"\x1a", b"\xc3\x28", b"-->", b"{\\p1}",
         b"9" * 40, b"-1", b"99:99:99,999", b"{", b"}", b"<", b"&#x110000;", b"\\N" * 20]


def _flip(rng: random.Random, b: bytes) -> bytes:
    if not b:
        return b
    i = rng.randrange(len(b))
    return b[:i] + bytes([b[i] ^ (1 << rng.randrange(8))]) + b[i + 1:]


def _truncate(rng: random.Random, b: bytes) -> bytes:
    return b[:rng.randrange(len(b) + 1)]


def _duplicate(rng: random.Random, b: bytes) -> bytes:
    i = rng.randrange(len(b) + 1)
    j = min(len(b), i + rng.randrange(1, 120))
    return b[:j] + b[i:j] * rng.randrange(2, 40) + b[j:]


def _insert(rng: random.Random, b: bytes) -> bytes:
    i = rng.randrange(len(b) + 1)
    return b[:i] + rng.choice(NOISE) + b[i:]


def _nest_tags(rng: random.Random, b: bytes) -> bytes:
    i = rng.randrange(len(b) + 1)
    return b[:i] + b"{\\b1" * rng.randrange(50, 600) + b"}" * rng.randrange(0, 600) + b[i:]


def _one_long_line(rng: random.Random, b: bytes) -> bytes:
    return b + b"x" * rng.choice([50_000, 1_000_000])


def _garbage(rng: random.Random, b: bytes) -> bytes:
    return rng.randbytes(rng.randrange(0, 300))


MUTATIONS = [(_flip, 30), (_truncate, 20), (_duplicate, 12), (_insert, 25), (_nest_tags, 4), (_one_long_line, 1), (_garbage, 8)]


def mutate(rng: random.Random, seed: bytes) -> bytes:
    data = seed
    if rng.random() < 0.15:    # two formats spliced together
        other = rng.choice(SEEDS)
        data = data[:rng.randrange(len(data) + 1)] + other[rng.randrange(len(other) + 1):]
    for _ in range(rng.randint(1, 4)):
        fn = rng.choices([m for m, _ in MUTATIONS], [w for _, w in MUTATIONS])[0]
        data = fn(rng, data)
    return data


def generate(seed: int) -> Iterator[tuple[bytes, str | None, bool]]:
    """The same seed gives the same inputs, forever: (data, codec hint, strip_sdh)."""
    rng = random.Random(seed)
    while True:
        yield mutate(rng, rng.choice(SEEDS)), rng.choice(HINTS), rng.random() < 0.3


def regression_inputs() -> Iterator[tuple[bytes, str | None]]:
    """What once broke a reader. Random bytes with a TTML hint reached the XML reader and let its own ParseError out."""
    yield b"\x00", "ttml"
    yield b"<tt", "ttml"
    yield b"<?xml", "ttml"
    yield b'<tt xmlns="http://www.w3.org/ns/ttml"><body><div><p></p></div></body></tt>', "ttml"        # no end attribute
    yield b'<tt xmlns="http://www.w3.org/ns/ttml"><body><div><p end=""></p></div></body></tt>', "ttml"   # a time it cannot read
    rng = random.Random(0)
    for _ in range(200):
        yield rng.randbytes(rng.randrange(1, 200)), "ttml"


def _call(parse_fn: Any, data: bytes, hint: str | None, strip_sdh: bool, timeout: float) -> tuple[str | None, float]:
    """One call in a worker thread: (how it failed or None, seconds it took)."""
    box: dict[str, str] = {}

    def work() -> None:
        try:
            decode(data)
            parse_fn(data, hint, strip_sdh=strip_sdh)
        except DOCUMENTED:
            pass
        except BaseException as e:      # every other kind of failure is the finding
            box["error"] = f"{type(e).__name__}: {str(e)[:200]}"

    t = threading.Thread(target=work, daemon=True)
    t0 = time.monotonic()
    t.start()
    t.join(timeout)
    if t.is_alive():
        return f"took longer than {timeout:g} s and was abandoned", timeout
    return box.get("error"), time.monotonic() - t0


def check_one(parse_fn: Any, data: bytes, hint: str | None, strip_sdh: bool, timeout: float, memory_mib: float = 200.0) -> str | None:
    """None when the input is handled as documented; otherwise one sentence saying how it was not.

    The time limit is judged on an untraced call, because tracemalloc slows a call several times over and would turn a slow
    but fine input into a false alarm. Memory is judged on a second, traced call, only for an input whose first call took
    SLOW_S or more: allocating a few hundred MiB cannot happen faster than that."""
    why, elapsed = _call(parse_fn, data, hint, strip_sdh, timeout)
    if why or elapsed < SLOW_S:
        return why
    tracemalloc.start()
    try:
        why, _ = _call(parse_fn, data, hint, strip_sdh, timeout * TRACED_SLOWDOWN)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    if why:
        return why
    if peak > memory_mib * 2**20:
        return f"allocated {peak / 2**20:.0f} MiB at its peak, over {memory_mib:g} MiB"
    return None


def self_test() -> list[str]:
    """Problems found replaying the inputs that once broke a reader; empty when all are handled."""
    problems = []
    where = Path(_parse_module.__file__).resolve()
    if SRC.resolve() not in where.parents:
        problems.append(f"the reader under test is {where}, not the one in this checkout ({SRC}); run from the checkout with its src first on the path")
    for data, hint in regression_inputs():
        why = check_one(parse, data, hint, False, 5.0, memory_mib=1e9)
        if why:
            problems.append(f"{hint} {data[:40]!r}: {why}")
    return problems


def save(out: Path, seed: int, n: int, data: bytes, hint: str | None, strip_sdh: bool, why: str) -> None:
    out.mkdir(parents=True, exist_ok=True)
    stem = f"fail-{seed}-{n}"
    (out / f"{stem}.bin").write_bytes(data)
    (out / f"{stem}.json").write_text(json.dumps({"seed": seed, "input_number": n, "hint": hint, "strip_sdh": strip_sdh, "why": why,
                                                  "bytes": len(data)}, indent=1), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seconds", type=float, default=300.0)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--max-inputs", type=int, default=None)
    ap.add_argument("--timeout", type=float, default=2.0, help="seconds one input may take")
    ap.add_argument("--memory-mib", type=float, default=200.0)
    ap.add_argument("--out", type=Path, default=Path(tempfile.gettempdir()) / "plexiac-fuzz")
    ap.add_argument("--skip-self-test", action="store_true", help="for the tests of this script only")
    a = ap.parse_args(argv)
    seed = a.seed if a.seed is not None else random.SystemRandom().randrange(2**31)
    warnings.filterwarnings("ignore")      # pysubs2 warns about lines it may have skipped; random bytes hit that all the time
    print(f"fuzz_parse: seed {seed}", flush=True)
    if not a.skip_self_test:
        problems = self_test()
        for p in problems:
            print(f"self-test failure: {p}")
        if problems:
            print(json.dumps({"seed": seed, "inputs": 0, "failures": len(problems), "self_test": "failed"}))
            return 1
    started = time.monotonic()
    count = failures = 0
    for n, (data, hint, strip_sdh) in enumerate(generate(seed), 1):
        if time.monotonic() - started >= a.seconds or (a.max_inputs is not None and n > a.max_inputs):
            break
        count = n
        why = check_one(parse, data, hint, strip_sdh, a.timeout, a.memory_mib)
        if why:
            failures += 1
            print(f"FAIL input {n} (seed {seed}, hint {hint}, strip_sdh {strip_sdh}, {len(data)} bytes): {why}", flush=True)
            save(a.out, seed, n, data, hint, strip_sdh, why)
            if "abandoned" in why or failures >= 20:
                break      # a hung call keeps running in its thread; more calls would only pile up behind it
    seconds = time.monotonic() - started
    print(json.dumps({"seed": seed, "inputs": count, "failures": failures, "seconds": round(seconds, 1),
                      "inputs_per_second": round(count / seconds, 1) if seconds else None}))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
