#!/usr/bin/env python3
"""A long random session against a running instance, watching memory and open files for growth.

    python scripts/soak.py http://127.0.0.1:7590 plexiac-gate OUT_DIR [--minutes 20] [--seed N] [--items 1-12]

Boots nothing. The instance is already running in a container started the way the gate starts it (2 GB limit, the folder
`scripts/gate` mounted at /tmp/gate), and CONTAINER is its name. For MINUTES the script sends a seeded random mix of searches,
cue and still fetches, memes, strips and short clips (at most two requests in flight, a 429 waited out), and every 30 s takes a
point: the in-container sampler's newest line (memory, app RSS, FFmpeg) plus the app's open file count. Then `verdict` judges
the points and the answers. Exit code 0 means every check held; a check that could not run counts as a failure.

Standard library plus the `docker` CLI. Writes OUT_DIR/soak.json, soak.md and samples.csv (and appends the table to
$GITHUB_STEP_SUMMARY when set). See docs/qa/nightly.md.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import http.client
import json
import os
import random
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import container_gate as gate  # noqa: E402  (the gate owns the HTTP client and the sampler)

# ---- the limits: the only place a soak limit lives. Tighten after calibration; never loosen without the owner. -----------
# shortcut: provisional. The slope and the 15% rule are set from reasoning, not yet from three calibration runs on a Docker host
# (docs/qa/nightly.md). Set the slope to about 2x the largest slope those runs show, then tighten.
LIMITS = {"warm_up": 0.20, "rss_slope_mib_per_hour": 24.0, "last_quarter_over_second": 1.15, "fd_slack": 5, "min_points": 8,
          "memory_held_gib": 1.2}
MAX_IN_FLIGHT = 2
MAX_RETRY_WAIT_S = 10.0
POINT_EVERY_S = 30.0


# ---- the verdict: pure functions, no Docker ---------------------------------------------------------------------------

def slope_mib_per_hour(series: list[tuple[float, float]]) -> float:
    """Least-squares slope of (seconds, KiB) pairs, in MiB per hour. Fewer than two points give 0."""
    n = len(series)
    if n < 2:
        return 0.0
    mx = sum(t for t, _ in series) / n
    my = sum(v for _, v in series) / n
    den = sum((t - mx) ** 2 for t, _ in series)
    if den == 0:
        return 0.0
    return sum((t - mx) * (v - my) for t, v in series) / den * 3600 / 1024


def _quarters(rows: list[Any]) -> list[list[Any]]:
    n = len(rows)
    return [rows[n * i // 4:n * (i + 1) // 4] for i in range(4)]


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def verdict(samples: list[dict[str, Any]], requests: list[dict[str, Any]], *, healthy: bool | None,
            limits: dict[str, float] | None = None) -> list[dict[str, Any]]:
    """Rows of {name, ok, detail}. `samples` are the 30 s points (ts, app_kb, peak, held, held_peak, oom_kill, fds); `requests` are
    {path, status, s} with status None for a dropped connection. The first fifth of the run is discarded as warm-up."""
    lim = {**LIMITS, **(limits or {})}
    rows: list[dict[str, Any]] = []

    def row(name: str, ok: bool, detail: str) -> None:
        rows.append({"name": name, "ok": bool(ok), "detail": detail})

    # A point is only a point when the sampler gave a new line since the one before: a dead or stalled sampler leaves the
    # probe copying its last line again and again, and that flat series must not read as a steady run.
    stamped = [s for s in samples if s.get("ts") is not None]
    usable: list[dict[str, Any]] = []
    run_len = longest_run = 0
    for s in stamped:
        if usable and s["ts"] == usable[-1]["ts"]:
            run_len += 1
            longest_run = max(longest_run, run_len)
        else:
            usable.append(s)
            run_len = 0
    enough = len(usable) >= lim["min_points"]
    # One repeat is fine (the closing point can land within a second of the one before it); two in a row means the
    # sampler gave no new line for a whole point interval and more.
    stalled = longest_run >= 2
    detail = f"{len(usable)} distinct sample times in {len(samples)} points, need {lim['min_points']}"
    if stalled:
        detail += f"; the sampler gave no new line for {longest_run} points in a row, so it stalled or stopped"
    row("samples", enough and not stalled, detail)
    dead = next((i for i, s in enumerate(samples) if s.get("sampler_alive") is False), None)
    unread = next((i for i, s in enumerate(samples) if s.get("sampler_alive") is None), None)      # a missing key reads as None
    if not samples:
        row("sampler_alive", False, "no point was read")
    elif dead is not None:
        row("sampler_alive", False, f"the sampler process had exited by point {dead + 1} of {len(samples)}")
    elif unread is not None:
        row("sampler_alive", False, f"the sampler's state was not read at point {unread + 1} of {len(samples)}")
    else:
        row("sampler_alive", True, "alive at every point")
    row("requests", bool(requests), f"{len(requests)} requests")
    bad = [r for r in requests if r["status"] is None or r["status"] >= 500]
    row("no_5xx", not bad, f"{len(bad)} of {len(requests)} answered 5xx or dropped" + (f", first {bad[0]['path']}" if bad else ""))

    ooms = [s["oom_kill"] for s in usable if s.get("oom_kill") is not None]
    row("oom_kill", bool(ooms) and max(ooms) == 0, f"counter {max(ooms)}" if ooms else "no counter read")
    # memory.peak counts the file cache of every render written to the cache folder, which the kernel drops when it needs
    # the room, so over a long run it says how much was written, not how close the container came to its limit. The check
    # is on what cannot be dropped; memory.peak is printed beside it.
    held = [s["held_peak"] for s in usable if s.get("held_peak") is not None]
    peaks = [s["peak"] for s in usable if s.get("peak") is not None]
    top = max(held) / 2**30 if held else None
    total = f"; memory.peak with file cache {max(peaks) / 2**30:.2f} GiB" if peaks else ""
    unmeasured = sum(s.get("held") is None for s in usable)      # held_peak is carried forward, so it cannot show this
    detail = f"{top:.2f} GiB, limit {lim['memory_held_gib']}{total}" if top is not None else "no reading"
    if top is not None and unmeasured:
        detail += f"; not read at {unmeasured} of {len(usable)} points"
    row("memory_held", top is not None and not unmeasured and top <= lim["memory_held_gib"], detail)

    settled = usable[int(len(usable) * lim["warm_up"]):]
    rss = [(s["ts"], s["app_kb"]) for s in settled if s.get("app_kb")]
    if enough and len(rss) >= 4:
        slope = slope_mib_per_hour(rss)
        row("rss_slope", slope <= lim["rss_slope_mib_per_hour"], f"{slope:.1f} MiB/h, limit {lim['rss_slope_mib_per_hour']}")
        q = _quarters(rss)
        q2, q4 = _mean([v for _, v in q[1]]), _mean([v for _, v in q[3]])
        row("rss_quarters", q2 > 0 and q4 <= q2 * lim["last_quarter_over_second"],
            f"last quarter {q4 / 1024:.1f} MiB, second {q2 / 1024:.1f} MiB, at most {lim['last_quarter_over_second']}x")
    else:
        row("rss_slope", False, "not enough app readings")
        row("rss_quarters", False, "not enough app readings")

    fds = [s["fds"] for s in settled if s.get("fds") is not None]
    if enough and len(fds) >= 4:
        q = _quarters(fds)
        allowed = max(q[1]) + lim["fd_slack"]
        row("fd_growth", fds[-1] <= allowed, f"{fds[-1]} open at the end, at most {allowed} (second-quarter max {max(q[1])} + {lim['fd_slack']})")
    else:
        row("fd_growth", False, "no open-file counts")
    row("healthy_at_end", healthy is True, {True: "healthy", False: "not healthy", None: "not checked"}[healthy])
    return rows


def passed(rows: list[dict[str, Any]]) -> bool:
    return bool(rows) and all(r["ok"] for r in rows)


# ---- the request mix ---------------------------------------------------------------------------------------------------

JUNK = ["", "a", "é", "zzzzqx", "the", "x" * 400, "%", "\"quoted phrase\"", "a b c d e f g h i j k l m n o p"]
FORMATS = ["gif", "webp", "mp4"]


def plan_step(rng: random.Random, items: list[dict[str, Any]]) -> tuple[str, str, Any]:
    """One request: (method, path, body). Reads, plus the three render routes; nothing that changes settings, the library or the
    Plex connection. `items` are {id, duration_ms, words}."""
    it = rng.choice(items)
    dur = max(2000, int(it["duration_ms"]))
    kind = rng.choices(["search", "item", "cues", "frame", "meme", "strip", "clip"], [30, 8, 8, 24, 8, 6, 16])[0]
    if kind == "search":
        pool = [w for i in items for w in i["words"]] + JUNK
        return "GET", f"/api/search?q={quote(rng.choice(pool))}&page_size={rng.choice([1, 20, 100])}", None
    if kind == "item":
        return "GET", f"/api/items/{it['id']}", None
    if kind == "cues":
        return "GET", f"/api/items/{it['id']}/cues?around={rng.randrange(0, 200)}&radius={rng.choice([0, 5, 50])}", None
    if kind == "frame":
        return "GET", f"/api/frame?item={it['id']}&t={rng.randrange(0, dur)}&accurate={rng.choice(['true', 'false'])}", None
    if kind == "meme":
        return "POST", "/api/meme", {"item": it["id"], "t": rng.randrange(0, dur),
                                     "boxes": [{"text": rng.choice(JUNK[1:6]), "position": rng.choice(["top", "bottom"])}]}
    if kind == "strip":
        return "POST", "/api/strip", {"panels": [{"item": it["id"], "t": rng.randrange(0, dur)} for _ in range(rng.randint(2, 4))]}
    start = rng.randrange(0, dur - 1000)
    return "POST", "/api/clip", {"item": it["id"], "start": start, "end": min(dur, start + rng.randint(500, 3000)),
                                 "format": rng.choice(FORMATS)}


# ---- the run -----------------------------------------------------------------------------------------------------------

@dataclass
class Result:
    requests: list[dict[str, Any]] = field(default_factory=list)
    points: list[dict[str, Any]] = field(default_factory=list)


def run(call: Callable[..., tuple[int, dict[str, str], bytes]], read_point: Callable[[], dict[str, Any]],
        items: list[dict[str, Any]], *, seed: int, seconds: float, point_every: float = POINT_EVERY_S) -> Result:
    """Walk for `seconds`, two workers at most, taking a point every `point_every`. `call(method, path, body)` returns
    (status, headers, payload); an OSError or http.client.HTTPException from it is a dropped connection."""
    result = Result()
    deadline = time.monotonic() + seconds

    def worker(n: int) -> None:
        rng = random.Random(f"{seed}/{n}")  # noqa: S311 - seeded for repeatable test input, not for secrets
        while time.monotonic() < deadline:
            method, path, body = plan_step(rng, items)
            t0 = time.monotonic()
            try:
                status, headers, _ = call(method, path, body)
            except (OSError, http.client.HTTPException):
                # A dropped connection is any connection-level error the client raises: OSError (reset, refused, timed
                # out) and http.client.HTTPException (IncompleteRead, BadStatusLine and the like). gate.Http.call
                # re-raises exactly these two. Anything else is a bug in the script and should stop the run.
                status, headers = None, {}
            result.requests.append({"path": path[:90], "status": status, "s": round(time.monotonic() - t0, 3)})
            if status == 429:
                time.sleep(min(MAX_RETRY_WAIT_S, max(0.0, float(headers.get("retry-after", "1") or 1))))

    with concurrent.futures.ThreadPoolExecutor(MAX_IN_FLIGHT) as pool:
        futures = [pool.submit(worker, n) for n in range(MAX_IN_FLIGHT)]
        while not all(f.done() for f in futures):
            result.points.append(read_point())
            for _ in range(int(point_every * 20) or 1):
                if all(f.done() for f in futures):
                    break
                time.sleep(0.05)
        for f in futures:
            f.result()
    result.points.append(read_point())
    return result


# ---- the real instance -------------------------------------------------------------------------------------------------

class Probe:
    """Point reader for a running container: the gate's Sampler for memory, `docker exec` for the open file count."""

    FDS = "import sys; sys.path.insert(0, '/tmp/gate'); import sampler; print(sampler.app_fds())"

    def __init__(self, container: str) -> None:
        self.container = container
        self.sampler = gate.Sampler(container)

    def __call__(self) -> dict[str, Any]:
        latest = dict(self.sampler.samples[-1]) if self.sampler.samples else {}
        r = gate.in_container(self.container, ["python", "-c", self.FDS], timeout=30)
        text = r.stdout.decode(errors="replace").strip() if r.returncode == 0 else ""
        latest["fds"] = int(text) if text.isdigit() else None
        latest.setdefault("ts", None)
        latest["sampler_alive"] = self.sampler.alive()
        return latest

    def stop(self) -> None:
        self.sampler.stop()


