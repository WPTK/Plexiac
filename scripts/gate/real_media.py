"""The real-media gate: drive a running instance that holds a real library and write a scorecard.

The automated tests prove the app on generated files. This proves the same things on real ones: that the counts on
the pages agree with the counts in the API, that search answers in the documented shape, and that stills, memes, strips
and clips come back as real, complete, plausible files in a sensible time.

Standard library only (Pillow is used for the "not a blank picture" check when it can be imported). The script sends
only the requests listed in ALLOWED_GET and ALLOWED_POST, through one function, `Client.request`, which refuses
everything else. See docs/qa/real-media-gate.md.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import datetime as dt
import io
import json
import math
import random
import re
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
REPO_ROOT = Path(__file__).resolve().parents[2]

# ---- THE budget table: the only place a limit lives. ---------------------------------------------------------------
# name, limit, unit, what it bounds. Every budget means "the measured value must be at most the limit".
# Every value below is a generous first guess, "to be calibrated on the first real run": after that run, tighten each
# one to about twice the slowest value seen (the owner decides; never loosen without telling the owner).
CALIBRATION = "to be calibrated on the first real run"
BUDGETS: list[dict[str, Any]] = [
    {"name": "first_picture_max", "limit": 20.0, "unit": "s",
     "what": "the first picture taken from a title (its first look at the file), slowest",
     "note": CALIBRATION},
    {"name": "thumb_p95", "limit": 5.0, "unit": "s", "what": "240 px thumbnail after a title's first picture (a warm one), p95", "note": CALIBRATION},
    {"name": "still_p95", "limit": 8.0, "unit": "s", "what": "accurate still, p95", "note": CALIBRATION},
    {"name": "still_2160p_max", "limit": 15.0, "unit": "s", "what": "accurate still from a 2160p source, slowest", "note": CALIBRATION},
    {"name": "clip_1080p_max", "limit": 20.0, "unit": "s", "what": "2 s clip from a source of 1080p or less, slowest", "note": CALIBRATION},
    {"name": "clip_2160p_max", "limit": 60.0, "unit": "s", "what": "2 s clip from a 2160p source, slowest", "note": CALIBRATION},
    {"name": "search_p95_ms", "limit": 500.0, "unit": "ms",
     "what": "search, the server's own total time, p95, leaving out the first query after a refresh", "note": CALIBRATION},
    {"name": "http_5xx", "limit": 0, "unit": "count", "what": "responses with a 5xx status anywhere in the run", "note": "fixed"},
]

# ---- the only requests this script may send ------------------------------------------------------------------------
ALLOWED_GET = [re.compile(p) for p in (
    r"/healthz", r"/api/version", r"/api/status", r"/api/setup", r"/api/libraries", r"/api/coverage", r"/api/search",
    r"/api/items/[0-9]{1,12}", r"/api/items/[0-9]{1,12}/cues", r"/api/items/[0-9]{1,12}/crop", r"/api/frame", r"/api/cache", r"/api/media/limits",
    r"/", r"/search", r"/status")]
ALLOWED_POST = [re.compile(p) for p in (r"/api/meme", r"/api/strip", r"/api/clip")]

MAX_RETRY_AFTER_S = 30.0
MAX_RETRIES_429 = 5
THUMB_H = 240
WARM_MAX = 8           # titles that get one warm thumbnail; each takes one of the frame cap, so stills get the rest
RESERVED_PREVIEWS = 1  # frames the warm thumbnails and the stills leave for the previews, whatever the cap
SHAPE_TOLERANCE = 0.02  # how far a cropped picture may be from the crop's shape (rounding to even sizes)
ANAMORPHIC_PIXELS = (1.0, 8 / 9, 10 / 11, 12 / 11, 16 / 15, 16 / 11, 32 / 27, 40 / 33, 4 / 3, 64 / 45)
MAX_MOMENTS = 4        # the lines of one title tried before a black picture is reported (the first plus three more)
CLIP_FORMATS = ("gif", "webp", "mp4")
EXPECTED_STRATA = {"kind": ["movie", "episode"], "resolution": ["SD", "720p", "1080p", "4K"],
                   "hdr": ["SDR", "HDR", "Dolby Vision"]}
SAMPLE_DIMS = ("library_id", "kind", "resolution", "hdr", "sub_source", "sub_state")
TECH_DIMS = ("container", "video_codec", "height", "interlaced")     # used only when the item API exposes them
# The error codes (web/errors.py) of the refusals that name a cause in one title's file, not a fault in the app.
LEGIT_CODES = {"file_missing", "no_video", "title_gone"}
NONSENSE = "qzxjvkwplm"
SEARCH_SHAPE_MODES = {"exact", "corrected", "near", "none"}
STILL_STATES = ("idle", "paused", "stopped")      # states in which no job changes hands
NOTICE_NUMBERS = re.compile(r"Still reading subtitles: ([0-9][0-9,]*) of ([0-9][0-9,]*) titles")
LOOKUP_BATCH = 20               # result items looked up per round; the time limit is read between rounds
LOOKUP_BUDGET_S = 60.0          # the most time the item lookups of the disabled-library check may take


def p95(values: Sequence[float]) -> float:
    """Nearest-rank 95th percentile."""
    if not values:
        raise ValueError("p95 of nothing")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


# ---- the one request function --------------------------------------------------------------------------------------

class Refused(Exception):
    """A request the gate is not allowed to send."""


class Reply:
    def __init__(self, status: int, headers: dict[str, str], body: bytes, wall_s: float, waits: int = 0, wait_s: float = 0.0,
                 error: str | None = None) -> None:
        self.status, self.headers, self.body, self.wall_s = status, headers, body, wall_s
        self.waits, self.wait_s, self.error = waits, wait_s, error
        self.legit = False      # set by Gate.judge: a 4xx whose message names a recognised cause

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    def error_code(self) -> str | None:
        """The `code` of a JSON error answer; None when the answer has none (the old sentence alone is not enough)."""
        data = self.json()
        code = data.get("code") if isinstance(data, dict) else None
        return code if isinstance(code, str) else None

    def error_text(self) -> str:
        data = self.json()
        if isinstance(data, dict):
            msg = data.get("error") or data.get("detail") or ""
            if isinstance(msg, dict):
                msg = msg.get("message", "")
            return str(msg)[:200]
        return (self.error or "")[:200]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:    # a redirect would leave the allow-list; report it instead
        return None


def allowed(method: str, path: str) -> bool:
    table = {"GET": ALLOWED_GET, "POST": ALLOWED_POST}.get(method)
    return bool(table) and any(p.fullmatch(path) for p in table)


class Client:
    """Every request of the run goes through `request`. It refuses any method or path not in the allow-list, keeps at
    most `max_inflight` requests in flight, and retries a 429 after its Retry-After (at most 30 s, up to 5 times)."""

    def __init__(self, base: str, *, max_inflight: int = 1, timeout: float = 120.0,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        parts = urllib.parse.urlsplit(base)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.path.strip("/") \
                or parts.query or parts.fragment:
            raise ValueError("the address must look like http://127.0.0.1:PORT")
        if not 1 <= max_inflight <= 2:
            raise ValueError("at most 2 requests may be in flight")
        self.base = f"{parts.scheme}://{parts.netloc}"
        self.timeout = timeout
        self._sleep = sleep
        self._slots = threading.BoundedSemaphore(max_inflight)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)   # no proxy: the instance is on the LAN
        self._lock = threading.Lock()
        self.sent = 0
        self.status_counts: dict[str, int] = {}
        self.waits = 0
        self.wait_s = 0.0

    def _count(self, status: int) -> None:
        with self._lock:
            key = f"{status // 100}xx" if status else "no answer"
            self.status_counts[key] = self.status_counts.get(key, 0) + 1

    def request(self, method: str, path: str, *, query: dict[str, Any] | None = None, json_body: Any = None) -> Reply:
        if not allowed(method, path):
            raise Refused(f"{method} {path} is not one of the requests this gate may send")
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = None
        headers = {"Accept": "*/*", "User-Agent": "plexiac-real-media-gate"}
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        waits, waited = 0, 0.0
        while True:
            reply = self._send(method, url, data, headers)
            reply.waits, reply.wait_s = waits, waited
            if reply.status != 429 or waits >= MAX_RETRIES_429:
                return reply
            try:
                delay = float(reply.headers.get("retry-after", "1"))
            except ValueError:
                delay = 1.0
            delay = min(max(delay, 0.0), MAX_RETRY_AFTER_S)
            waits += 1
            waited += delay
            with self._lock:
                self.waits += 1
                self.wait_s += delay
            self._sleep(delay)

    def _send(self, method: str, url: str, data: bytes | None, headers: dict[str, str]) -> Reply:
        req = urllib.request.Request(url, data=data, method=method, headers=headers)  # noqa: S310 - the address is the one the operator gave on the command line
        with self._slots:
            t0 = time.perf_counter()
            try:
                with self._opener.open(req, timeout=self.timeout) as r:
                    reply = Reply(r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(), 0.0)
            except urllib.error.HTTPError as e:
                try:
                    body = e.read()
                except Exception:
                    body = b""
                reply = Reply(e.code, {k.lower(): v for k, v in e.headers.items()}, body, 0.0)
            except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
                reply = Reply(0, {}, b"", 0.0, error=f"{type(e).__name__}: {e}")
            reply.wall_s = time.perf_counter() - t0
        with self._lock:
            self.sent += 1
        self._count(reply.status)
        return reply


# ---- looking at picture and file headers ---------------------------------------------------------------------------

def sniff(data: bytes) -> dict[str, Any]:
    """Format, size and "looks complete" from the header and trailer. fmt is None when the bytes are not a known file."""
    out: dict[str, Any] = {"fmt": None, "w": None, "h": None, "complete": False}
    if data[:3] == b"\xff\xd8\xff":
        out["fmt"] = "jpeg"
        out["complete"] = data.rstrip(b"\x00 \r\n")[-2:] == b"\xff\xd9"
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
                i += 1 if marker == 0xFF else 2
                continue
            length = struct.unpack(">H", data[i + 2:i + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                out["h"], out["w"] = struct.unpack(">HH", data[i + 5:i + 9])
                break
            i += 2 + length
    elif data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        out["fmt"] = "png"
        out["w"], out["h"] = struct.unpack(">II", data[16:24])
        out["complete"] = b"IEND" in data[-16:]
    elif data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        out["fmt"] = "gif"
        out["w"], out["h"] = struct.unpack("<HH", data[6:10])
        out["complete"] = data[-1:] == b"\x3b"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        out["fmt"] = "webp"
        out["complete"] = struct.unpack("<I", data[4:8])[0] + 8 == len(data)
        kind = data[12:16]
        if kind == b"VP8X":
            out["w"] = int.from_bytes(data[24:27], "little") + 1
            out["h"] = int.from_bytes(data[27:30], "little") + 1
        elif kind == b"VP8 ":
            out["w"], out["h"] = (struct.unpack("<H", data[26:28])[0] & 0x3FFF, struct.unpack("<H", data[28:30])[0] & 0x3FFF)
        elif kind == b"VP8L":
            bits = struct.unpack("<I", data[21:25])[0]
            out["w"], out["h"] = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    elif data[4:8] == b"ftyp":
        out["fmt"] = "mp4"
        out["complete"] = True      # shortcut: no size walk; the size bounds and a real player are the other checks
    return out


def pillow() -> Any | None:
    try:
        from PIL import Image
        return Image
    except ImportError:
        return None


REPEAT_FLOOR_S = 1.0
REPEAT_FACTOR = 2.0


def repeat_problems(r1: Reply, r2: Reply) -> list[str]:
    """What is wrong with a repeated frame request. The repeat must carry the same bytes and ETag, must not be slower
    than the larger of twice the first request and one second (a busy instance may slow a cached answer a little, a
    repeat that renders again is far slower), and must not say it missed the cache."""
    if r2.status != 200:
        return [f"the repeat answered {r2.status}"]
    out = []
    limit = max(REPEAT_FACTOR * r1.wall_s, REPEAT_FLOOR_S)
    if r2.wall_s > limit:
        out.append(f"the repeat was slower ({r2.wall_s:.2f} s after {r1.wall_s:.2f} s)")
    if r1.headers.get("etag") != r2.headers.get("etag") or r2.body != r1.body:
        out.append("the repeat returned a different picture")
    hit = (r2.headers.get("x-plexiac-cache") or r2.headers.get("x-cache") or "").lower()
    if hit and "hit" not in hit:
        out.append(f"the repeat says it was not cached ({hit})")
    return out


BLACK_MAX = 16     # the brightest pixel of a black picture (video black is 16 on the usual range)


def classify_frame(data: bytes) -> tuple[str | None, str]:
    """(state, note). State is "ok", "black" (decodable, uniform, no brighter than BLACK_MAX), "flat" (decodable,
    uniform, brighter) or "undecodable". None when Pillow is not importable (the check is then reported as skipped)."""
    image = pillow()
    if image is None:
        return None, "Pillow is not installed"
    try:
        with image.open(io.BytesIO(data)) as im:
            im.load()
            grey = im.convert("L")
            low, high = grey.getextrema()
            from PIL import ImageStat
            dev = ImageStat.Stat(grey).stddev[0]
    except Exception as e:      # truncated or damaged data raises a mix of OSError, SyntaxError and ValueError
        return "undecodable", f"cannot be decoded ({type(e).__name__})"
    note = f"brightness {low}-{high}, spread {dev:.2f}"
    if high - low <= 2 and dev < 0.5:
        return ("black" if high <= BLACK_MAX else "flat"), note
    return "ok", note


def blank_check(data: bytes) -> tuple[bool | None, str]:
    """(blank, note). None when Pillow is not importable (the check is then reported as skipped)."""
    state, note = classify_frame(data)
    return (None if state is None else state != "ok"), note


_UNCHECKED = "unchecked"      # the header already failed, so the pixels were not looked at


def picture_problems(kind: str, body: bytes) -> tuple[dict[str, Any], list[str], str | None]:
    """(header facts, what is wrong with a picture answer, `classify_frame`'s state or _UNCHECKED)."""
    info = sniff(body)
    problems = []
    if info["fmt"] not in ("jpeg", "png", "webp", "gif"):
        problems.append("the bytes are not a known picture format")
    elif not info["w"] or not info["h"]:
        problems.append("no width and height in the header")
    elif not info["complete"]:
        problems.append("the picture is cut short")
    if kind == "thumb" and info["h"] and info["h"] > THUMB_H:
        problems.append(f"a {THUMB_H} px thumbnail is {info['h']} px high")
    if problems:
        return info, problems, _UNCHECKED
    state, note = classify_frame(body)
    if state not in (None, "ok"):
        problems.append(f"blank or undecodable picture ({note})")
    return info, problems, state


def crop_shape_problem(info: dict[str, Any], size: tuple[Any, Any], resolution: Any) -> str | None:
    """A cropped picture must have the shape of the crop rectangle. The rectangle is in stored pixels and the picture in
    square ones, so a source that can be anamorphic (SD, or 1440 wide) may differ by a standard pixel shape."""
    cw, ch = size
    if not cw or not ch:
        return "the crop gave no size"
    if not info["w"] or not info["h"]:
        return None                  # reported by picture_problems
    shapes = ANAMORPHIC_PIXELS if res_class(resolution) == "SD" or cw == 1440 else (1.0,)
    stretch = (info["w"] / info["h"]) / (cw / ch)
    if any(abs(stretch / s - 1) <= SHAPE_TOLERANCE for s in shapes):
        return None
    return f"the picture ({info['w']}x{info['h']}) does not have the shape of the crop ({cw}x{ch})"


# ---- the sample ----------------------------------------------------------------------------------------------------

def choose_sample(pool: list[dict[str, Any]], n: int, seed: int, dims: tuple[str, ...]) -> list[dict[str, Any]]:
    """`n` items out of `pool`, seeded and spread over the values of `dims`. Greedy: each pick is the item whose
    values have been picked the fewest times so far; ties go to the seeded shuffle order, so a seed always gives the
    same sample for the same pool."""
    ordered = sorted(pool, key=lambda r: r["item_id"])
    random.Random(seed).shuffle(ordered)  # noqa: S311 - seeded so a seed gives the same sample, not for secrets
    seen: dict[tuple[str, Any], int] = {}
    left = list(ordered)
    chosen: list[dict[str, Any]] = []
    while left and len(chosen) < n:
        best = max(range(len(left)), key=lambda i: (sum(1 / (1 + seen.get((d, left[i].get(d)), 0)) for d in dims), -i))
        pick = left.pop(best)
        for d in dims:
            seen[(d, pick.get(d))] = seen.get((d, pick.get(d)), 0) + 1
        chosen.append(pick)
    return chosen


def strata_of(sample: list[dict[str, Any]], pool: list[dict[str, Any]], dims: tuple[str, ...]) -> dict[str, Any]:
    def val(r: dict[str, Any], d: str) -> Any:
        return res_class(r.get(d)) if d == "resolution" else r.get(d)
    covered = {d: dict(sorted(_count(val(r, d) for r in sample).items(), key=lambda kv: str(kv[0]))) for d in dims}
    found_in_pool = {d: {val(r, d) for r in pool if val(r, d) is not None} for d in dims}
    missing = {d: [v for v in want if v not in found_in_pool.get(d, set())] for d, want in EXPECTED_STRATA.items()}
    return {"covered": covered, "not_found": {d: v for d, v in missing.items() if v},
            "not_exposed": [d for d in TECH_DIMS if d not in dims]}


def _count(values: Any) -> dict[Any, int]:
    out: dict[Any, int] = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out


# ---- budgets -------------------------------------------------------------------------------------------------------

def evaluate(measurements: dict[str, float | None], budgets: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """One row per budget. A budget with no measurement is "na" (nothing of that kind was found to measure)."""
    rows = []
    for b in budgets if budgets is not None else BUDGETS:
        value = measurements.get(b["name"])
        row = {k: b[k] for k in ("name", "limit", "unit", "what", "note")}
        row["value"] = value
        row["status"] = "na" if value is None else ("pass" if value <= b["limit"] else "fail")
        rows.append(row)
    return rows


# ---- options and docker --------------------------------------------------------------------------------------------

@dataclasses.dataclass
class Options:
    base: str
    sample: int = 24
    seed: int = 1
    concurrency: int = 1
    max_frames: int = 40
    max_memes: int = 6
    max_strips: int = 4
    max_clips: int = 6
    clip_ms: int = 2000
    failed_warn: int = 25
    with_titles: bool = False
    container: str | None = None
    timeout: float = 120.0


def docker_allowed(args: list[str], name: str) -> bool:
    return args in (["docker", "inspect", name], ["docker", "stats", "--no-stream", "--format", "{{json .}}", name])


def default_runner(args: list[str]) -> str:
    r = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)  # noqa: S603 - argument list built by our own code, no shell
    if r.returncode != 0:
        raise RuntimeError(f"{args[1]} failed: {r.stderr.strip()[:200]}")
    return r.stdout


class Caps:
    """The hard cap on render work."""

    def __init__(self, o: Options) -> None:
        self.left = {"frame": o.max_frames, "meme": o.max_memes, "strip": o.max_strips, "clip": o.max_clips}
        self.used = {k: 0 for k in self.left}
        self.refused = {k: 0 for k in self.left}
        self._lock = threading.Lock()

    def take(self, kind: str, keep: int = 0) -> bool:
        """Take one, unless that would leave fewer than `keep` of this kind for the phases that run later."""
        with self._lock:
            if self.used[kind] + keep >= self.left[kind]:
                self.refused[kind] += 1
                return False
            self.used[kind] += 1
            return True


# ---- the gate ------------------------------------------------------------------------------------------------------

class Gate:
    def __init__(self, o: Options, client: Client, runner: Callable[[list[str]], str] | None = None) -> None:
        self.o, self.client = o, client
        self.runner = runner or default_runner
        self.caps = Caps(o)
        self._warm_ids: set[int] = set()       # the titles that get a warm thumbnail, decided before any request is sent
        self._warm_keep = 0                    # frames a warm thumbnail must leave for the 2160p still and a preview
        self.checks: list[dict[str, Any]] = []
        self.problems: list[dict[str, Any]] = []
        self.titles: set[str] = set()
        self.search_records: list[dict[str, Any]] = []
        self.hit_query: str | None = None       # a word that returned hits in this run
        self.item_library: dict[int, Any] = {}  # item id -> library id, from /api/items
        self.hit_ids: set[int] = set()          # every item id any search of this run returned
        self.frames: list[dict[str, Any]] = []
        self.renders: list[dict[str, Any]] = []
        self.sample: list[dict[str, Any]] = []
        self.strata: dict[str, Any] = {}
        self.meas: dict[str, float | None] = {}
        self.docker: dict[str, Any] = {}
        self.version: dict[str, Any] = {}
        self.crawler: dict[str, dict[str, Any]] = {}       # state and rate at the start and the end of the run

    # -- plumbing ----------------------------------------------------------------------------------------------------

    def call(self, label: str, method: str, path: str, *, query: dict[str, Any] | None = None, json_body: Any = None) -> Reply:
        reply = self.client.request(method, path, query=query, json_body=json_body)
        self.judge(label, reply)
        return reply

    def judge(self, label: str, r: Reply) -> None:
        """5xx, no answer and a 429 that outlasted its retries fail. A 4xx fails unless its message names a cause the
        gate recognises for that item; those are listed."""
        if r.status == 0:
            self.problems.append({"label": label, "status": 0, "error": r.error or "no answer", "legit": False})
        elif r.status == 429:
            self.problems.append({"label": label, "status": 429, "error": f"still busy after {r.waits} waits", "legit": False})
        elif r.status >= 400:
            text = r.error_text()
            legit = r.status < 500 and r.error_code() in LEGIT_CODES
            r.legit = legit        # the verdict travels with the reply, so another thread's request cannot change it
            self.problems.append({"label": label, "status": r.status, "error": text, "legit": legit})

    def add(self, name: str, status: str, detail: str, evidence: list[str] | None = None) -> None:
        self.checks.append({"name": name, "status": status, "detail": detail, "evidence": evidence or []})

    def run_check(self, name: str, fn: Callable[[], tuple[str, str, list[str]]]) -> None:
        try:
            status, detail, evidence = fn()
        except Exception as e:      # one broken check must not end the run
            status, detail, evidence = "fail", f"the check itself crashed: {type(e).__name__}: {str(e)[:120]}", []
        self.add(name, status, detail, evidence)

    def remember_titles(self, *values: Any) -> None:
        for v in values:
            if isinstance(v, str) and len(v) >= 4:
                self.titles.add(v)

    # -- the run -----------------------------------------------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        started = dt.datetime.now(dt.UTC)
        if not self.stage_up():
            return self.scorecard(started, reachable=False)
        self.docker_before()
        self._record_crawler("start")
        self.stage_consistency()
        self.stage_search()
        self.stage_sample()
        self.stage_index_state()
        self.stage_frames()
        self.stage_renders()
        self._record_crawler("end")
        self.docker_after()
        self.stage_verdicts()
        return self.scorecard(started, reachable=True)

    # -- 1. up -------------------------------------------------------------------------------------------------------

    def stage_up(self) -> bool:
        health = self.call("healthz", "GET", "/healthz")
        if health.status != 200:
            self.add("instance_up", "fail", f"/healthz answered {health.status or 'nothing'}", [health.error or ""])
            return False
        data = health.json() or {}
        self.add("instance_up", "pass" if data.get("status") == "ok" else "fail", f"/healthz status {data.get('status')!r}")
        ver = self.call("version", "GET", "/api/version").json() or {}
        self.version = {k: ver.get(k) for k in ("app", "python", "sqlite", "ffmpeg") if k in ver}
        self.add("version_reported", "pass" if ver.get("app") else "fail", f"version {ver.get('app') or 'missing'}")
        step = (self.call("setup", "GET", "/api/setup").json() or {}).get("step")
        self.add("setup_done", "pass" if step == "done" else "fail", f"setup step is {step!r}")
        return True

    # -- 2. consistency ----------------------------------------------------------------------------------------------

    @staticmethod
    def _lanes(status: dict[str, Any]) -> dict[str, dict[str, int]]:
        return (status.get("crawler") or {}).get("lanes") or {}

    def stage_consistency(self) -> None:
        self.run_check("library_totals_match_coverage", self._totals)
        self.run_check("lane_counts_not_negative", self._lanes_sane)
        self.run_check("failed_jobs_listed", self._failed)
        self.run_check("libraries_path_ok", self._paths)

    # -- 2b. the index state, once a search has shown which word has hits ----------------------------------------------

    def stage_index_state(self) -> None:
        self.run_check("indexing_notice_matches_status", self._notice)
        self.run_check("disabled_libraries_stay_out", self._disabled)

    def _record_crawler(self, when: str) -> None:
        """What the crawler was doing, because it decides what the timings of this run mean."""
        crawler = self._status().get("crawler") or {}
        self.crawler[when] = {"state": crawler.get("state"), "items_per_minute": crawler.get("items_per_minute")}

    def _status(self) -> dict[str, Any]:
        s = self.call("status", "GET", "/api/status").json()
        return s if isinstance(s, dict) else {}

    @staticmethod
    def _waiting(status: dict[str, Any]) -> int:
        """Jobs the page counts as waiting: the lanes of an optional reader that is switched off wait without end and are
        left out (`readers` in the crawler status says which are off), as `waiting_to_read` in crawler/worker.py does."""
        off = {lane for lane, on in ((status.get("crawler") or {}).get("readers") or {}).items() if not on}
        return sum(v.get("pending", 0) + v.get("running", 0) for lane, v in Gate._lanes(status).items() if lane not in off)

    @staticmethod
    def _state(status: dict[str, Any]) -> str:
        return str((status.get("crawler") or {}).get("state") or "")

    def _notice(self) -> tuple[str, str, list[str]]:
        """The Start page carries "Still reading subtitles: N of M titles" while jobs wait (pending or running, in
        enabled libraries: `waiting_to_read` in crawler/worker.py, the same count the lane counts of /api/status show, less
        the lanes of an optional reader that is switched off)."""
        for _ in range(3):
            before = self._status()
            page = self.call("start page", "GET", "/")
            after = self._status()
            w0, w1 = self._waiting(before), self._waiting(after)
            running = self._state(before) not in STILL_STATES or self._state(after) not in STILL_STATES
            if running or w0 == w1:
                break
        else:
            return "warn", "the number of waiting jobs kept changing while the page was read; run again", []
        if page.status != 200:
            return "fail", f"/ answered {page.status}", []
        if after.get("search_ready") is False:
            return "skip", "search is still warming up, so the page cannot show the notice yet", []
        every = sum(sum(v.get(k, 0) for k in ("pending", "running", "done", "failed")) for v in self._lanes(after).values())
        if every == 0:
            return "na", "the instance has no crawl jobs at all, so the notice rule has nothing to be wrong about", []
        text = page.body.decode("utf-8", "replace")
        shown = "Still reading subtitles" in text
        lo, hi = min(w0, w1), max(w0, w1)
        evidence = [f"waiting jobs: {w0} before, {w1} after the page; crawler {self._state(before) or '?'} then {self._state(after) or '?'}"]
        numbers = NOTICE_NUMBERS.search(text)
        n = m = 0
        if shown and not numbers:
            return "fail", "the note is there but does not say \"N of M titles\"", evidence
        if shown and numbers:
            n, m = (int(g.replace(",", "")) for g in numbers.groups())
            evidence.append(f"page says {n} of {m} titles are read, so {m - n} wait")
        if hi == 0 and shown:
            return "fail", "the start page says \"Still reading subtitles\" but no job is pending or running", evidence
        if lo > 0 and not shown:
            return "fail", "jobs are pending or running but the start page does not say \"Still reading subtitles\"", evidence
        if shown and numbers and not lo <= m - n <= hi:
            return "fail", (f"the page counts {m - n} waiting but the status counts {lo}" +
                            (f" to {hi}" if hi != lo else "")), evidence
        if not shown:
            return "pass", "no note, and no job is waiting (finished jobs are not counted as waiting)", evidence
        return "pass", f"note shown, and the page's {m - n} waiting matches the status ({lo}{f' to {hi}' if hi != lo else ''})", evidence

    def _disabled(self) -> tuple[str, str, list[str]]:
        libs = (self.call("libraries", "GET", "/api/libraries").json() or {}).get("libraries")
        if not isinstance(libs, list):
            return "fail", "/api/libraries did not answer in the documented shape", []
        off = {x.get("id") for x in libs if not x.get("enabled")}
        if not off:
            return "na", "every library is switched on, so there is nothing to keep out", []
        evidence = []
        # items seen in search whose library is not known yet, looked up in batches until the time limit
        missing = [i for i in sorted(self.hit_ids) if i not in self.item_library]
        deadline = time.monotonic() + LOOKUP_BUDGET_S
        for start in range(0, len(missing), LOOKUP_BATCH):
            if time.monotonic() >= deadline:
                break
            batch = missing[start:start + LOOKUP_BATCH]
            for i, d in zip(batch, self._pool_map(lambda n: self.call("item", "GET", f"/api/items/{n}").json(), batch), strict=True):
                if isinstance(d, dict):
                    self.item_library[i] = d.get("library_id")
        leaked = [i for i in sorted(self.hit_ids) if self.item_library.get(i) in off]
        if leaked:
            evidence.append(f"{len(leaked)} item(s) from a disabled library in search results, ids {leaked[:10]}")
            return "fail", "a disabled library leaks into search results", evidence
        unknown = sum(1 for i in self.hit_ids if i not in self.item_library)
        checked = len(self.hit_ids) - unknown
        names = f"{len(off)} disabled librar{'y' if len(off) == 1 else 'ies'}"
        if unknown:
            return "warn", (f"{names}: {checked} of {len(self.hit_ids)} result items were checked, {unknown} left unchecked "
                            f"(lookup limit {LOOKUP_BUDGET_S:.0f} s or unanswered); none of the checked ones belongs to a disabled library"), []
        return "pass", f"{names}: none of the {checked} result items belongs to one", []

    def _totals(self) -> tuple[str, str, list[str]]:
        libs = (self.call("libraries", "GET", "/api/libraries").json() or {}).get("libraries")
        cov = (self.call("coverage", "GET", "/api/coverage").json() or {}).get("libraries")
        if not isinstance(libs, list) or not isinstance(cov, list):
            return "fail", "/api/libraries or /api/coverage did not answer in the documented shape", []
        for lib in libs:
            self.remember_titles(lib.get("title"))
        enabled = [x for x in libs if x.get("enabled")]
        by_id = {c.get("library_id"): c for c in cov}
        bad = []
        for lib in enabled:
            c = by_id.get(lib["id"])
            if c is None:
                bad.append(f"library {lib['id']}: missing from coverage")
            elif c.get("total") != lib.get("items"):
                bad.append(f"library {lib['id']}: libraries say {lib.get('items')}, coverage says {c.get('total')}")
        if not enabled:
            return "fail", "no library is switched on", []
        if bad:
            return "fail", f"{len(bad)} library total(s) disagree", bad
        return "pass", f"{len(enabled)} enabled librar{'y' if len(enabled) == 1 else 'ies'} agree on item totals " \
                       f"({sum(x.get('items', 0) for x in enabled)} items)", []

    def _lanes_sane(self) -> tuple[str, str, list[str]]:
        lanes = self._lanes(self.call("status", "GET", "/api/status").json() or {})
        if not lanes:
            return "fail", "/api/status carries no crawler lanes", []
        neg = [f"{lane}.{k} = {v}" for lane, d in lanes.items() for k, v in d.items() if isinstance(v, int) and v < 0]
        return ("fail", "a lane count is negative", neg) if neg else ("pass", f"{len(lanes)} lanes, no negative count", [])

    def _failed(self) -> tuple[str, str, list[str]]:
        lanes = self._lanes(self.call("status", "GET", "/api/status").json() or {})
        every = sum(v for d in lanes.values() for v in d.values() if isinstance(v, int))
        failed = {lane: d.get("failed", 0) for lane, d in lanes.items()}
        total = sum(failed.values())
        evidence = [f"{lane}: {n} failed" for lane, n in failed.items()]
        if every == 0:
            return "na", "the instance has no crawl jobs at all, so there is nothing to list", []
        if total > self.o.failed_warn:
            return "warn", f"{total} failed jobs (warning above {self.o.failed_warn})", evidence
        return "pass", f"{total} failed job(s), at or under the warning level of {self.o.failed_warn}", evidence

    def _paths(self) -> tuple[str, str, list[str]]:
        libs = (self.call("libraries", "GET", "/api/libraries").json() or {}).get("libraries") or []
        enabled = [x for x in libs if x.get("enabled")]
        if not enabled:
            return "fail", "no library is switched on", []
        bad = [f"library {x.get('id')}: path_ok is {x.get('path_ok')!r}" for x in enabled if x.get("path_ok") is not True]
        return ("fail", f"{len(bad)} enabled librar{'y' if len(bad) == 1 else 'ies'} without a good path", bad) if bad else \
            ("pass", f"path_ok is true for all {len(enabled)} enabled", [])

    # -- 3. search ---------------------------------------------------------------------------------------------------

    def queries(self) -> list[tuple[str, str]]:
        words = ["the", "you", "what", "know", "going", "right", "okay", "time"]
        qs = [("browse", ""), *((f"word:{w}", w) for w in words),
              ("phrase2:i know", "i know"), ("phrase2:are you", "are you"), ("phrase2:thank you", "thank you"),
              ("phrase3:i don't know", "i don't know"), ("phrase3:what do you", "what do you"),
              ("phrase3:you have to", "you have to"),
              ("quoted:2", '"i know"'), ("quoted:3", '"thank you very much"'),
              ("punct:marks", "what?!"), ("punct:apostrophe", "it's"), ("punct:symbols", "a & b < c > d"),
              ("punct:brackets", "100% (really); [x] {y} / \\ ~ ^"), ("punct:sql", "'; DROP TABLE item;--"),
              ("long:1700 chars", ("the you what know going right okay time " * 43)[:1700]),
              ("nonsense", NONSENSE)]
        return qs

    def search_once(self, label: str, q: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        query = {"q": q, "page_size": 50, **(extra or {})}
        r = self.call(f"search {label}", "GET", "/api/search", query=query)
        data = r.json() if r.status == 200 else None
        problems = []
        if r.status != 200:
            problems.append(f"status {r.status}")
        elif not isinstance(data, dict):
            problems.append("body is not a JSON object")
        else:
            if data.get("mode") not in SEARCH_SHAPE_MODES:
                problems.append(f"mode {data.get('mode')!r}")
            if not isinstance(data.get("total_items"), int):
                problems.append("total_items is not a whole number")
            if not isinstance(data.get("hits"), list):
                problems.append("hits is not a list")
            total_ms = (data.get("timings_ms") or {}).get("total")
            if not isinstance(total_ms, (int, float)):
                problems.append("timings_ms.total missing")
            for h in data.get("hits") or []:
                if not isinstance(h, dict) or not isinstance(h.get("item_id"), int) or not isinstance(h.get("occurrences"), int):
                    problems.append("a hit lacks item_id or occurrences")
                    break
        rec = {"label": label, "status": r.status, "wall_ms": round(r.wall_s * 1000, 1), "waits": r.waits,
               "shape_problems": problems, "mode": (data or {}).get("mode") if isinstance(data, dict) else None,
               "total_items": (data or {}).get("total_items") if isinstance(data, dict) else None,
               "hits": len((data or {}).get("hits") or []) if isinstance(data, dict) else None,
               "server_ms": ((data or {}).get("timings_ms") or {}).get("total") if isinstance(data, dict) else None,
               "corrected": bool((data or {}).get("corrected")) if isinstance(data, dict) else None,
               "truncated": (data or {}).get("truncated") if isinstance(data, dict) else None}
        self.search_records.append(rec)
        if isinstance(data, dict):
            self.hit_ids.update(h["item_id"] for h in data.get("hits") or [] if isinstance(h, dict) and isinstance(h.get("item_id"), int))
            if label.startswith("word:") and self.hit_query is None and rec["hits"]:
                self.hit_query = q
        return {"rec": rec, "data": data if isinstance(data, dict) else {}}

    def stage_search(self) -> None:
        self.pool: dict[int, dict[str, Any]] = {}
        results: dict[str, dict[str, Any]] = {}
        for label, q in self.queries():
            results[label] = self.search_once(label, q)
            self._collect(results[label]["data"])
        # a deliberate typo: one letter of a real word from a hit doubled, so the right word is in the library
        typo = self._derive_typo(results)
        if typo:
            results["typo"] = self.search_once("typo (derived)", typo)
            self._collect(results["typo"]["data"])
        # extra passes with a facet filter, so rarer resolutions, HDR kinds and subtitle sources reach the pool
        richest = max((r for k, r in results.items() if k.startswith("word:")), key=lambda r: r["rec"]["total_items"] or 0, default=None)
        if richest:
            q = next((q for lab, q in self.queries() if results.get(lab) is richest), "the")
            for facet in ("resolution", "hdr", "sub_source"):
                for value in [x[0] for x in (richest["data"].get("facets") or {}).get(facet, [])][:4]:
                    res = self.search_once(f"facet:{facet}={value}", q, {f"f.{facet}": value})
                    self._collect(res["data"])
        self.run_check("search_answers_documented_shape", lambda: self._shapes())
        self.run_check("search_nonsense_has_no_hits", lambda: self._nonsense(results.get("nonsense")))
        self.run_check("search_typo_is_corrected", lambda: self._typo(results.get("typo")))
        times = [r["server_ms"] for r in self.search_records[1:] if isinstance(r["server_ms"], (int, float))]
        self.meas["search_p95_ms"] = p95(times) if times else None

    def _shapes(self) -> tuple[str, str, list[str]]:
        bad = [f"{r['label']}: {', '.join(r['shape_problems'])}" for r in self.search_records if r["shape_problems"]]
        n = len(self.search_records)
        return ("fail", f"{len(bad)} of {n} searches did not answer 200 in the documented shape", bad) if bad else \
            ("pass", f"{n} searches answered 200 in the documented shape", [])

    def _nonsense(self, res: dict[str, Any] | None) -> tuple[str, str, list[str]]:
        if not res or res["rec"]["status"] != 200:
            return "fail", "the nonsense search did not answer", []
        d = res["data"]
        if d.get("hits") or d.get("total_items"):
            return "fail", "a nonsense word returned hits", [f"total_items {d.get('total_items')}"]
        return "pass", "a nonsense word returns no hits", []

    def _typo(self, res: dict[str, Any] | None) -> tuple[str, str, list[str]]:
        if res is None:
            return "skip", "no word of six letters or more appears in two items, so there is nothing the speller could correct towards", []
        d = res["data"]
        if res["rec"]["status"] != 200:
            return "fail", "the typo search did not answer", []
        if d.get("hits") and d.get("corrected"):
            return "pass", f"the typo returned {d.get('total_items')} item(s) with the correction named", []
        return "fail", "a misspelt word that is in the library was not corrected", [f"mode {d.get('mode')}, hits {len(d.get('hits') or [])}"]

    def _derive_typo(self, results: dict[str, dict[str, Any]]) -> str | None:
        """One letter of a real word doubled. The speller only knows words found in two or more items, so the word
        is the longest-first pick among those seen in the text of hits of at least two different items."""
        seen: dict[str, set[int]] = {}
        for res in results.values():
            for h in res["data"].get("hits") or []:
                text = ((h.get("best") or {}).get("text")) if isinstance(h, dict) else None
                for word in re.findall(r"[A-Za-z]{6,}", text or ""):
                    seen.setdefault(word.lower(), set()).add(h["item_id"])
        common = sorted((w for w, ids in seen.items() if len(ids) >= 2), key=lambda w: (-len(seen[w]), w))
        if not common:
            return None
        w = common[0]
        mid = len(w) // 2
        return w[:mid] + w[mid] + w[mid:]

    def _collect(self, data: dict[str, Any]) -> None:
        for h in data.get("hits") or []:
            if not isinstance(h, dict) or not isinstance(h.get("item_id"), int) or h["item_id"] in self.pool:
                continue
            best = h.get("best")
            if not isinstance(best, dict) or not isinstance(best.get("start_ms"), int):
                continue
            end = best.get("end_ms") if isinstance(best.get("end_ms"), int) else best["start_ms"]
            item = found if isinstance(found := h.get("item"), dict) else {}
            self.remember_titles(item.get("title"), item.get("show_title"))
            moments = [(best["start_ms"] + end) // 2]
            for o in h.get("more") or []:       # the title's other spoken lines, in the order the search gave them
                if isinstance(o, dict) and isinstance(o.get("start_ms"), int) and len(moments) < MAX_MOMENTS:
                    moments.append((o["start_ms"] + (o["end_ms"] if isinstance(o.get("end_ms"), int) else o["start_ms"])) // 2)
            self.pool[h["item_id"]] = {"item_id": h["item_id"], "t_ms": moments[0], "moments": moments, "kind": item.get("kind")}

    # -- 4. sample ---------------------------------------------------------------------------------------------------

    def stage_sample(self) -> None:
        cap = max(self.o.sample * 3, 60)
        details = []
        for item_id in sorted(self.pool)[:cap]:
            r = self.call("item", "GET", f"/api/items/{item_id}")
            d = r.json() if r.status == 200 else None
            if not isinstance(d, dict):
                continue
            self.remember_titles(d.get("title"), d.get("show_title"))
            self.item_library[item_id] = d.get("library_id")
            row = {**self.pool[item_id], **{k: d.get(k) for k in (*SAMPLE_DIMS, *TECH_DIMS, "duration_ms")}}
            row["kind"] = d.get("kind") or row.get("kind")
            row["_title"] = d.get("title")
            row["_show"] = d.get("show_title")
            details.append(row)
        dims = tuple(d for d in (*SAMPLE_DIMS, *TECH_DIMS) if any(r.get(d) is not None for r in details))
        self.sample = choose_sample(details, self.o.sample, self.o.seed, dims)
        self.strata = strata_of(self.sample, details, dims)
        self.pool_size = len(details)
        if not self.sample:
            self.add("sample_found", "fail", "search hits gave no item to sample")
        else:
            self.add("sample_found", "pass", f"{len(self.sample)} item(s) sampled from {len(details)} candidates",
                     [f"not found: {', '.join(f'{d}={v}' for d, v in self.strata['not_found'].items())}"] if self.strata["not_found"] else [])

    # -- 5. frames ---------------------------------------------------------------------------------------------------

    def _frame(self, item: dict[str, Any], kind: str) -> dict[str, Any]:
        rec, r1, query = self._frame_first(item, kind, self._t(item))
        return self._frame_repeat(rec, r1, query) if r1.status == 200 else rec

    def _frame_first(self, item: dict[str, Any], kind: str, t: int) -> tuple[dict[str, Any], Reply, dict[str, Any]]:
        query: dict[str, Any] = {"item": item["item_id"], "t": t}
        if kind == "thumb":
            query.update(h=THUMB_H, accurate="false")
        elif kind == "preview":
            query["accurate"] = "false"
        else:
            query["accurate"] = "true"
        # A quick picture does not wait for black-bar detection (an accurate still does), so what was known about the
        # crop before the request decides what its repeat may answer. Reading it opens the file: see first_picture_s.
        crop = self._crop(item["item_id"]) if kind != "still" else None
        r1 = self.call(f"frame {kind}", "GET", "/api/frame", query=query)
        rec: dict[str, Any] = {"item_id": item["item_id"], "kind": kind, "resolution": item.get("resolution"),
                               "status": r1.status, "wall_s": round(r1.wall_s, 3), "waits": r1.waits, "problems": []}
        if crop is not None:
            rec["crop_before"], rec["crop_read_s"] = crop[:2]
        if r1.status != 200:
            rec["problems"].append(f"status {r1.status}")
            rec["legit_4xx"] = r1.legit if 400 <= r1.status < 500 else False
            return rec, r1, query
        info, problems, state = picture_problems(kind, r1.body)
        rec.update(bytes=len(r1.body), fmt=info["fmt"], w=info["w"], h=info["h"])
        rec["problems"] += problems
        if state is not _UNCHECKED:
            rec["blank"] = None if state is None else state != "ok"
            rec["state"] = state
        return rec, r1, query

    def _crop(self, item_id: int) -> tuple[str, float, tuple[Any, Any]]:
        """(what /api/items/{id}/crop says is known, how long it took, the crop's width and height); "" when it did
        not say."""
        r = self.call("crop", "GET", f"/api/items/{item_id}/crop")
        data = r.json() if r.status == 200 else None
        data = data or {}
        return str(data.get("state") or ""), round(r.wall_s, 3), (data.get("width"), data.get("height"))

    def _frame_repeat(self, rec: dict[str, Any], r1: Reply, query: dict[str, Any]) -> dict[str, Any]:
        kind = rec["kind"]
        r2 = self.call(f"frame {kind} repeat", "GET", "/api/frame", query=query)
        hit = (r2.headers.get("x-plexiac-cache") or r2.headers.get("x-cache") or "").lower()
        rec["repeat"] = {"status": r2.status, "wall_s": round(r2.wall_s, 3), "same_bytes": r2.body == r1.body,
                         "etag_same": r1.headers.get("etag") == r2.headers.get("etag"), "cache_header": hit or None}
        # A new ETag is a new picture; different bytes under the same ETag are a fault whatever the crop does.
        renewed = r2.status == 200 and r1.headers.get("etag") != r2.headers.get("etag")
        state, _wall, size = self._crop(rec["item_id"]) if renewed and rec.get("crop_before") == "unknown" else ("", 0.0, (None, None))
        if state == "cropped":
            # Black bars were found meanwhile, so the repeat is a new, cropped picture: checked like the first one,
            # and it must now repeat.
            info, problems, picture = picture_problems(kind, r2.body)
            if picture == "black" and rec.get("state") == "black":
                problems = []                # already reported for the first picture
            shape = crop_shape_problem(info, size, rec.get("resolution"))
            rec["problems"] += [f"the repeat, cropped: {p}" for p in [*problems, *([shape] if shape else [])]]
            r3 = self.call(f"frame {kind} repeat", "GET", "/api/frame", query=query)
            rec["repeat"]["cropped_meanwhile"] = True
            rec["problems"] += repeat_problems(r2, r3)
        else:
            rec["problems"] += repeat_problems(r1, r2)
        return rec

    def _warm_thumb(self, item: dict[str, Any], tried: list[int]) -> Reply | None:
        """One more thumbnail of a title whose first picture is good, at a moment not yet tried: it times the thumbnail
        of a file the server has already opened, which is what thumb_p95 bounds. Only the titles planned in
        `_plan_warm` get one (so the choice never depends on which request finishes first), and it counts against the
        frame cap without eating the frames kept for the 2160p still and a preview. Returns the reply, or None when
        none was sent."""
        if item["item_id"] not in self._warm_ids or not self.caps.take("frame", keep=self._warm_keep):
            return None
        later = [m for m in (item.get("moments") or []) if self._t({**item, "t_ms": m}) not in tried]
        t = next((c for c in (*(self._t({**item, "t_ms": m}) for m in later),
                              *(self._t({**item, "t_ms": tried[0] + d}) for d in (1000, 5000, 30000)),
                              self._t({**item, "t_ms": max(0, tried[0] - 1000)}), 0) if c not in tried), tried[0])
        # shortcut: a title too short to offer a second moment is asked at the same one, which the server may answer
        # from its cache; upgrade if a real library shows such titles.
        _rec, r, _q = self._frame_first(item, "thumb", t)
        return r

    def _plan_warm(self) -> None:
        """Decide, before the first request, which titles get a warm thumbnail: the first WARM_MAX of the sample, as many
        as the frame cap leaves room for after every first thumbnail, a still for a 2160p title (when the sample has
        one) and a preview. Retries of a black first picture are not planned for, but they leave the same frames alone:
        the 2160p still and the preview are kept out of their reach."""
        thumbs = min(len(self.sample), self.o.max_frames)
        self._warm_keep = (1 if any(_is_2160(i.get("resolution")) for i in self.sample) else 0) + RESERVED_PREVIEWS
        room = max(0, self.o.max_frames - thumbs - self._warm_keep)
        self._warm_ids = {i["item_id"] for i in self.sample[:min(WARM_MAX, room)]}

    def _settled_thumb(self, item: dict[str, Any]) -> dict[str, Any]:
        """The title's first picture: the thumbnail at its best spoken line. A decodable black picture moves on to the
        title's next line (each try takes one of the frame cap; a moment that clamps to one already tried is skipped); an
        undecodable or flat one is never retried, because that is the fault the check exists for. The moment that settles
        stays on the item for the other pictures. Once the first picture is good, one more thumbnail at another moment
        feeds thumb_p95 (the first picture is timed apart, against first_picture_max)."""
        tried: list[int] = []
        first_s = None
        warm_s: list[float] = []
        blocked = False
        rec: dict[str, Any] = {}
        for m in item.get("moments") or [item.get("t_ms") or 0]:
            t = self._t({**item, "t_ms": m})
            if t in tried:
                continue
            if tried and not self.caps.take("frame", keep=self._warm_keep):
                blocked = True
                break
            rec, r1, query = self._frame_first(item, "thumb", t)
            tried.append(t)
            if first_s is None:
                if r1.status == 200:
                    # reading the crop opened the file before the picture did: both are the first look
                    first_s = round(rec["wall_s"] + rec.get("crop_read_s", 0.0), 3)
            elif r1.status == 200:
                warm_s.append(rec["wall_s"])
            if rec.get("state") != "black":
                break
        if rec.get("status") == 200:
            if rec.get("state") == "black":
                if blocked:
                    rec["problems"] = []
                    rec["notes"] = ["not retried: frame cap"]
                else:
                    rec["problems"] = [f"blank picture, every tried moment is black ({len(tried)} tried)" if p.startswith("blank") else p
                                       for p in rec["problems"]]
            elif rec.get("state") == "ok":
                extra = self._warm_thumb(item, tried)
                if extra is not None:
                    rec["warm_asked"] = True
                    if extra.status == 200:
                        warm_s.append(round(extra.wall_s, 3))
            rec = self._frame_repeat(rec, r1, query)
        if first_s is not None:
            rec["first_picture_s"] = first_s
        rec["warm_s"] = warm_s
        rec["moments_tried"] = len(tried)
        if len(tried) > 1:
            rec["retried_from"] = tried[:-1]
        item["t_ms"] = tried[-1] if tried else item.get("t_ms")
        return rec

    @staticmethod
    def _t(item: dict[str, Any]) -> int:
        t = max(0, int(item.get("t_ms") or 0))
        dur = item.get("duration_ms")
        return min(t, dur - 1) if isinstance(dur, int) and dur > 1 else t

    def _pool_map(self, fn: Callable[[Any], Any], jobs: list[Any]) -> list[Any]:
        if self.o.concurrency <= 1:
            return [fn(j) for j in jobs]
        with concurrent.futures.ThreadPoolExecutor(self.o.concurrency) as pool:
            return list(pool.map(fn, jobs))

    def stage_frames(self) -> None:
        self._plan_warm()
        for kind in ("thumb", "still", "preview"):        # later phases are the first to hit the frame cap
            jobs = []
            # the stills start with the 2160p titles, and leave a frame for the previews
            order = sorted(self.sample, key=lambda i: not _is_2160(i.get("resolution"))) if kind == "still" else self.sample
            for item in order:
                if self.caps.take("frame", keep=RESERVED_PREVIEWS if kind == "still" else 0):
                    jobs.append(item)
            fn = self._settled_thumb if kind == "thumb" else (lambda it, k=kind: self._frame(it, k))
            self.frames += self._pool_map(fn, jobs)
        firsts = [f["first_picture_s"] for f in self.frames if "first_picture_s" in f]
        self.meas["first_picture_max"] = max(firsts) if firsts else None
        thumbs = [w for f in self.frames if f["kind"] == "thumb" for w in f.get("warm_s", [])]
        stills = [f for f in self.frames if f["kind"] == "still" and f["status"] == 200]
        self.meas["thumb_p95"] = p95(thumbs) if thumbs else None
        self.meas["still_p95"] = p95([f["wall_s"] for f in stills]) if stills else None
        big = [f["wall_s"] for f in stills if _is_2160(f.get("resolution"))]
        self.meas["still_2160p_max"] = max(big) if big else None
        self.run_check("frames_are_real_pictures", self._frames_ok)
        self.run_check("frames_repeat_from_cache", self._repeat_ok)
        self.run_check("warm_thumbnails", self._warm_ran)
        self.run_check("blank_picture_check", self._blank_ran)

    def _frames_ok(self) -> tuple[str, str, list[str]]:
        if not self.frames:
            return "fail", "no frame was requested", []
        bad = [f"item {f['item_id']} {f['kind']}: {'; '.join(f['problems'])}" for f in self.frames
               if f["problems"] and not f.get("legit_4xx")]
        legit = sum(1 for f in self.frames if f.get("legit_4xx"))
        extra = f", {legit} refused for a recognised cause" if legit else ""
        unretried = sum(1 for f in self.frames if "not retried: frame cap" in f.get("notes", []))
        extra += f", {unretried} black first picture(s) not retried: frame cap" if unretried else ""
        capped = self.caps.refused["frame"]
        extra += f", {capped} left out by the frame cap" if capped else ""
        if bad:
            return "fail", f"{len(bad)} of {len(self.frames)} frames are wrong{extra}", bad
        return "pass", f"{len(self.frames)} frames are complete pictures with a size in the header{extra}", []

    def _repeat_ok(self) -> tuple[str, str, list[str]]:
        bad = [f"item {f['item_id']} {f['kind']}: {p}" for f in self.frames for p in f["problems"] if "repeat" in p or "different picture" in p]
        done = sum(1 for f in self.frames if "repeat" in f)
        if not done:
            return "fail", "no frame was repeated", []
        return ("fail", f"{len(bad)} repeat problem(s)", bad) if bad else ("pass", f"{done} repeated requests were as fast and the same picture", [])

    def _warm_ran(self) -> tuple[str, str, list[str]]:
        thumbs = [f for f in self.frames if f["kind"] == "thumb"]
        timed = sum(len(f.get("warm_s", [])) for f in thumbs)
        if timed:
            return "pass", f"{timed} warm thumbnail(s) timed", []
        asked = sum(1 for f in thumbs if f.get("warm_asked"))
        if asked:
            return "fail", f"{asked} warm thumbnail(s) were asked and none answered 200, so thumb_p95 has nothing to measure", []
        if not any(f.get("state") == "ok" for f in thumbs):
            why = "no title gave a good first picture"
        else:
            why = f"the frame cap ({self.o.max_frames}) left no room after the first thumbnails and the frames kept for a 2160p still and a preview"
        return "skip", f"no warm thumbnail could run: {why}, so thumb_p95 is not measured", []

    def _blank_ran(self) -> tuple[str, str, list[str]]:
        seen = [f for f in self.frames if "blank" in f]
        if any(f["blank"] is None for f in seen) or not seen:
            return "skip", "Pillow is not installed, so pictures were not checked for being blank", []
        unchecked = sum(1 for f in seen if "not retried: frame cap" in f.get("notes", []))
        if unchecked:
            return ("warn", f"{unchecked} of {len(seen)} first pictures were black and the frame cap stopped their retry, "
                            f"so they were not checked; {len(seen) - unchecked} decoded and are not blank", [])
        return "pass", f"{len(seen)} pictures decoded and none is blank", []

    # -- 6. renders --------------------------------------------------------------------------------------------------

    def _render(self, kind: str, label: str, path: str, body: dict[str, Any], item: dict[str, Any], expect: set[str],
                fmt: str | None = None) -> dict[str, Any]:
        r = self.call(label, "POST", path, json_body=body)
        rec: dict[str, Any] = {"kind": kind, "format": fmt, "item_id": item["item_id"], "resolution": item.get("resolution"),
                               "status": r.status, "wall_s": round(r.wall_s, 3), "waits": r.waits, "problems": []}
        if r.status != 200:
            rec["problems"].append(f"status {r.status}")
            rec["legit_4xx"] = r.legit if 400 <= r.status < 500 else False
            return rec
        info = sniff(r.body)
        rec.update(bytes=len(r.body), fmt=info["fmt"], w=info["w"], h=info["h"])
        if info["fmt"] not in expect:
            rec["problems"].append(f"expected {'/'.join(sorted(expect))}, got {info['fmt']}")
        elif not info["complete"]:
            rec["problems"].append("the file is cut short")
        if kind != "clip" and not (info["w"] and info["h"]):
            rec["problems"].append("no width and height in the header")
        if not 1024 <= len(r.body) <= 64 * 1024 * 1024:
            rec["problems"].append(f"implausible size ({len(r.body)} bytes)")
        if kind in ("meme", "strip") and not rec["problems"]:
            blank, note = blank_check(r.body)
            rec["blank"] = blank
            if blank:
                rec["problems"].append(f"blank or undecodable picture ({note})")
        return rec

    def stage_renders(self) -> None:
        sample = self.sample
        jobs: list[Callable[[], dict[str, Any]]] = []
        for item in sample[:self.o.max_memes]:
            if self.caps.take("meme"):
                body = {"item": item["item_id"], "t": self._t(item), "boxes": [{"text": "gate check", "position": "bottom"}]}
                jobs.append(lambda i=item, b=body: self._render("meme", "meme", "/api/meme", b, i, {"jpeg", "png"}))
        for item in sample[:self.o.max_strips]:
            if self.caps.take("strip"):
                t = self._t(item)
                body = {"panels": [{"item": item["item_id"], "t": max(0, t - 1500)}, {"item": item["item_id"], "t": t}], "width": 480}
                jobs.append(lambda i=item, b=body: self._render("strip", "strip", "/api/strip", b, i, {"jpeg", "png"}))
        big = next((i for i in sample if _is_2160(i.get("resolution"))), None)
        small = next((i for i in sample if not _is_2160(i.get("resolution"))), None)
        clip_items = [i for i in (small, big) if i] or sample[:1]
        for item in clip_items[:max(1, self.o.max_clips // len(CLIP_FORMATS))]:
            dur = item.get("duration_ms")
            start = self._t(item)
            if isinstance(dur, int) and dur > self.o.clip_ms:
                start = min(start, dur - self.o.clip_ms - 1)
            for fmt in CLIP_FORMATS:
                if self.caps.take("clip"):
                    body = {"item": item["item_id"], "start": max(0, start), "end": max(0, start) + self.o.clip_ms, "format": fmt}
                    want = {"gif": {"gif"}, "webp": {"webp"}, "mp4": {"mp4"}}[fmt]
                    jobs.append(lambda i=item, b=body, w=want, f=fmt: self._render("clip", f"clip {f}", "/api/clip", b, i, w, f))
        self.renders = self._pool_map(lambda j: j(), jobs)
        ok = [r for r in self.renders if r["status"] == 200]
        c_small = [r["wall_s"] for r in ok if r["kind"] == "clip" and not _is_2160(r.get("resolution"))]
        c_big = [r["wall_s"] for r in ok if r["kind"] == "clip" and _is_2160(r.get("resolution"))]
        self.meas["clip_1080p_max"] = max(c_small) if c_small else None
        self.meas["clip_2160p_max"] = max(c_big) if c_big else None
        self.run_check("renders_are_real_files", self._renders_ok)

    def _renders_ok(self) -> tuple[str, str, list[str]]:
        if not self.renders:
            return "fail", "no meme, strip or clip was requested", []
        bad = [f"item {r['item_id']} {r['kind']}{'/' + r['format'] if r['format'] else ''}: {'; '.join(r['problems'])}"
               for r in self.renders if r["problems"] and not r.get("legit_4xx")]
        return ("fail", f"{len(bad)} of {len(self.renders)} renders are wrong", bad) if bad else \
            ("pass", f"{len(self.renders)} memes, strips and clips came back as complete files of the right kind", [])

    # -- 8. docker ---------------------------------------------------------------------------------------------------

    def _docker(self) -> dict[str, Any]:
        name = self.o.container or ""
        inspect_args = ["docker", "inspect", name]
        stats_args = ["docker", "stats", "--no-stream", "--format", "{{json .}}", name]
        for a in (inspect_args, stats_args):
            if not docker_allowed(a, name):       # belt and braces: the two commands are built right above
                raise Refused(f"{a[:2]} is not allowed")
        info = json.loads(self.runner(inspect_args))
        info = info[0] if isinstance(info, list) else info
        state = info.get("State") or {}
        stats_line = self.runner(stats_args).strip().splitlines()
        stats = json.loads(stats_line[0]) if stats_line else {}
        return {"restart_count": info.get("RestartCount", state.get("RestartCount")), "oom_killed": bool(state.get("OOMKilled")),
                "health": (state.get("Health") or {}).get("Status"),
                "mem": stats.get("MemUsage"), "cpu": stats.get("CPUPerc")}

    def docker_before(self) -> None:
        if not self.o.container:
            return
        try:
            self.docker["before"] = self._docker()
        except Exception as e:
            self.docker["error"] = f"{type(e).__name__}: {str(e)[:150]}"

    def docker_after(self) -> None:
        if not self.o.container:
            self.add("container_stable", "na", "no --container was given")
            return
        if "before" not in self.docker:
            self.add("container_stable", "fail", f"docker could not be read before the run: {self.docker.get('error', '?')}")
            return
        try:
            self.docker["after"] = self._docker()
        except Exception as e:
            self.add("container_stable", "fail", f"docker could not be read after the run: {type(e).__name__}")
            return
        b, a = self.docker["before"], self.docker["after"]
        bad = []
        if a["restart_count"] != b["restart_count"]:
            bad.append(f"restart count {b['restart_count']} -> {a['restart_count']}")
        if a["oom_killed"]:
            bad.append("the container was killed for lack of memory")
        if a["health"] not in (None, "healthy"):
            bad.append(f"health is {a['health']}")
        self.add("container_stable", "fail" if bad else "pass", "; ".join(bad) or "no restart, no memory kill, still healthy", [])

    # -- 7. verdicts -------------------------------------------------------------------------------------------------

    def stage_verdicts(self) -> None:
        n5 = self.client.status_counts.get("5xx", 0)
        self.meas["http_5xx"] = n5
        self.add("no_5xx", "fail" if n5 else "pass", f"{n5} response(s) with a 5xx status")
        bad = [p for p in self.problems if p["status"] != 0 and 400 <= p["status"] < 500 and not p["legit"]]
        dead = [p for p in self.problems if p["status"] == 0]
        evidence = [f"{p['label']}: {p['status']} {p['error']}" for p in bad + dead][:20]
        self.add("no_unexplained_4xx", "fail" if bad or dead else "pass",
                 f"{len(bad)} unexplained 4xx or unanswered request(s), {sum(1 for p in self.problems if p['legit'])} with a recognised cause",
                 evidence)
        self.budget_rows = evaluate(self.meas)

    # -- scorecard ---------------------------------------------------------------------------------------------------

    def scorecard(self, started: dt.datetime, *, reachable: bool) -> dict[str, Any]:
        rows = getattr(self, "budget_rows", None) or evaluate(self.meas)
        failed = [c for c in self.checks if c["status"] == "fail"] + \
                 [{"name": f"budget:{b['name']}", "status": "fail"} for b in rows if b["status"] == "fail"]
        sample = []
        for s in self.sample:
            row = {k: s.get(k) for k in ("item_id", "kind", "library_id", "resolution", "hdr", "sub_source", "sub_state",
                                         "duration_ms", "t_ms", *(d for d in TECH_DIMS if s.get(d) is not None))}
            if self.o.with_titles:
                row["title"], row["show_title"] = s.get("_title"), s.get("_show")
            sample.append(row)
        counts: dict[str, int] = {}
        for c in self.checks:
            counts[c["status"]] = counts.get(c["status"], 0) + 1
        card = {
            "schema": SCHEMA_VERSION, "started_utc": started.isoformat(timespec="seconds"),
            "finished_utc": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "reachable": reachable, "verdict": "pass" if reachable and not failed else "fail", "check_counts": counts,
            "crawler": self.crawler,
            "warned": [c["name"] for c in self.checks if c["status"] == "warn"],
            "failed": [f["name"] for f in failed], "instance": self.version,
            "options": {k: v for k, v in dataclasses.asdict(self.o).items() if k not in ("base", "container")},
            "checks": self.checks, "budgets": rows, "measurements": self.meas,
            "requests": {"sent": self.client.sent, "by_status": self.client.status_counts, "waits_429": self.client.waits,
                         "waited_s": round(self.client.wait_s, 1)},
            "render_caps": {"limit": {k: v for k, v in self.caps.left.items()}, "used": self.caps.used, "left_out": self.caps.refused},
            "legit_4xx": [p for p in self.problems if p["legit"]],
            "search": self.search_records, "sample": sample, "strata": self.strata,
            "frames": self.frames, "renders": self.renders, "docker": self.docker, "titles_included": self.o.with_titles,
        }
        return card


def res_class(res: Any) -> str | None:
    """The class a resolution label belongs to. The app writes "4K", "1080p", "720p", "480p" or "SD"
    (`plex/client.py::_resolution`); other servers say "2160p" or "1080". Both spellings are the same class."""
    v = str(res or "").strip().lower()
    if not v:
        return None
    if v in ("4k", "2160p", "2160", "uhd"):
        return "4K"
    if v in ("1080p", "1080"):
        return "1080p"
    if v in ("720p", "720"):
        return "720p"
    if v in ("sd", "480p", "480", "576p", "576"):
        return "SD"
    return str(res)


def _is_2160(res: Any) -> bool:
    return res_class(res) == "4K"


# ---- output --------------------------------------------------------------------------------------------------------

def scrub(value: Any, titles: set[str]) -> Any:
    """Replace any known title that slipped into a text value. Keys are never touched."""
    if isinstance(value, str):
        for t in sorted(titles, key=len, reverse=True):
            if t.lower() in value.lower():
                value = re.sub(re.escape(t), "[title]", value, flags=re.I)
        return value
    if isinstance(value, list):
        return [scrub(v, titles) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v, titles) for k, v in value.items()}
    return value


def slowest(rows: list[dict[str, Any]], n: int = 5) -> list[dict[str, Any]]:
    return sorted((r for r in rows if r.get("status") == 200), key=lambda r: -r["wall_s"])[:n]


def verdict_text(card: dict[str, Any]) -> str:
    """PASS, FAIL, or PASS WITH WARNINGS when it passed but a check could only be partly done or raised a warning."""
    word = card["verdict"].upper()
    return f"{word} WITH WARNINGS" if card["verdict"] == "pass" and card.get("warned") else word


def markdown(card: dict[str, Any]) -> str:
    lines = [f"# Real-media gate: {verdict_text(card)}", "",
             f"Run {card['started_utc']} to {card['finished_utc']} (UTC). App {card['instance'].get('app', '?')}. "
             f"Checks: " + ", ".join(f"{n} {k}" for k, n in sorted(card["check_counts"].items())) + ". "
             f"Requests {card['requests']['sent']}, 429 waits {card['requests']['waits_429']}.", ""]
    if not card["reachable"]:
        lines += ["The instance did not answer.", ""]
    if card.get("crawler"):
        lines += ["Crawler: " + "; ".join(f"{when} {c['state']}, {c['items_per_minute']} items per minute"
                                          for when, c in card["crawler"].items()) + ".", ""]
    bad = [c for c in card["checks"] if c["status"] in ("fail", "warn")]
    lines.append("## Failed and warned checks" if bad else "## Failed and warned checks: none")
    for c in bad:
        lines.append(f"- **{c['status']}** `{c['name']}`: {c['detail']}")
        lines += [f"  - {e}" for e in c["evidence"][:8]]
    na = [c for c in card["checks"] if c["status"] in ("na", "skip")]
    if na:
        lines += ["", "## Not applicable or skipped"] + [f"- `{c['name']}` ({c['status']}): {c['detail']}" for c in na]
    lines += ["", "## Budgets", "", "| Budget | Limit | Measured | Status |", "|---|---|---|---|"]
    for b in card["budgets"]:
        v = "none" if b["value"] is None else f"{b['value']:.3g}"
        lines.append(f"| {b['name']} | {b['limit']} {b['unit']} | {v} | {b['status']} |")
    lines += ["", "## Slowest five"]
    for kind in ("thumb", "still", "preview"):
        top = slowest([f for f in card["frames"] if f["kind"] == kind])
        lines.append(f"- {kind}: " + (", ".join(f"item {r['item_id']} {r['wall_s']} s" for r in top) or "none"))
    for kind in ("meme", "strip", "clip"):
        top = slowest([r for r in card["renders"] if r["kind"] == kind])
        lines.append(f"- {kind}: " + (", ".join(f"item {r['item_id']}{'/' + r['format'] if r.get('format') else ''} {r['wall_s']} s" for r in top) or "none"))
    top = sorted((r for r in card["search"] if isinstance(r.get("server_ms"), (int, float))), key=lambda r: -r["server_ms"])[:5]
    lines.append("- search (server ms): " + (", ".join(f"{r['label']} {r['server_ms']:.0f}" for r in top) or "none"))
    st = card["strata"] or {}
    lines += ["", f"## Strata covered ({len(card['sample'])} items)"]
    for dim, vals in (st.get("covered") or {}).items():
        lines.append(f"- {dim}: " + ", ".join(f"{k}={n}" for k, n in vals.items()))
    for dim, vals in (st.get("not_found") or {}).items():
        lines.append(f"- not found in {dim}: {', '.join(vals)}")
    if st.get("not_exposed"):
        lines.append(f"- not exposed by the item API: {', '.join(st['not_exposed'])}")
    caps = card["render_caps"]
    left = {k: n for k, n in caps["left_out"].items() if n}
    if left:
        lines += ["", "Left out by the render caps: " + ", ".join(f"{k} {n}" for k, n in left.items())]
    if card["legit_4xx"]:
        lines += ["", "Refused for a recognised cause: " + "; ".join(f"{p['label']} {p['status']}" for p in card["legit_4xx"])]
    return "\n".join(lines) + "\n"


def default_out(now: dt.datetime | None = None) -> Path:
    stamp = (now or dt.datetime.now(dt.UTC)).strftime("%Y%m%dT%H%M%SZ")
    return REPO_ROOT / ".local" / "real-media-gate" / stamp


def write_scorecard(card: dict[str, Any], out: Path, titles: set[str]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    hide = set() if card["titles_included"] else titles
    safe = scrub(card, hide)
    (out / "scorecard.json").write_text(json.dumps(safe, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (out / "scorecard.md").write_text(scrub(markdown(card), hide), encoding="utf-8")


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="run_real_media_gate.py", description="Check a running Plexiac instance on its real library.")
    ap.add_argument("url", help="address of the instance, for example http://127.0.0.1:7600")
    ap.add_argument("--out", type=Path, help="folder for scorecard.json and scorecard.md (default .local/real-media-gate/<UTC time>/)")
    ap.add_argument("--sample", type=int, default=24)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--concurrency", type=int, default=1, choices=(1, 2))
    ap.add_argument("--max-frames", type=int, default=40)
    ap.add_argument("--max-memes", type=int, default=6)
    ap.add_argument("--max-strips", type=int, default=4)
    ap.add_argument("--max-clips", type=int, default=6)
    ap.add_argument("--failed-warn", type=int, default=25, help="warn when more jobs than this have failed")
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--container", help="docker container name: read restart count, OOM kill and health before and after")
    ap.add_argument("--with-titles", action="store_true", help="put film and show titles in the scorecard files")
    a = ap.parse_args(argv)
    for name in ("sample", "max_frames", "max_memes", "max_strips", "max_clips"):
        if getattr(a, name) < 0:
            ap.error(f"--{name.replace('_', '-')} cannot be negative")
    return a


def main(argv: list[str] | None = None, *, runner: Callable[[list[str]], str] | None = None,
         sleep: Callable[[float], None] = time.sleep) -> int:
    a = parse_args(sys.argv[1:] if argv is None else argv)
    o = Options(base=a.url, sample=a.sample, seed=a.seed, concurrency=a.concurrency, max_frames=a.max_frames,
                max_memes=a.max_memes, max_strips=a.max_strips, max_clips=a.max_clips, failed_warn=a.failed_warn,
                with_titles=a.with_titles, container=a.container, timeout=a.timeout)
    try:
        client = Client(o.base, max_inflight=o.concurrency, timeout=o.timeout, sleep=sleep)
    except ValueError as e:
        print(f"usage error: {e}", file=sys.stderr)
        return 2
    gate = Gate(o, client, runner)
    card = gate.run()
    out = a.out or default_out()
    write_scorecard(card, out, gate.titles)
    line = f"real-media gate: {verdict_text(card)}  " + ", ".join(f"{n} {k}" for k, n in sorted(card["check_counts"].items()))
    print(scrub(line, gate.titles))
    for c in card["checks"]:
        if c["status"] in ("fail", "warn"):
            print(scrub(f"  {c['status']}: {c['name']}: {c['detail']}", gate.titles))
    for b in card["budgets"]:
        if b["status"] == "fail":
            print(f"  over budget: {b['name']} {b['value']:.3g} > {b['limit']} {b['unit']}")
    print(f"scorecard: {out}")
    if not card["reachable"]:
        return 2
    return 0 if card["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
