#!/usr/bin/env python3
"""Boot the built product image under its 2 GB limit, drive it over HTTP and measure it against fixed budgets.

    python scripts/container_gate.py IMAGE FIXTURES_DIR OUT_DIR [--calibrate] [--port 7590] [--name plexiac-gate]

Standard library plus the `docker` CLI only. Exit code 0 means every budget held and every check ran and passed; a check
that could not run counts as a failure, never as a pass. Writes OUT_DIR/gate-metrics.json and OUT_DIR/gate-summary.md
(and appends the table to $GITHUB_STEP_SUMMARY when set). See docs/qa/container-gate.md.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import hashlib
import http.client
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
GATE_DIR = HERE / "gate"
SCHEMA_VERSION = 1

# ---- THE budget table: the only place a limit lives. Tighten after calibration; never loosen without the owner. ------
# name, limit, unit, what it bounds. Every budget is "value must be at most limit".
BUDGETS: list[dict[str, Any]] = [
    {"name": "oom_kill", "limit": 0, "unit": "count", "what": "kernel out-of-memory kills in the container"},
    {"name": "memory_peak", "limit": 1.6, "unit": "GiB", "what": "container memory.peak over the whole run"},
    {"name": "ffmpeg_rss_sum_max", "limit": 1024, "unit": "MiB", "what": "largest total of all FFmpeg/ffprobe RSS at one sample"},
    {"name": "ffmpeg_rss_single_max", "limit": 640, "unit": "MiB", "what": "largest RSS of any single FFmpeg/ffprobe process"},
    {"name": "app_rss_idle", "limit": 250, "unit": "MiB", "what": "app process RSS at idle"},
    {"name": "thumb_cold_p95_long", "limit": 1.0, "unit": "s", "what": "cold preview thumbnail p95, long fixture"},
    {"name": "thumb_first_long", "limit": 1.0, "unit": "s", "what": "very first preview thumbnail of the long item"},
    {"name": "thumb_cold_p95_4k", "limit": 3.0, "unit": "s", "what": "cold preview thumbnail p95, 4K fixture"},
    {"name": "thumb_first_4k", "limit": 3.0, "unit": "s", "what": "very first preview thumbnail of a 4K item (worst of two)"},
    {"name": "thumb_cached_p95", "limit": 150, "unit": "ms", "what": "cached thumbnail p95"},
    {"name": "still_cold_long", "limit": 2.0, "unit": "s", "what": "cold accurate still, long fixture"},
    {"name": "still_cold_4k", "limit": 4.0, "unit": "s", "what": "cold accurate still, 4K (worst of two)"},
    {"name": "clip_m20_gif", "limit": 10.0, "unit": "s", "what": "4 s GIF from minute 20 of the long fixture"},
    {"name": "clip_m20_webp", "limit": 8.0, "unit": "s", "what": "4 s WebP from minute 20"},
    {"name": "clip_m20_mp4", "limit": 8.0, "unit": "s", "what": "4 s MP4 from minute 20"},
    {"name": "clip_ratio_gif", "limit": 2.0, "unit": "x", "what": "GIF minute-20 time over minute-1 time (minute 1 floored at 0.5 s)"},
    {"name": "clip_ratio_webp", "limit": 2.0, "unit": "x", "what": "WebP minute-20 time over minute-1 time (floored at 0.5 s)"},
    {"name": "clip_ratio_mp4", "limit": 2.0, "unit": "x", "what": "MP4 minute-20 time over minute-1 time (floored at 0.5 s)"},
    {"name": "clip_4k_gif", "limit": 30.0, "unit": "s", "what": "2 s GIF from a 4K fixture (worst of two)"},
    {"name": "clip_4k_webp", "limit": 20.0, "unit": "s", "what": "2 s WebP from a 4K fixture (worst of two)"},
    {"name": "clip_4k_mp4", "limit": 20.0, "unit": "s", "what": "2 s MP4 from a 4K fixture (worst of two)"},
    {"name": "strip_long", "limit": 10.0, "unit": "s", "what": "4-panel strip, long fixture"},
    {"name": "strip_4k", "limit": 20.0, "unit": "s", "what": "4-panel strip, 4K fixture"},
    {"name": "ffmpeg_after_cancel", "limit": 0, "unit": "count", "what": "FFmpeg processes 2 s after the client cancelled"},
    {"name": "sigterm_exit", "limit": 10.0, "unit": "s", "what": "time for the container to exit after SIGTERM"},
    {"name": "sigterm_exit_code", "limit": 0, "unit": "code", "what": "container exit code after SIGTERM"},
    {"name": "ffmpeg_after_sigterm", "limit": 0, "unit": "count", "what": "samples with FFmpeg running after the app was gone or 10 s after SIGTERM"},
    {"name": "http_5xx", "limit": 0, "unit": "count", "what": "responses with a 5xx status, anywhere in the run"},
    {"name": "pressure_bad_answers", "limit": 0, "unit": "count", "what": "pressure answers that were not a result or a 429 with Retry-After"},
    {"name": "rootfs_stray_writes", "limit": 0, "unit": "count", "what": "changed paths outside /data and /tmp (docker diff) plus successful writes to the read-only root"},
    {"name": "media_changes", "limit": 0, "unit": "count", "what": "fixture files whose hash changed"},
]

# Yes/no checks. Each must run and pass. Names only; the code below fills them in.
CHECKS: list[str] = [
    "seed_subtitle_ingest", "shape_interlaced", "shape_anamorphic", "shape_vfr", "meme_renders", "search_hit_still_matches",
    "gif_palette_from_clip_m20", "gif_palette_from_clip_m1", "still_colour_matches_scene", "limits_endpoint",
    "all_formats_valid", "pressure_ran", "read_only_root",
]

P95 = 0.95
RATIO_FLOOR_S = 0.5   # a minute-1 render faster than this counts as this long, so timer noise cannot trip the ratio


def p95(values: list[float]) -> float:
    """Nearest-rank 95th percentile (the smallest value with at least 95 % of the samples at or below it)."""
    if not values:
        raise ValueError("p95 of nothing")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(P95 * len(ordered)) - 1)]


def slack_ratio(value: float, limit: float) -> float | None:
    """How many times over the limit the value could go: limit / value. None when either is zero (nothing to compare)."""
    if value <= 0 or limit <= 0:
        return None
    return limit / value


def suggest_limit(value: float, limit: float) -> float | None:
    """A tighter limit (value x 1.5, two significant figures) when the slack is above 2x; otherwise None."""
    s = slack_ratio(value, limit)
    if s is None or s <= 2.0:
        return None
    raw = value * 1.5
    digits = 1 - math.floor(math.log10(raw))
    return round(raw, digits)


def evaluate(measurements: dict[str, float | None], budgets: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """One result per budget. A missing or None measurement is status 'not_run', which is a failure."""
    out = []
    for b in budgets if budgets is not None else BUDGETS:
        value = measurements.get(b["name"])
        row = {"name": b["name"], "limit": b["limit"], "unit": b["unit"], "what": b["what"], "value": value}
        if value is None or (isinstance(value, float) and math.isnan(value)):
            row.update(status="not_run", passed=False, slack=None)
        else:
            ok = value <= b["limit"]
            row.update(status="pass" if ok else "fail", passed=ok, slack=slack_ratio(value, b["limit"]))
        out.append(row)
    return out


def evaluate_checks(results: dict[str, dict[str, Any]], names: list[str] | None = None) -> list[dict[str, Any]]:
    out = []
    for name in names if names is not None else CHECKS:
        r = results.get(name)
        if r is None or r.get("ok") is None:
            out.append({"name": name, "status": "not_run", "passed": False, "detail": (r or {}).get("detail", "did not run")})
        else:
            out.append({"name": name, "status": "pass" if r["ok"] else "fail", "passed": bool(r["ok"]), "detail": r.get("detail", "")})
    return out


def verdict(budget_rows: list[dict[str, Any]], check_rows: list[dict[str, Any]]) -> bool:
    return all(r["passed"] for r in budget_rows) and all(r["passed"] for r in check_rows)


def calibration_advice(budget_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in budget_rows:
        if r["value"] is None:
            continue
        s = suggest_limit(r["value"], r["limit"])
        if s is not None:
            out.append({"name": r["name"], "value": r["value"], "limit": r["limit"], "slack": r["slack"], "suggested": s, "unit": r["unit"]})
    return out


def build_report(*, image: str, digest: str, ffmpeg: str, key: str, calibrate: bool, measurements: dict[str, float | None],
                 checks: dict[str, dict[str, Any]], detail: dict[str, Any]) -> dict[str, Any]:
    rows = evaluate(measurements)
    crows = evaluate_checks(checks)
    report: dict[str, Any] = {"schema": SCHEMA_VERSION, "image": image, "image_digest": digest, "ffmpeg": ffmpeg, "fixture_key": key,
                              "calibrate": calibrate, "passed": verdict(rows, crows), "budgets": rows, "checks": crows,
                              "measurements": measurements, "detail": detail}
    if calibrate:
        report["calibration"] = calibration_advice(rows)
    return report


def _fmt(v: Any) -> str:
    if v is None:
        return "-"
    return f"{v:.3g}" if isinstance(v, float) else str(v)


def markdown(report: dict[str, Any]) -> str:
    lines = [f"### Container gate: {'PASS' if report['passed'] else 'FAIL'}", "",
             f"Image `{report['image_digest'] or report['image']}`, {report['ffmpeg']}, fixtures `{report['fixture_key']}`", "",
             "| Budget | Value | Limit | Slack | Result |", "|---|---:|---:|---:|---|"]
    for r in report["budgets"]:
        slack = f"{r['slack']:.2f}x" if r["slack"] else "-"
        lines.append(f"| {r['name']} | {_fmt(r['value'])} {r['unit']} | {_fmt(r['limit'])} {r['unit']} | {slack} | {r['status']} |")
    lines += ["", "| Check | Result | Detail |", "|---|---|---|"]
    lines += [f"| {c['name']} | {c['status']} | {str(c['detail'])[:120]} |" for c in report["checks"]]
    if report.get("calibration"):
        lines += ["", "Budgets with more than 2x slack (suggested tighter limits):", ""]
        lines += [f"- {c['name']}: measured {_fmt(c['value'])} {c['unit']}, limit {_fmt(c['limit'])}, suggest {_fmt(c['suggested'])}"
                  for c in report["calibration"]]
    return "\n".join(lines) + "\n"


# ---- samples ---------------------------------------------------------------------------------------------------------

def summarise_samples(samples: list[dict[str, Any]]) -> dict[str, float | None]:
    """Reduce the in-container sampler lines to the run-wide figures. Empty input gives Nones (not run)."""
    if not samples:
        return {"ffmpeg_rss_sum_max": None, "ffmpeg_rss_single_max": None, "memory_peak": None, "oom_kill": None}
    sums = [sum(s["ffmpeg"]) for s in samples]
    singles = [max(s["ffmpeg"]) for s in samples if s["ffmpeg"]] or [0]
    peaks = [s["peak"] for s in samples if s.get("peak") is not None]
    cur = [s["cur"] for s in samples if s.get("cur") is not None]
    ooms = [s["oom_kill"] for s in samples if s.get("oom_kill") is not None]
    peak = max(peaks) if peaks else (max(cur) if cur else None)
    return {"ffmpeg_rss_sum_max": max(sums) / 1024, "ffmpeg_rss_single_max": max(singles) / 1024,
            "memory_peak": peak / 2**30 if peak is not None else None, "oom_kill": float(max(ooms)) if ooms else None}


def ffmpeg_left_after(samples: list[dict[str, Any]], t_signal: float, grace_s: float = 10.0) -> int:
    """Samples that show FFmpeg running once the app was gone, or later than `grace_s` after the signal."""
    return sum(1 for s in samples if s["ffmpeg"] and s["ts"] >= t_signal and (s["app_kb"] == 0 or s["ts"] > t_signal + grace_s))


# ---- docker and http plumbing ----------------------------------------------------------------------------------------

def docker(*args: str, check: bool = True, timeout: float = 600, input: bytes | None = None) -> subprocess.CompletedProcess:
    r = subprocess.run(["docker", *args], capture_output=True, timeout=timeout, input=input)
    if check and r.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:3])} failed ({r.returncode}): {r.stderr.decode(errors='replace')[-400:]}")
    return r


class Http:
    """Plain http.client calls against the container; counts every 5xx and dropped connection."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.five_xx = 0
        self.dropped = 0
        self.log: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def call(self, method: str, path: str, body: Any = None, timeout: float = 240) -> tuple[int, dict[str, str], bytes, float]:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        t0 = time.monotonic()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            payload = resp.read()
            status, hdrs = resp.status, {k.lower(): v for k, v in resp.getheaders()}
            conn.close()
        except (OSError, http.client.HTTPException):
            with self._lock:
                self.dropped += 1
            raise
        dt = time.monotonic() - t0
        with self._lock:
            if status >= 500:
                self.five_xx += 1
            self.log.append({"method": method, "path": path[:90], "status": status, "s": round(dt, 3), "bytes": len(payload)})
        return status, hdrs, payload, dt