def parse_items(spec: str) -> list[int]:
    out: list[int] = []
    for part in spec.split(","):
        lo, _, hi = part.partition("-")
        out.extend(range(int(lo), int(hi or lo) + 1))
    return out


def discover(http: Any, ids: list[int]) -> list[dict[str, Any]]:
    """The items that answer, with their length and a few words from their own cues (for search terms)."""
    found = []
    for i in ids:
        try:
            st, _, body, _ = http.call("GET", f"/api/items/{i}", timeout=30)
            if st != 200:
                continue
            duration = json.loads(body).get("duration_ms") or 0
            st, _, body, _ = http.call("GET", f"/api/items/{i}/cues?around=10&radius=50", timeout=30)
            text = " ".join(c["text"] for c in json.loads(body).get("cues", [])) if st == 200 else ""
        except (OSError, http.client.HTTPException, ValueError):
            continue
        words = sorted({w for w in text.lower().split() if w.isalpha() and len(w) > 3})[:40]
        if duration > 0:
            found.append({"id": i, "duration_ms": duration, "words": words})
    return found


def markdown(report: dict[str, Any]) -> str:
    lines = [f"## Soak run ({report['minutes']} min, seed {report['seed']}): {'pass' if report['passed'] else 'FAIL'}", "",
             f"{report['requests']} requests, {report['points']} points.", "", "| Check | Result | Detail |", "|---|---|---|"]
    lines += [f"| {r['name']} | {'ok' if r['ok'] else 'FAIL'} | {r['detail']} |" for r in report["rows"]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("url")
    ap.add_argument("container")
    ap.add_argument("out", type=Path)
    ap.add_argument("--minutes", type=float, default=5.0)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--items", default="1-12", help="item ids to use, as 1-12 or 1,3,7")
    a = ap.parse_args(argv)
    seed = a.seed if a.seed is not None else random.SystemRandom().randrange(2**31)
    port = urlsplit(a.url).port
    if port is None or urlsplit(a.url).hostname not in ("127.0.0.1", "localhost"):
        print("soak: the URL must be http://127.0.0.1:PORT of a container on this host", file=sys.stderr)
        return 2
    print(f"soak: seed {seed}, {a.minutes} minutes", flush=True)
    server = gate.Http(port)                # not `http`: the except below needs the module
    items = discover(server, parse_items(a.items))
    probe = Probe(a.container)
    rows: list[dict[str, Any]]
    try:
        if not items:
            result, rows = Result(), [{"name": "items", "ok": False, "detail": "no item answered"}]
        else:
            def call(method: str, path: str, body: Any) -> tuple[int, dict[str, str], bytes]:
                st, hd, payload, _ = server.call(method, path, body, timeout=300)
                return st, hd, payload
            result = run(call, probe, items, seed=seed, seconds=a.minutes * 60)
            try:
                healthy = server.call("GET", "/healthz", timeout=30)[0] == 200
            except (OSError, http.client.HTTPException):
                healthy = False
            rows = verdict(result.points, result.requests, healthy=healthy)
    finally:
        probe.stop()
    ok = passed(rows)
    report = {"seed": seed, "minutes": a.minutes, "passed": ok, "requests": len(result.requests), "points": len(result.points),
              "limits": LIMITS, "rows": rows}
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "soak.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    (a.out / "soak.md").write_text(markdown(report), encoding="utf-8")
    keys = ["ts", "app_kb", "cur", "peak", "held", "held_peak", "oom_kill", "fds", "ffn", "sampler_alive"]
    with open(a.out / "samples.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(keys)
        w.writerows([[p.get(k) for k in keys] for p in result.points])
    print(markdown(report))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(markdown(report))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