class Sampler:
    """Starts sampler.py inside the container and keeps its lines."""

    def __init__(self, container: str) -> None:
        self.samples: list[dict[str, Any]] = []
        self.proc = subprocess.Popen(["docker", "exec", container, "python", "/tmp/gate/sampler.py"], stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self._t = threading.Thread(target=self._read, daemon=True)
        self._t.start()

    def _read(self) -> None:
        assert self.proc.stdout
        for line in self.proc.stdout:
            with contextlib.suppress(ValueError):
                self.samples.append(json.loads(line))

    def since(self, t: float) -> list[dict[str, Any]]:
        return [s for s in list(self.samples) if s["ts"] >= t]

    def wait_for(self, pred: Callable[[dict[str, Any]], bool], after: float, timeout: float) -> dict[str, Any] | None:
        end = time.time() + timeout
        while time.time() < end:
            for s in self.since(after):
                if pred(s):
                    return s
            time.sleep(0.05)
        return None

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def in_container(container: str, cmd: list[str], data: bytes | None = None, timeout: float = 120) -> subprocess.CompletedProcess:
    return docker("exec", *(["-i"] if data is not None else []), container, *cmd, input=data, timeout=timeout, check=False)


def probe_bytes(container: str, data: bytes, suffix: str) -> dict[str, Any]:
    """ffprobe, run inside the container, on a copy of the returned bytes kept in its /tmp."""
    path = f"/tmp/gate-probe{suffix}"
    w = in_container(container, ["sh", "-c", f"cat > {path}"], data)
    if w.returncode != 0:
        raise RuntimeError("could not stage a file in the container")
    try:
        r = in_container(container, ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                                     "stream=codec_name,width,height,sample_aspect_ratio,avg_frame_rate,nb_read_frames:format=duration",
                                     "-of", "json", path])
        j = json.loads(r.stdout or b"{}")
    finally:
        in_container(container, ["rm", "-f", path])
    s = (j.get("streams") or [{}])[0]
    sar = s.get("sample_aspect_ratio") or "1:1"
    sn, _, sd = sar.partition(":")
    ratio = (int(sn) / int(sd)) if sd.isdigit() and int(sd) and sn.isdigit() and int(sn) else 1.0
    num, _, den = (s.get("avg_frame_rate") or "0/1").partition("/")
    return {"codec": s.get("codec_name"), "width": s.get("width"), "height": s.get("height"), "sar": ratio,
            "dar": (s["width"] / s["height"] * ratio) if s.get("width") and s.get("height") else None,
            "fps": float(num) / float(den or 1) if float(den or 1) else 0.0, "frames": int(s.get("nb_read_frames") or 0),
            "duration": float((j.get("format") or {}).get("duration") or 0)}


def mean_chroma(container: str, data: bytes, suffix: str) -> tuple[int, int, int]:
    """(Y, U, V) averaged over the centre of the picture (clear of letterbox bars), measured inside the container."""
    path = f"/tmp/gate-colour{suffix}"
    in_container(container, ["sh", "-c", f"cat > {path}"], data)
    try:
        r = in_container(container, ["ffmpeg", "-v", "error", "-i", path, "-frames:v", "1", "-vf",
                                     "crop=iw/2:ih/2,scale=1:1:flags=area,format=yuv444p", "-f", "rawvideo", "-"])
    finally:
        in_container(container, ["rm", "-f", path])
    if len(r.stdout) < 3:
        raise RuntimeError("could not measure the colour of a returned picture")
    return r.stdout[0], r.stdout[1], r.stdout[2]


def nearest_hue(u: int, v: int, palette: list[tuple[int, int]]) -> int:
    """Index of the palette entry whose direction from neutral grey is closest to (u, v)."""
    ang = math.atan2(v - 128, u - 128)

    def diff(p: tuple[int, int]) -> float:
        d = abs(math.atan2(p[1] - 128, p[0] - 128) - ang)
        return min(d, 2 * math.pi - d)
    return min(range(len(palette)), key=lambda i: diff(palette[i]))


# ---- the run -----------------------------------------------------------------------------------------------------------

class Gate:
    def __init__(self, a: argparse.Namespace) -> None:
        self.a = a
        self.fx = Path(a.fixtures).resolve()
        self.out = Path(a.out).resolve()
        self.manifest = json.loads((self.fx / "manifest.json").read_text(encoding="utf-8"))
        self.files = {f["name"]: f for f in self.manifest["files"]}
        self.name = a.name
        self.http = Http(a.port)
        self.m: dict[str, float | None] = {}
        self.c: dict[str, dict[str, Any]] = {}
        self.detail: dict[str, Any] = {"errors": []}
        self.ids: dict[str, int] = {}
        self.sampler: Sampler | None = None
        self.data_dir = Path(tempfile.mkdtemp(prefix="plexiac-gate-data-"))
        os.chmod(self.data_dir, 0o777)
        self.media_hash0 = self._media_hash()

    # -- bookkeeping
    def _media_hash(self) -> dict[str, str]:
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(self.fx.iterdir()) if p.is_file()}

    def step(self, label: str, fn: Callable[[], Any]) -> None:
        """Run one group of checks; an exception is recorded and leaves its measurements unset (so they fail as not run)."""
        t0 = time.monotonic()
        try:
            fn()
        except Exception as e:  # the gate must keep going and report
            self.detail["errors"].append(f"{label}: {type(e).__name__}: {e}")
            print(f"  ERROR in {label}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        print(f"  {label}: {time.monotonic() - t0:.1f} s", file=sys.stderr, flush=True)

    def ok(self, name: str, ok: bool, detail: str = "") -> None:
        self.c[name] = {"ok": ok, "detail": detail}

    def worst(self, name: str, value: float) -> None:
        self.m[name] = max(self.m.get(name) or 0.0, value)

    def get(self, path: str, **kw: Any) -> tuple[int, dict[str, str], bytes, float]:
        return self.http.call("GET", path, **kw)

    def post(self, path: str, body: Any, **kw: Any) -> tuple[int, dict[str, str], bytes, float]:
        return self.http.call("POST", path, body, **kw)

    def item(self, name: str) -> int:
        return self.ids[name]

    # -- stages
    def seed(self) -> None:
        r = docker("run", "--rm", "--name", f"{self.name}-seed", "--read-only", "--tmpfs", "/tmp", "--user", "10001:10001", "--cap-drop", "ALL",
                   "--security-opt", "no-new-privileges", "-v", f"{GATE_DIR}:/tmp/gate:ro", "-v", f"{self.fx}:/media:ro",
                   "-v", f"{self.data_dir}:/data", "--entrypoint", "python", self.a.image, "/tmp/gate/seed_library.py", "--media", "/media",
                   "--data", "/data")
        info = json.loads(r.stdout.decode().strip().splitlines()[-1])
        self.ids = info["items"]
        n = info["ingest"].get("subs_ass_srt.mkv", 0)
        n_ass = info["ingest"].get("subs_ass_srt.mkv#ass", 0)
        expect = len(self.files["subs_ass_srt.mkv"]["lines"])
        self.ok("seed_subtitle_ingest", n == expect and n_ass == expect, f"embedded SRT cues {n}, ASS cues {n_ass}, expected {expect}")

    def start(self) -> None:
        docker("rm", "-f", self.name, check=False)
        docker("run", "-d", "--name", self.name, "--memory=2g", "--memory-swap=2g", "--read-only", "--tmpfs", "/tmp", "--user", "10001:10001",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "-v", f"{self.fx}:/media:ro", "-v", f"{self.data_dir}:/data",
               "-v", f"{GATE_DIR}:/tmp/gate:ro", "-p", f"127.0.0.1:{self.a.port}:7539", self.a.image)
        end = time.monotonic() + 120
        while time.monotonic() < end:
            state = docker("inspect", "-f", "{{.State.Health.Status}} {{.State.Running}}", self.name, check=False).stdout.decode().split()
            if state[:2] == ["healthy", "true"]:
                break
            if state[1:2] == ["false"]:
                raise RuntimeError("the container stopped while starting")
            time.sleep(1)
        else:
            raise RuntimeError("the container never became healthy")
        self.sampler = Sampler(self.name)
        time.sleep(4)      # let the app settle, then call it idle

    def idle(self) -> None:
        assert self.sampler
        recent = self.sampler.since(time.time() - 2.5)
        kb = [s["app_kb"] for s in recent if s["app_kb"]]
        if not kb:
            raise RuntimeError("the sampler did not see the app process")
        self.m["app_rss_idle"] = max(kb) / 1024

    def limits(self) -> None:
        st, _, body, _ = self.get("/api/media/limits")
        j = json.loads(body)
        self.detail["limits"] = j
        self.ok("limits_endpoint", st == 200 and "runner" in j, f"status {st}, runner {j.get('runner')}")

    def thumbs(self) -> None:
        long_id = self.item("long_letterbox.mkv")
        times = [60_000 + i * 37_000 for i in range(20)]
        first = None
        cold = []
        for t in times:
            st, _, body, dt = self.get(f"/api/frame?item={long_id}&t={t}&accurate=false")
            if st != 200 or not body.startswith(b"\xff\xd8"):
                raise RuntimeError(f"thumbnail answered {st}")
            first = dt if first is None else first
            cold.append(dt)
        self.m["thumb_first_long"] = first
        self.m["thumb_cold_p95_long"] = p95(cold)
        cached = [self.get(f"/api/frame?item={long_id}&t={times[0]}&accurate=false")[3] for _ in range(20)]
        self.m["thumb_cached_p95"] = p95(cached) * 1000
        self.detail["thumb_long_cold_s"] = [round(x, 3) for x in cold]
        self.detail["thumb_cached_s"] = [round(x, 4) for x in cached]
        # the first thumbnail of each 4K item, then 20 cold ones on the first
        for name in ("uhd_hdr10.mkv", "uhd_hlg.mkv"):
            st, _, body, dt = self.get(f"/api/frame?item={self.item(name)}&t=100&accurate=false")
            if st != 200:
                raise RuntimeError(f"4K thumbnail answered {st}")
            self.worst("thumb_first_4k", dt)
        item = self.item("uhd_hdr10.mkv")
        cold4 = [self.get(f"/api/frame?item={item}&t={200 + i * 130}&accurate=false")[3] for i in range(20)]
        self.m["thumb_cold_p95_4k"] = p95(cold4)
        self.detail["thumb_4k_cold_s"] = [round(x, 3) for x in cold4]

    def stills(self) -> None:
        long_id = self.item("long_letterbox.mkv")
        scenes = self.files["long_letterbox.mkv"]["scenes"]
        pal = [(s["cb"], s["cr"]) for s in scenes[:7]]
        st, _, body, dt = self.get(f"/api/frame?item={long_id}&t=1230001&accurate=true")
        if st != 200:
            raise RuntimeError(f"accurate still answered {st}")
        self.m["still_cold_long"] = dt
        _, u, v = mean_chroma(self.name, body, ".jpg")
        want = (1230 // 120) % 7
        got = nearest_hue(u, v, pal)
        self.ok("still_colour_matches_scene", got == want, f"scene colour index {got}, expected {want}")
        for name in ("uhd_hdr10.mkv", "uhd_hlg.mkv"):
            st, _, body, dt = self.get(f"/api/frame?item={self.item(name)}&t=1500&accurate=true")
            if st != 200:
                raise RuntimeError(f"4K accurate still answered {st}")
            self.worst("still_cold_4k", dt)

    def clips(self) -> None:
        long_id = self.item("long_letterbox.mkv")
        scenes = self.files["long_letterbox.mkv"]["scenes"]
        pal = [(s["cb"], s["cr"]) for s in scenes[:7]]
        valid = True
        notes = []
        for fmt in ("gif", "webp", "mp4"):
            times = {}
            for label, start in (("m20", 1_200_000), ("m1", 60_000)):
                st, _, body, dt = self.post("/api/clip", {"item": long_id, "start": start, "end": start + 4000, "format": fmt})
                if st != 200:
                    raise RuntimeError(f"{fmt} clip at {label} answered {st}")
                times[label] = dt
                if fmt == "webp":
                    frames = body.count(b"ANMF")
                    good = body[:4] == b"RIFF" and body[8:12] == b"WEBP" and frames > 1
                    notes.append(f"webp@{label}: {frames} frames, {len(body)} bytes")
                else:
                    pr = probe_bytes(self.name, body, f".{fmt}")
                    good = bool(pr["frames"]) and 3.0 <= (pr["duration"] or 4.0) <= 5.5
                    notes.append(f"{fmt}@{label}: {pr['codec']} {pr['width']}x{pr['height']} {pr['frames']}f {pr['duration']:.1f}s")
                valid &= good
                if fmt == "gif":
                    _, u, v = mean_chroma(self.name, body, ".gif")
                    want = ((1200 if label == "m20" else 60) // 120) % 7
                    got = nearest_hue(u, v, pal)
                    self.ok(f"gif_palette_from_clip_{label}", got == want, f"gif colour index {got}, expected {want}")
            self.m[f"clip_m20_{fmt}"] = times["m20"]
            self.m[f"clip_ratio_{fmt}"] = times["m20"] / max(times["m1"], RATIO_FLOOR_S)
            self.detail.setdefault("clip_seconds", {})[fmt] = {k: round(v, 3) for k, v in times.items()}
        self.ok("all_formats_valid", valid, "; ".join(notes))
        for fmt in ("gif", "webp", "mp4"):
            for name in ("uhd_hdr10.mkv", "uhd_hlg.mkv"):
                st, _, body, dt = self.post("/api/clip", {"item": self.item(name), "start": 500, "end": 2500, "format": fmt})
                if st != 200:
                    raise RuntimeError(f"4K {fmt} clip of {name} answered {st}")
                self.worst(f"clip_4k_{fmt}", dt)

    def strips_and_meme(self) -> None:
        long_id, hdr = self.item("long_letterbox.mkv"), self.item("uhd_hdr10.mkv")
        st, _, body, dt = self.post("/api/strip", {"panels": [{"item": long_id, "t": 100_000 + i * 200_000} for i in range(4)]})
        if st != 200:
            raise RuntimeError(f"strip (long) answered {st}")
        self.m["strip_long"] = dt
        st, _, body, dt = self.post("/api/strip", {"panels": [{"item": hdr, "t": 200 + i * 600} for i in range(4)]})
        if st != 200:
            raise RuntimeError(f"strip (4K) answered {st}")
        self.m["strip_4k"] = dt
        st, _, body, dt = self.post("/api/meme", {"item": long_id, "t": 500_000, "boxes": [{"text": "gate check", "position": "bottom"}]})
        self.ok("meme_renders", st == 200 and body[:2] == b"\xff\xd8", f"status {st}, {len(body)} bytes, {dt:.2f} s")

    def shapes(self) -> None:
        want = {"interlaced_mpeg2.ts": ("shape_interlaced", 4 / 3), "anamorphic.mkv": ("shape_anamorphic", 720 * 32 / 27 / 480),
                "vfr.mp4": ("shape_vfr", 320 / 240)}
        for name, (check, dar) in want.items():
            item = self.item(name)
            st, _, still, _ = self.get(f"/api/frame?item={item}&t=1000&accurate=true")
            st2, _, clip, _ = self.post("/api/clip", {"item": item, "start": 1000, "end": 3000, "format": "mp4"})
            if st != 200 or st2 != 200:
                self.ok(check, False, f"still {st}, clip {st2}")
                continue
            ps = probe_bytes(self.name, still, ".jpg")
            pc = probe_bytes(self.name, clip, ".mp4")
            expect_frames = 2.0 * pc["fps"]
            problems = []
            for label, pr in (("still", ps), ("clip", pc)):
                if not pr["dar"] or abs(pr["dar"] - dar) > 0.03 * dar:
                    problems.append(f"{label} display aspect {pr['dar'] and round(pr['dar'], 3)} expected {round(dar, 3)}")
            if abs(pc["frames"] - expect_frames) > max(3.0, 0.15 * expect_frames):
                problems.append(f"clip has {pc['frames']} frames, expected about {expect_frames:.0f} (2 s at {pc['fps']:.1f} fps)")
            self.ok(check, not problems, "; ".join(problems) or f"{pc['width']}x{pc['height']} {pc['frames']} frames, aspect {pc['dar']:.3f}")

    def search(self) -> None:
        subs = self.item("subs_ass_srt.mkv")
        cols = [(c["cb"], c["cr"]) for c in self.files["subs_ass_srt.mkv"]["second_colours"]]
        words = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven"]
        bad = []
        for sec in (7, 3):
            st, _, body, _ = self.get(f"/api/search?q=second+{words[sec]}")
            hits = [h for h in json.loads(body).get("hits", []) if h["item_id"] == subs]
            if st != 200 or not hits or not hits[0].get("best"):
                bad.append(f"no hit for second {sec}")
                continue
            start = hits[0]["best"]["start_ms"]
            st, _, jpg, _ = self.get(f"/api/frame?item={subs}&t={start + 300}&accurate=true")
            if st != 200:
                bad.append(f"still answered {st}")
                continue
            _, u, v = mean_chroma(self.name, jpg, ".jpg")
            got = nearest_hue(u, v, cols)
            if start // 1000 != sec or got != sec:
                bad.append(f"hit at {start} ms, picture shows second {got}, expected {sec}")
        self.ok("search_hit_still_matches", not bad, "; ".join(bad) or "hits at 7000 and 3000 ms, pictures match")

    def pressure(self) -> None:
        assert self.sampler
        hdr = self.item("uhd_hdr10.mkv")
        jobs: list[Callable[[], tuple[int, dict[str, str], bytes, float]]] = []
        for i in range(6):
            jobs.append(lambda i=i: self.post("/api/clip", {"item": hdr, "start": 50 + i * 40, "end": 2050 + i * 40, "format": "gif",
                                                           "preset": "full"}, timeout=300))
        for i in range(6):
            jobs.append(lambda i=i: self.get(f"/api/frame?item={self.item('uhd_hlg.mkv')}&t={900 + i * 77}&accurate=false", timeout=300))
        barrier = threading.Barrier(len(jobs))
        t0 = time.time()

        def go(job: Callable) -> Any:
            barrier.wait()
            try:
                return job()
            except (OSError, http.client.HTTPException) as e:
                return ("dropped", repr(e))
        with concurrent.futures.ThreadPoolExecutor(len(jobs)) as pool:
            results = list(pool.map(go, jobs))
        bad, statuses = 0, []
        for r in results:
            if isinstance(r[0], str):
                bad += 1
                statuses.append("dropped")
                continue
            st, hd = r[0], r[1]
            statuses.append(st)
            if not (st == 200 or (st == 429 and "retry-after" in hd)):
                bad += 1
        self.m["pressure_bad_answers"] = float(bad)
        self.detail["pressure"] = {"statuses": statuses, "seconds": round(time.time() - t0, 2),
                                   "peak_ffmpeg_sum_mib": round(max((sum(s["ffmpeg"]) for s in self.sampler.since(t0)), default=0) / 1024, 1)}
        self.ok("pressure_ran", len(results) == 12 and statuses.count(200) > 0, f"statuses {statuses}")

    def cancel(self) -> None:
        assert self.sampler
        hdr = self.item("uhd_hdr10.mkv")
        body = json.dumps({"item": hdr, "start": 10, "end": 2900, "format": "gif", "preset": "full"}).encode()
        t_start = time.time()
        sock = socket.create_connection(("127.0.0.1", self.a.port), timeout=30)
        sock.sendall(b"POST /api/clip HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                     + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        seen = self.sampler.wait_for(lambda s: bool(s["ffmpeg"]), t_start, 20)
        if seen is None:
            sock.close()
            raise RuntimeError("no FFmpeg process appeared for the long render, so there was nothing to cancel")
        sock.close()                                    # what a browser does when the request is aborted
        t_cancel = time.time()
        after = self.sampler.wait_for(lambda s: s["ts"] >= t_cancel + 2.0, t_cancel, 10)
        if after is None:
            raise RuntimeError("the sampler gave no sample 2 s after the cancel")
        self.m["ffmpeg_after_cancel"] = float(len(after["ffmpeg"]))
        time.sleep(1)

    def filesystem(self) -> None:
        diff = docker("diff", self.name).stdout.decode().splitlines()
        stray = [ln for ln in diff if not any(ln[2:].startswith(p) for p in ("/data", "/tmp"))]
        w = in_container(self.name, ["sh", "-c", "touch /usr/gate-write-test 2>/dev/null && echo wrote"])
        wrote = b"wrote" in (w.stdout or b"")
        self.m["rootfs_stray_writes"] = float(len(stray) + (1 if wrote else 0))
        self.ok("read_only_root", not wrote, "a write to /usr " + ("succeeded" if wrote else "was refused"))
        self.detail["docker_diff_stray"] = stray[:20]
        self.m["media_changes"] = float(sum(1 for k, v in self._media_hash().items() if self.media_hash0.get(k) != v))

    def shutdown(self) -> None:
        assert self.sampler
        hdr = self.item("uhd_hdr10.mkv")
        ex = concurrent.futures.ThreadPoolExecutor(2)
        for i in range(2):      # the answers are ignored: the container goes away under them
            ex.submit(lambda i=i: self._quiet(lambda: self.post("/api/clip", {"item": hdr, "start": 300 + i * 50, "end": 2800, "format": "gif",
                                                                           "preset": "full"}, timeout=60)))
        t_wait = time.time()
        self.sampler.wait_for(lambda s: bool(s["ffmpeg"]), t_wait, 20)
        t0 = time.time()
        r = docker("stop", "-t", "30", self.name, check=False, timeout=60)
        took = time.time() - t0
        code = int(docker("inspect", "-f", "{{.State.ExitCode}}", self.name).stdout.decode().strip())
        time.sleep(0.5)
        ex.shutdown(wait=False, cancel_futures=True)
        self.m["sigterm_exit"] = took if r.returncode == 0 else None
        self.m["sigterm_exit_code"] = float(code)
        self.m["ffmpeg_after_sigterm"] = float(ffmpeg_left_after(self.sampler.since(t0), t0))

    @staticmethod
    def _quiet(fn: Callable) -> None:
        with contextlib.suppress(Exception):
            fn()

    # -- orchestration
    def run(self) -> dict[str, Any]:
        digest = docker("inspect", "-f", "{{.Id}}", self.a.image, check=False).stdout.decode().strip()
        ffv = docker("run", "--rm", "--entrypoint", "ffmpeg", self.a.image, "-hide_banner", "-version", check=False).stdout.decode().splitlines()
        print(f"gate: image {self.a.image} {digest[:19]}", file=sys.stderr, flush=True)
        try:
            self.step("seed", self.seed)
            self.step("start", self.start)
            if self.sampler is not None:
                for label, fn in (("idle", self.idle), ("limits", self.limits), ("thumbnails", self.thumbs), ("stills", self.stills),
                                  ("clips", self.clips), ("strips", self.strips_and_meme), ("shapes", self.shapes), ("search", self.search),
                                  ("pressure", self.pressure), ("cancel", self.cancel), ("filesystem", self.filesystem)):
                    self.step(label, fn)
                sm = summarise_samples(self.sampler.samples)
                self.m.update({k: v for k, v in sm.items() if k != "oom_kill"})
                self.m["oom_kill"] = sm["oom_kill"]
                self.step("shutdown", self.shutdown)
                self.sampler.stop()
            self.m["http_5xx"] = float(self.http.five_xx) if self.http.log else None
            self.detail["dropped_connections_outside_pressure"] = self.http.dropped
            self.detail["requests"] = self.http.log
            self.detail["sample_count"] = len(self.sampler.samples) if self.sampler else 0
            logs = docker("logs", "--tail", "40", self.name, check=False)
            self.detail["container_log_tail"] = (logs.stdout + logs.stderr).decode(errors="replace").splitlines()[-40:]
        finally:
            if self.sampler:
                self.sampler.stop()
            docker("rm", "-f", self.name, check=False)
            shutil.rmtree(self.data_dir, ignore_errors=True)
        return build_report(image=self.a.image, digest=digest, ffmpeg=(ffv[0] if ffv else ""), key=self.manifest.get("key", ""),
                            calibrate=self.a.calibrate, measurements=self.m, checks=self.c, detail=self.detail)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("image")
    ap.add_argument("fixtures")
    ap.add_argument("out")
    ap.add_argument("--calibrate", action="store_true", help="also list budgets with more than 2x slack and a tighter value")
    ap.add_argument("--port", type=int, default=7590)
    ap.add_argument("--name", default="plexiac-gate")
    a = ap.parse_args(argv)
    Path(a.out).mkdir(parents=True, exist_ok=True)
    report = Gate(a).run()
    out = Path(a.out)
    (out / "gate-metrics.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    md = markdown(report)
    (out / "gate-summary.md").write_text(md, encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(md)
    print(md)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
