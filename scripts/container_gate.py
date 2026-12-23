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
import itertools
import json
import math
import os
import select
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

HERE = Path(__file__).resolve().parent
GATE_DIR = HERE / "gate"
SCHEMA_VERSION = 1

# ---- THE budget table: the only place a limit lives. Tighten after calibration; never loosen without the owner. ------
# name, limit, unit, what it bounds. Every budget is "value must be at most limit".
SMALL_BEHIND_MEDIAN_S = 5.0     # median limit of the "thumbnails behind two large renders" step (also printed by the step)
SMALL_BEHIND_THUMBS = 12        # thumbnails requested at once behind the two renders
SMALL_BEHIND_RENDERS = 2        # 2160p HDR GIF renders started first

# Calibrated 2026-12-20 from four runs (two on a 4-core Linux box, two on the CI runner): each time budget is about
# twice the slowest value seen, with a floor of 0.5 s (50 ms for the cached figure) where the figure is too small to
# measure steadily. The three memory budgets had less than 2x slack and are unchanged. Tighten only; see the doc.
BUDGETS: list[dict[str, Any]] = [
    {"name": "oom_kill", "limit": 0, "unit": "count", "what": "kernel out-of-memory kills in the container"},
    {"name": "memory_peak", "limit": 1.6, "unit": "GiB", "what": "container memory.peak over the whole run"},
    {"name": "ffmpeg_rss_sum_max", "limit": 1024, "unit": "MiB", "what": "largest total of all FFmpeg/ffprobe RSS at one sample"},
    {"name": "ffmpeg_rss_single_max", "limit": 640, "unit": "MiB", "what": "largest RSS of any single FFmpeg/ffprobe process"},
    # shortcut: provisional limit, not yet calibrated. Set it to about 2x the highest pids_peak of three runs on the
    # CI runner and one on a many-core host (docs/qa/container-gate.md), then keep it with the container's pids_limit.
    {"name": "pids_peak", "limit": 256, "unit": "count", "what": "most processes and threads in the container at once (cgroup pids)"},
    {"name": "app_rss_idle", "limit": 160, "unit": "MiB", "what": "app process RSS at idle"},
    {"name": "thumb_cold_p95_long", "limit": 0.5, "unit": "s", "what": "cold preview thumbnail p95, long fixture"},
    {"name": "thumb_first_long", "limit": 0.5, "unit": "s", "what": "very first preview thumbnail of the long item"},
    {"name": "thumb_cold_p95_4k", "limit": 0.75, "unit": "s", "what": "cold preview thumbnail p95, 4K fixture"},
    {"name": "thumb_first_4k", "limit": 1.6, "unit": "s", "what": "very first preview thumbnail of a 4K item (worst of two)"},
    {"name": "thumb_cached_p95", "limit": 50, "unit": "ms", "what": "cached thumbnail p95"},
    {"name": "thumb_wait_behind_4k_median", "limit": SMALL_BEHIND_MEDIAN_S, "unit": "s",
     "what": "median of 12 1080p thumbnails requested while two 2160p HDR GIFs render"},
    {"name": "still_cold_long", "limit": 0.5, "unit": "s", "what": "cold accurate still, long fixture"},
    {"name": "still_cold_4k", "limit": 1.5, "unit": "s", "what": "cold accurate still, 4K (worst of two)"},
    {"name": "clip_m20_gif", "limit": 0.8, "unit": "s", "what": "4 s GIF from minute 20 of the long fixture"},
    {"name": "clip_m20_webp", "limit": 0.5, "unit": "s", "what": "4 s WebP from minute 20"},
    {"name": "clip_m20_mp4", "limit": 0.5, "unit": "s", "what": "4 s MP4 from minute 20"},
    {"name": "clip_ratio_gif", "limit": 1.5, "unit": "x", "what": "GIF minute-20 time over minute-1 time (minute 1 floored at 0.5 s)"},
    {"name": "clip_ratio_webp", "limit": 1.5, "unit": "x", "what": "WebP minute-20 time over minute-1 time (floored at 0.5 s)"},
    {"name": "clip_ratio_mp4", "limit": 1.5, "unit": "x", "what": "MP4 minute-20 time over minute-1 time (floored at 0.5 s)"},
    {"name": "clip_4k_gif", "limit": 6.0, "unit": "s", "what": "2 s GIF from a 4K fixture (worst of two)"},
    {"name": "clip_4k_webp", "limit": 2.2, "unit": "s", "what": "2 s WebP from a 4K fixture (worst of two)"},
    {"name": "clip_4k_mp4", "limit": 2.5, "unit": "s", "what": "2 s MP4 from a 4K fixture (worst of two)"},
    {"name": "strip_long", "limit": 0.7, "unit": "s", "what": "4-panel strip, long fixture"},
    {"name": "strip_4k", "limit": 3.6, "unit": "s", "what": "4-panel strip, 4K fixture"},
    {"name": "ffmpeg_after_cancel", "limit": 0, "unit": "count", "what": "FFmpeg processes 2 s after the client cancelled"},
    {"name": "sigterm_exit", "limit": 2.3, "unit": "s", "what": "time for the container to exit after SIGTERM"},
    {"name": "sigterm_exit_code", "limit": 0, "unit": "code", "what": "container exit code after SIGTERM"},
    {"name": "ffmpeg_after_sigterm", "limit": 0, "unit": "count", "what": "samples with FFmpeg running after the app was gone or 10 s after SIGTERM"},
    {"name": "http_5xx", "limit": 0, "unit": "count", "what": "responses with a 5xx status, anywhere in the run except the answers to requests sent during shutdown"},
    {"name": "pressure_bad_answers", "limit": 0, "unit": "count", "what": "pressure answers that were not a result or a 429 with Retry-After"},
    {"name": "rootfs_stray_writes", "limit": 0, "unit": "count", "what": "changed paths outside /data and /tmp (docker diff, after the ones present at start) plus successful writes to the read-only root"},
    {"name": "media_changes", "limit": 0, "unit": "count", "what": "fixture files whose hash changed"},
    # The optional readers, one row each: the most memory at one sample that the reader's own processes held while its title
    # was read (FFmpeg and ffprobe, Tesseract or the speech program, and how much the app process grew). The first limits
    # were set from experiment notes before any run in this container; the measured value is recorded by a
    # --calibrate run and the limit is tightened from it, never loosened (docs/qa/container-gate.md). Tightened on
    # 2026-12-22 from the first CI run: 103, 51.6 and 200 MiB measured, about 1.5x each. Measured on the small fixtures.
    {"name": "reader_rss_ocr", "limit": 150, "unit": "MiB", "what": "most memory the picture reader's processes held at one sample"},
    {"name": "reader_rss_captions", "limit": 77, "unit": "MiB", "what": "most memory the closed-caption reader's processes held at one sample"},
    {"name": "reader_rss_speech", "limit": 300, "unit": "MiB", "what": "most memory the speech reader's processes held at one sample"},
]

# Yes/no checks. Each must run and pass. Names only; the code below fills them in.
CHECKS: list[str] = [
    "seed_subtitle_ingest", "ts_tail_picture", "shape_interlaced", "shape_anamorphic", "shape_vfr", "meme_renders", "search_hit_still_matches",
    "gif_palette_from_clip_m20", "gif_palette_from_clip_m1", "still_colour_matches_scene", "limits_endpoint",
    "all_formats_valid", "pressure_ran", "small_behind_large_ran", "cancel_had_live_ffmpeg", "sigterm_had_live_ffmpeg", "shutdown_answers", "sampler_healthy",
    "read_only_root", "vulkan_tone_mapping_usable",
    "reader_ocr_indexed", "reader_ocr_found", "reader_ocr_other_track_unread", "reader_ocr_tmp_gone",
    "reader_captions_indexed", "reader_captions_found", "reader_captions_tmp_gone",
    "reader_speech_indexed", "reader_speech_found", "reader_speech_tmp_gone",
]

P95 = 0.95
VULKAN_WAIT_S = 30.0        # how long the start-up self-test of the Vulkan filter may take before the gate calls it failed
MIN_CONCURRENT_FFMPEG = 2   # memory admission lets two 2160p HDR renders run together and makes a third wait
MAX_SAMPLE_AGE_S = 3.0      # the newest sampler line may be this much older than the end of the run
MAX_SAMPLE_GAP_S = 5.0      # and no two neighbouring lines may be further apart than this
RATIO_FLOOR_S = 0.5   # a minute-1 render faster than this counts as this long, so timer noise cannot trip the ratio


def p95(values: Sequence[float]) -> float:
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
        return {"ffmpeg_rss_sum_max": None, "ffmpeg_rss_single_max": None, "memory_peak": None, "oom_kill": None,
                "pids_peak": None}
    sums = [sum(s["ffmpeg"]) for s in samples]
    singles = [max(s["ffmpeg"]) for s in samples if s["ffmpeg"]] or [0]
    peaks = [s["peak"] for s in samples if s.get("peak") is not None]
    cur = [s["cur"] for s in samples if s.get("cur") is not None]
    ooms = [s["oom_kill"] for s in samples if s.get("oom_kill") is not None]
    peak = max(peaks) if peaks else (max(cur) if cur else None)
    pids = [s[k] for s in samples for k in ("pids_peak", "pids") if s.get(k) is not None]    # pids.peak is missing before Linux 6.1
    return {"ffmpeg_rss_sum_max": max(sums) / 1024, "ffmpeg_rss_single_max": max(singles) / 1024,
            "memory_peak": peak / 2**30 if peak is not None else None, "oom_kill": float(max(ooms)) if ooms else None,
            "pids_peak": float(max(pids)) if pids else None}


def ffmpeg_left_after(samples: list[dict[str, Any]], t_signal: float, grace_s: float = 10.0) -> int:
    """Samples that show FFmpeg running once the app was gone, or later than `grace_s` after the signal."""
    return sum(1 for s in samples if s["ffmpeg"] and s["ts"] >= t_signal and (s["app_kb"] == 0 or s["ts"] > t_signal + grace_s))


def max_concurrent_ffmpeg(samples: list[dict[str, Any]]) -> int:
    """The most ffmpeg processes (ffprobe not counted) any one sample saw at once."""
    return max((int(s.get("ffn", 0)) for s in samples), default=0)


def pressure_verdict(answers: list[Any], samples: list[dict[str, Any]], gifs: int) -> tuple[bool, str]:
    """The pressure step proves its claim only when renders really overlapped. `answers` holds one status per request (the first
    `gifs` are the GIF renders) or the string "dropped"."""
    peak = max_concurrent_ffmpeg(samples)
    problems = []
    if len(answers) != 12:
        problems.append(f"{len(answers)} answers, expected 12")
    odd = [a for a in answers if a not in (200, 429)]
    if odd:
        problems.append(f"answers other than 200 or 429: {odd}")
    if answers[:gifs].count(200) == 0:
        problems.append("no GIF render finished")
    if peak < MIN_CONCURRENT_FFMPEG:
        problems.append(f"at most {peak} ffmpeg process(es) at once, need {MIN_CONCURRENT_FFMPEG}, so the memory figures say nothing about load")
    return not problems, "; ".join(problems) or f"peak {peak} ffmpeg at once, statuses {answers}"


def small_behind_verdict(statuses: list[Any], running: list[bool], renders: int = SMALL_BEHIND_RENDERS) -> tuple[bool, str]:
    """The step proves its claim only when the thumbnails answered while the large renders were still running. `statuses` holds
    one status per thumbnail (or "dropped"); `running` says, per thumbnail, whether every large render was still going when it
    answered. Every one must have: a thumbnail answered after the renders drained waited behind nothing, so it would pull the
    median down and prove nothing."""
    problems = []
    if len(statuses) != SMALL_BEHIND_THUMBS:
        problems.append(f"{len(statuses)} thumbnail answers, expected {SMALL_BEHIND_THUMBS}")
    odd = [st for st in statuses if st != 200]
    if odd:
        problems.append(f"thumbnail answers other than 200: {odd}")
    behind = sum(running)
    if behind < len(statuses):
        problems.append(f"only {behind} of {len(statuses)} thumbnails answered while the {renders} renders still ran, so the median "
                        "says nothing about waiting behind them")
    return not problems, "; ".join(problems) or f"{behind} of {len(statuses)} thumbnails answered while the {renders} renders still ran"


def render_alive(sample: dict[str, Any] | None) -> tuple[bool, str]:
    """True when the sample, taken just before the cancel or the signal, shows an ffmpeg (not ffprobe) process."""
    if sample is None:
        return False, "no sampler line was taken just before the act"
    if int(sample.get("ffn", 0)) < 1:
        return False, f"no ffmpeg process alive just before the act ({len(sample['ffmpeg'])} ffprobe/ffmpeg entries, none ffmpeg)"
    return True, f"{sample['ffn']} ffmpeg process(es) alive just before the act"


def sampler_health(samples: list[dict[str, Any]], t_end: float, alive: bool) -> tuple[bool, str]:
    """The sampler must still be running at `t_end`, its newest line must be fresh and no gap between lines may be long."""
    if not samples:
        return False, "the sampler produced no lines"
    problems = []
    if not alive:
        problems.append("the sampler process had already exited")
    newest = max(s["ts"] for s in samples)
    if t_end - newest > MAX_SAMPLE_AGE_S:
        problems.append(f"newest sample is {t_end - newest:.1f} s older than the end of the run (limit {MAX_SAMPLE_AGE_S:g} s)")
    stamps = sorted(s["ts"] for s in samples)
    gap = max((b - a for a, b in itertools.pairwise(stamps)), default=0.0)
    if gap > MAX_SAMPLE_GAP_S:
        problems.append(f"a {gap:.1f} s hole between two samples (limit {MAX_SAMPLE_GAP_S:g} s)")
    return not problems, "; ".join(problems) or f"{len(samples)} samples, newest {t_end - newest:.2f} s old, longest gap {gap:.2f} s"


def parse_oom_kill(events: str) -> int | None:
    """The oom_kill counter from the text of a cgroup memory.events file."""
    for line in events.splitlines():
        key, _, value = line.partition(" ")
        if key == "oom_kill" and value.strip().isdigit():
            return int(value)
    return None


def total_oom_kills(sampler_max: float | None, state_oom_killed: bool | None, final_events: int | None) -> float | None:
    """Every place that can say the kernel killed something: the sampler's counter, docker's OOMKilled flag and the last read of
    memory.events. None (not run) when the sampler or the daemon could not say."""
    if sampler_max is None or state_oom_killed is None:
        return None
    return float(max(sampler_max, final_events or 0, 1 if state_oom_killed else 0))


def shutdown_answer_ok(answer: dict[str, Any]) -> bool:
    """A request in flight when the stop signal came: finished (200), or told to come back later (503 with Retry-After)."""
    return answer.get("status") == 200 or (answer.get("status") == 503 and bool(answer.get("retry_after")))


def tail_pictures_ok(answers: list[tuple[int, int, bytes]]) -> tuple[bool, str]:
    """(t in ms, status, body) of a picture asked for in the last stretch of a transport stream: every one must be a
    JPEG. A 502, or a 200 that is not a picture, is the seek that found no keyframe."""
    bad = [f"t={t}: {st}" if st != 200 else f"t={t}: not a JPEG" for t, st, body in answers if st != 200 or body[:2] != b"\xff\xd8"]
    return (bool(answers) and not bad), "; ".join(bad) or f"{len(answers)} pictures in the last 50 ms"


def stray_diff(diff: list[str], baseline: list[str]) -> list[str]:
    """`docker diff` lines that are outside /data and /tmp and were not already there before the app served a request (entries the
    daemon itself creates when it starts a container, which differ between storage drivers)."""
    return [ln for ln in diff if ln not in baseline and not any(ln[2:].startswith(p) for p in ("/data", "/tmp"))]  # noqa: S108 - a path inside the test container


def root_mount_readonly(proc_mounts: str) -> bool:
    for line in proc_mounts.splitlines():
        f = line.split()
        if len(f) >= 4 and f[1] == "/":
            return "ro" in f[3].split(",")
    return False


# ---- the optional readers ----------------------------------------------------------------------------------------------

class ReaderCase(NamedTuple):
    lane: str                       # the job lane, and the `sub_source` of the text the reader makes
    setting: str                    # the Settings switch a person turns on
    fixture: str                    # the file the fixture builder makes for it
    budget: str                     # the memory budget of its step
    tmp_prefixes: tuple[str, ...]   # names its private temporary folders (in /tmp) start with
    timeout_s: float                # how long the job may take before the step calls it stuck


# Speech makes no temporary folder at all (audio goes through pipes); the prefixes are the names it would be most likely to
# leave if that ever changed.
READER_CASES = (
    ReaderCase("ocr", "read_pictures", "reader_pictures.mkv", "reader_rss_ocr", ("ocr-",), 300.0),
    ReaderCase("captions", "read_captions", "reader_captions.m2v", "reader_rss_captions", ("plexiac-cc-",), 300.0),
    ReaderCase("speech", "read_speech", "reader_speech.mkv", "reader_rss_speech", ("plexiac-", "speech", "whisper"), 600.0),
)
READER_BY_LANE = {c.lane: c for c in READER_CASES}
NO_RECORDING = "no speech recording was handed to the fixture builder (--speech-sample), so the speech reader did not run"


def reader_rss_peak(samples: list[dict[str, Any]], base_app_kb: int) -> float | None:
    """MiB: the largest total, at any one sample, of every FFmpeg/ffprobe process, every Tesseract/speech-program process and the
    growth of the app process over `base_app_kb` (its size when the step began). None without samples (not run)."""
    if not samples:
        return None
    return max(sum(s["ffmpeg"]) + sum(s.get("prog", [])) + max(0, s["app_kb"] - base_app_kb) for s in samples) / 1024


def new_tmp_names(before: list[str], after: list[str], prefixes: tuple[str, ...]) -> list[str]:
    """Names in /tmp now, not there before the step, that the reader's private folders would have."""
    return sorted(n for n in set(after) - set(before) if n.startswith(prefixes))


SEARCH_TRIES = 10      # more than twice the 5 s (`index_refresh_s`) the app may go without looking for a change


def lane_finished(lanes: dict[str, int]) -> bool:
    """The crawler's job counts for one lane: nothing waits or runs, and at least one job ended."""
    return lanes.get("pending", 0) + lanes.get("running", 0) == 0 and lanes.get("done", 0) + lanes.get("failed", 0) >= 1


def indexed_verdict(lane: str, item: dict[str, Any], cues: list[str]) -> tuple[bool, str]:
    """The title ends indexed, from this reader's source, with cues."""
    detail = item.get("sub_detail") or {}
    seen = f"state {item.get('sub_state')}, source {item.get('sub_source')}, {item.get('n_cues')} cues"
    if item.get("sub_state") == "indexed" and item.get("sub_source") == lane and (item.get("n_cues") or 0) > 0:
        return True, f"{seen}; first cue: {(cues or [''])[0][:60]!r}"
    return False, f"{seen}, expected indexed from {lane} with cues; the app says: {detail.get('reason')!r}"


def found_verdict(word: str, item_id: int, hits: list[dict[str, Any]], cues: list[str]) -> tuple[bool, str]:
    found = any(h.get("item_id") == item_id for h in hits)
    if found:
        return True, f"a search for {word!r} found the title"
    return False, f"a search for {word!r} did not find the title ({len(hits)} other hits); cues read: {cues[:4]}"


def other_track_verdict(item: dict[str, Any], english_index: int, jobs: dict[str, int], other_word: str,
                        hits: list[dict[str, Any]]) -> tuple[bool, str]:
    """The picture track tagged in another language got no job: one job in all, on the English track, and a word only the other
    track says is not in the index."""
    track = ((item.get("sub_detail") or {}).get("track") or {})
    queued = sum(jobs.get(k, 0) for k in ("pending", "running", "done", "failed"))
    problems = []
    if track.get("index") != english_index:
        problems.append(f"the track chosen is stream {track.get('index')} ({track.get('language')}), expected {english_index}")
    if queued != 1:
        problems.append(f"{queued} jobs in the lane, expected 1")
    if any(h.get("item_id") == item.get("id") for h in hits):
        problems.append(f"the word {other_word!r}, said only by the other track, is in the index")
    return not problems, "; ".join(problems) or f"one job, on stream {english_index}; {other_word!r} is not in the index"


# ---- docker and http plumbing ----------------------------------------------------------------------------------------

def docker(*args: str, check: bool = True, timeout: float = 600, input: bytes | None = None) -> subprocess.CompletedProcess:
    r = subprocess.run(["docker", *args], capture_output=True, timeout=timeout, input=input)  # noqa: S603, S607 - argument list built by our own code, no shell; the program is found on PATH on purpose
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

    def call(self, method: str, path: str, body: Any = None, timeout: float = 240, tag: str | None = None
             ) -> tuple[int, dict[str, str], bytes, float]:
        """`tag` names a phase whose answers are judged on their own (shutdown): they are logged but not counted as 5xx."""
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
            if status >= 500 and tag is None:
                self.five_xx += 1
            self.log.append({"method": method, "path": path[:90], "status": status, "s": round(dt, 3), "bytes": len(payload),
                             **({"phase": tag} if tag else {})})
        return status, hdrs, payload, dt


class Sampler:
    """Starts sampler.py inside the container and keeps its lines."""

    def __init__(self, container: str) -> None:
        self.samples: list[dict[str, Any]] = []
        self.proc = subprocess.Popen(["docker", "exec", container, "python", "/tmp/gate/sampler.py"], stdout=subprocess.PIPE,  # noqa: S108, S603, S607 - argument list built by our own code, no shell; the program is found on PATH on purpose; a path inside the test container
                                     stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self._t = threading.Thread(target=self._read, daemon=True)
        self._t.start()

    def _read(self) -> None:
        assert self.proc.stdout  # noqa: S101 - narrows an Optional for the type checker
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

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self._t.join(timeout=5)


def in_container(container: str, cmd: list[str], data: bytes | None = None, timeout: float = 120) -> subprocess.CompletedProcess:
    return docker("exec", *(["-i"] if data is not None else []), container, *cmd, input=data, timeout=timeout, check=False)


def probe_bytes(container: str, data: bytes, suffix: str) -> dict[str, Any]:
    """ffprobe, run inside the container, on a copy of the returned bytes kept in its /tmp."""
    path = f"/tmp/gate-probe{suffix}"  # noqa: S108 - a path inside the test container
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
    path = f"/tmp/gate-colour{suffix}"  # noqa: S108 - a path inside the test container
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

class GateRefused(RuntimeError):
    """The gate will not start: something it must not touch is in the way."""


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
        os.chmod(self.data_dir, 0o777)  # noqa: S103 - the container's own user must write into this throwaway directory
        self.cid_dir = Path(tempfile.mkdtemp(prefix="plexiac-gate-cid-"))
        self.cid = ""                          # the id of the container under test; everything after creation goes by id
        self.owned: list[Path] = []             # cidfiles of every container this run created: the only ones it may remove
        self.diff_baseline: list[str] = []      # docker diff right after start: what the daemon itself put there
        self.state_oom_killed: bool | None = None
        self.final_oom: int | None = None
        self.reader_ids: dict[str, int] = {}        # reader fixture name -> item id, once seed_readers has run
        self.reader_jobs: dict[str, str | None] = {}   # and the lane the sync queued it on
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

    def ok(self, name: str, ok: bool | None, detail: str = "") -> None:
        self.c[name] = {"ok": ok, "detail": detail}

    def worst(self, name: str, value: float) -> None:
        self.m[name] = max(self.m.get(name) or 0.0, value)

    def get(self, path: str, **kw: Any) -> tuple[int, dict[str, str], bytes, float]:
        return self.http.call("GET", path, **kw)

    def post(self, path: str, body: Any, **kw: Any) -> tuple[int, dict[str, str], bytes, float]:
        return self.http.call("POST", path, body, **kw)

    def item(self, name: str) -> int:
        return self.ids[name]

    # -- containers this run creates: tracked by cidfile, removed by id, never by name
    def run_container(self, *args: str, **kw: Any) -> subprocess.CompletedProcess:
        """`docker run` with a cidfile, so the id is on record even if the call is interrupted or times out."""
        cidfile = self.cid_dir / f"{len(self.owned)}.cid"
        self.owned.append(cidfile)
        return docker("run", "--cidfile", str(cidfile), *args, **kw)

    def owned_ids(self) -> list[str]:
        ids: list[str] = []
        for f in self.owned:
            with contextlib.suppress(OSError):
                text = f.read_text(encoding="ascii").strip()
                if text:
                    ids.append(text)
        return ids

    def cleanup(self) -> None:
        """Remove what this run created and nothing else: its containers by id, then its data directory (whose files belong to the
        container's user, so a short container of the same image deletes them first)."""
        if self.sampler:
            self.sampler.stop()
        for cid in dict.fromkeys([*self.owned_ids(), *filter(None, [self.cid])]):
            docker("rm", "-f", cid, check=False)
        if self.data_dir.exists() and any(self.data_dir.iterdir()):
            with contextlib.suppress(Exception):
                self.run_container("--rm", "--read-only", "--user", "10001:10001", "--cap-drop", "ALL", "--security-opt",
                                   "no-new-privileges", "-v", f"{self.data_dir}:/data", "--entrypoint", "sh", self.a.image, "-c",
                                   "rm -rf /data/* /data/.[!.]*", timeout=60)
            for cid in self.owned_ids():
                docker("rm", "-f", cid, check=False)
        shutil.rmtree(self.data_dir, ignore_errors=True)
        shutil.rmtree(self.cid_dir, ignore_errors=True)
        if self.data_dir.exists():
            print(f"  warning: could not remove {self.data_dir}", file=sys.stderr, flush=True)

    # -- stages
    def seed(self) -> None:
        r = self.run_container("--rm", "--read-only", "--tmpfs", "/tmp", "--user", "10001:10001", "--cap-drop", "ALL",  # noqa: S108 - a path inside the test container
                               "--security-opt", "no-new-privileges", "-v", f"{GATE_DIR}:/tmp/gate:ro", "-v", f"{self.fx}:/media:ro",
                               "-v", f"{self.data_dir}:/data", "--entrypoint", "python", self.a.image, "/tmp/gate/seed_library.py",  # noqa: S108 - a path inside the test container
                               "--media", "/media", "--data", "/data")
        info = json.loads(r.stdout.decode().strip().splitlines()[-1])
        self.ids = info["items"]
        n = info["ingest"].get("subs_ass_srt.mkv", 0)
        n_ass = info["ingest"].get("subs_ass_srt.mkv#ass", 0)
        expect = len(self.files["subs_ass_srt.mkv"]["lines"])
        self.ok("seed_subtitle_ingest", n == expect and n_ass == expect, f"embedded SRT cues {n}, ASS cues {n_ass}, expected {expect}")

    def start(self) -> None:
        r = self.run_container("-d", "--name", self.name, "--memory=2g", "--memory-swap=2g", "--read-only", "--tmpfs", "/tmp",  # noqa: S108 - a path inside the test container
                               "--user", "10001:10001", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "-v", f"{self.fx}:/media:ro",
                               "-v", f"{self.data_dir}:/data", "-v", f"{GATE_DIR}:/tmp/gate:ro", "-p", f"127.0.0.1:{self.a.port}:7539",
                               self.a.image)
        self.cid = r.stdout.decode().strip().splitlines()[-1] if r.stdout.strip() else self.owned_ids()[-1]
        end = time.monotonic() + 120
        while time.monotonic() < end:
            state = docker("inspect", "-f", "{{.State.Health.Status}} {{.State.Running}}", self.cid, check=False).stdout.decode().split()
            if state[:2] == ["healthy", "true"]:
                break
            if state[1:2] == ["false"]:
                raise RuntimeError("the container stopped while starting")
            time.sleep(1)
        else:
            raise RuntimeError("the container never became healthy")
        self.sampler = Sampler(self.cid)
        time.sleep(4)      # let the app settle, then call it idle
        self.diff_baseline = docker("diff", self.cid).stdout.decode().splitlines()

    def idle(self) -> None:
        assert self.sampler  # noqa: S101 - narrows an Optional for the type checker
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
        # The app tests its Vulkan tone-mapping filter once, in the background, when it starts. The image ships a software
        # Vulkan device for it, so inside the container (read-only root, no privileges, 2 GB) the answer must be yes.
        end = time.monotonic() + VULKAN_WAIT_S
        while j.get("dv5_placebo") is not True and time.monotonic() < end:
            time.sleep(1)
            j = json.loads(self.get("/api/media/limits")[2])
        usable = j.get("dv5_placebo") is True
        self.ok("vulkan_tone_mapping_usable", usable, "the app's self-test of the Vulkan tone-mapping filter passed" if usable else
                f"the self-test had not passed after {VULKAN_WAIT_S:g} s: the image has no usable Vulkan device")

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
        _, u, v = mean_chroma(self.cid, body, ".jpg")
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
            # a throwaway render first (encoder start-up, cold page cache), then minute 1, then minute 20, so the first render of a
            # format never lands on the minute-20 time and inflates the ratio
            st, _, _, _ = self.post("/api/clip", {"item": long_id, "start": 300_000, "end": 304_000, "format": fmt})
            if st != 200:
                raise RuntimeError(f"{fmt} warm-up clip answered {st}")
            for label, start in (("m1", 60_000), ("m20", 1_200_000)):
                st, _, body, dt = self.post("/api/clip", {"item": long_id, "start": start, "end": start + 4000, "format": fmt})
                if st != 200:
                    raise RuntimeError(f"{fmt} clip at {label} answered {st}")
                times[label] = dt
                if fmt == "webp":
                    frames = body.count(b"ANMF")
                    good = body[:4] == b"RIFF" and body[8:12] == b"WEBP" and frames > 1
                    notes.append(f"webp@{label}: {frames} frames, {len(body)} bytes")
                else:
                    pr = probe_bytes(self.cid, body, f".{fmt}")
                    good = bool(pr["frames"]) and 3.0 <= (pr["duration"] or 4.0) <= 5.5
                    notes.append(f"{fmt}@{label}: {pr['codec']} {pr['width']}x{pr['height']} {pr['frames']}f {pr['duration']:.1f}s")
                valid &= good
                if fmt == "gif":
                    _, u, v = mean_chroma(self.cid, body, ".gif")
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

    def ts_tail(self) -> None:
        """A picture in the last 50 ms of the transport-stream fixture is a picture, as a preview and as an exact render
        (neither seek has an index to aim at)."""
        item = self.item("interlaced_mpeg2.ts")
        end = int(self.files["interlaced_mpeg2.ts"]["duration"] * 1000)
        answers = []
        for accurate in ("false", "true"):
            for t in (end - 49, end - 19, end - 1):
                st, _, body, _ = self.get(f"/api/frame?item={item}&t={t}&accurate={accurate}")
                answers.append((t, st, body))
        self.ok("ts_tail_picture", *tail_pictures_ok(answers))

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
            ps = probe_bytes(self.cid, still, ".jpg")
            pc = probe_bytes(self.cid, clip, ".mp4")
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
            _, u, v = mean_chroma(self.cid, jpg, ".jpg")
            got = nearest_hue(u, v, cols)
            if start // 1000 != sec or got != sec:
                bad.append(f"hit at {start} ms, picture shows second {got}, expected {sec}")
        self.ok("search_hit_still_matches", not bad, "; ".join(bad) or "hits at 7000 and 3000 ms, pictures match")

    def pressure(self) -> None:
        assert self.sampler  # noqa: S101 - narrows an Optional for the type checker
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
        window = self.sampler.since(t0)
        self.detail["pressure"] = {"statuses": statuses, "seconds": round(time.time() - t0, 2),
                                   "peak_ffmpeg_sum_mib": round(max((sum(s["ffmpeg"]) for s in window), default=0) / 1024, 1),
                                   "peak_concurrent_ffmpeg": max_concurrent_ffmpeg(window)}
        self.ok("pressure_ran", *pressure_verdict(statuses, window, 6))

    def small_behind_large(self) -> None:
        """Twelve 1080p thumbnails requested once two 2160p HDR GIF renders run: the thumbnails must not wait for the renders."""
        assert self.sampler  # noqa: S101 - narrows an Optional for the type checker
        hdr, hd = self.item("uhd_hdr10.mkv"), self.item("hd_sdr.mkv")
        t0 = time.time()
        with concurrent.futures.ThreadPoolExecutor(SMALL_BEHIND_RENDERS + SMALL_BEHIND_THUMBS) as pool:
            # these ranges belong to this step alone: a clip another step asks for would come from the cache there, and
            # the cancel step that follows needs its render to really start
            renders = [pool.submit(self.post, "/api/clip", {"item": hdr, "start": 30 + i * 40, "end": 2920 + i * 40, "format": "gif",
                                                           "preset": "full"}, timeout=300) for i in range(SMALL_BEHIND_RENDERS)]
            if self.sampler.wait_for(lambda s: s.get("ffn", 0) >= SMALL_BEHIND_RENDERS, t0, 30) is None:
                for f in renders:
                    f.result()
                self.ok("small_behind_large_ran", False, f"the {SMALL_BEHIND_RENDERS} renders never ran together, so nothing waited")
                raise RuntimeError("the large renders never overlapped")

            def thumb(i: int) -> tuple[Any, float, bool]:
                try:
                    st, _, _, dt = self.get(f"/api/frame?item={hd}&t={100 + i * 230}&h=180&accurate=false", timeout=300)
                except (OSError, http.client.HTTPException):
                    return "dropped", time.time() - t0, False
                return st, dt, not any(f.done() for f in renders)
            answers = [pool.submit(thumb, i) for i in range(SMALL_BEHIND_THUMBS)]
            got = [f.result() for f in answers]
            for f in renders:
                f.result()
        times = [dt for _, dt, _ in got]
        median = statistics.median(times)
        self.m["thumb_wait_behind_4k_median"] = median
        self.detail["small_behind_large"] = {"thumb_seconds": [round(x, 3) for x in times], "statuses": [st for st, _, _ in got],
                                              "renders": [r.result()[0] for r in renders]}
        print(f"gate: thumbnails behind {SMALL_BEHIND_RENDERS} 2160p renders: median {median:.2f} s over {len(times)} requests "
              f"(budget {SMALL_BEHIND_MEDIAN_S:g} s), slowest {max(times):.2f} s", file=sys.stderr, flush=True)
        self.ok("small_behind_large_ran", *small_behind_verdict([st for st, _, _ in got], [r for _, _, r in got]))

    def cancel(self) -> None:
        assert self.sampler  # noqa: S101 - narrows an Optional for the type checker
        hdr = self.item("uhd_hdr10.mkv")
        body = json.dumps({"item": hdr, "start": 10, "end": 2900, "format": "gif", "preset": "full"}).encode()
        t_start = time.time()
        sock = socket.create_connection(("127.0.0.1", self.a.port), timeout=30)
        try:
            sock.sendall(b"POST /api/clip HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                         + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            seen = self.sampler.wait_for(lambda s: s.get("ffn", 0) > 0, t_start, 20)
            if seen is None:
                self.ok("cancel_had_live_ffmpeg", False, "no ffmpeg (ffprobe does not count) appeared for the long render")
                raise RuntimeError("no FFmpeg render process appeared, so there was nothing to cancel")
            t_pre = time.time()
            probe = self.sampler.wait_for(lambda s: True, t_pre, 5)       # the first line taken after this moment: alive right now
            alive, why = render_alive(probe)
            if select.select([sock], [], [], 0)[0]:                      # readable: the app already answered or closed
                alive, why = False, "the app had already answered the request when it was cancelled"
            self.ok("cancel_had_live_ffmpeg", alive, why)
            if not alive:
                raise RuntimeError(why)
        finally:
            sock.close()                                    # what a browser does when the request is aborted
        t_cancel = time.time()
        after = self.sampler.wait_for(lambda s: s["ts"] >= t_cancel + 2.0, t_cancel, 10)
        if after is None:
            raise RuntimeError("the sampler gave no sample 2 s after the cancel")
        self.m["ffmpeg_after_cancel"] = float(len(after["ffmpeg"]))
        time.sleep(1)

    # -- the optional readers. They run after every step whose timing or sampler reading a stray process would disturb (pressure,
    # small jobs, cancel) and before the filesystem and shutdown steps, so the stray-writes check covers what they did and the
    # shutdown starts with no reader running. Each has its own title: no other step asks for these files.
    def seed_readers(self) -> None:
        """Put the readers' titles in the running app's library, through the app's own sync (scripts/gate/seed_readers.py)."""
        r = in_container(self.cid, ["python", "/tmp/gate/seed_readers.py", "--media", "/media", "--data", "/data"], timeout=120)  # noqa: S108 - a path inside the test container
        if r.returncode != 0:
            raise RuntimeError("seeding the readers' titles failed: " + (r.stderr or r.stdout).decode(errors="replace")[-400:])
        info = json.loads(r.stdout.decode().strip().splitlines()[-1])
        self.reader_ids = {k: v for k, v in info["items"].items() if v}
        self.reader_jobs = info["jobs"]

    def put_setting(self, name: str, value: Any) -> None:
        """The route the Settings page's switches use."""
        st, _, body, _ = self.http.call("PUT", "/api/settings", {name: value})
        if st != 200:
            raise RuntimeError(f"switching {name} to {value} answered {st}: {body[:200].decode(errors='replace')}")

    def tmp_names(self) -> list[str]:
        r = in_container(self.cid, ["ls", "-A", "/tmp"])  # noqa: S108 - a path inside the test container
        if r.returncode != 0:
            raise RuntimeError("could not list /tmp in the container")
        return r.stdout.decode(errors="replace").split()

    def wait_lane_done(self, lane: str, timeout_s: float) -> tuple[bool, dict[str, int]]:
        end, lanes = time.monotonic() + timeout_s, {}
        while time.monotonic() < end:
            lanes = json.loads(self.get("/api/status")[2])["crawler"]["lanes"].get(lane, {})
            if lane_finished(lanes):
                return True, lanes
            time.sleep(1)
        return False, lanes

    def search_for(self, word: str, item_id: int) -> tuple[list[dict[str, Any]], int]:
        """The hits for `word` and how many searches it took, asked again each second until this title is among them or `SEARCH_TRIES` is used up. The
        app answers the first search after an index change from the titles it already had and reloads behind it."""
        for tries in range(1, SEARCH_TRIES + 1):
            hits = json.loads(self.get(f"/api/search?q={word}")[2]).get("hits", [])
            if tries == SEARCH_TRIES or any(h.get("item_id") == item_id for h in hits):
                break
            time.sleep(1)
        return hits, tries

    def reader_step(self, lane: str) -> None:
        assert self.sampler  # noqa: S101 - narrows an Optional for the type checker
        case = READER_BY_LANE[lane]
        names = [n for n in CHECKS if n.startswith(f"reader_{lane}_")]
        facts = (self.files.get(case.fixture) or {}).get("reader") or {}
        item_id = self.reader_ids.get(case.fixture)
        if item_id is None or not facts:
            why = NO_RECORDING if lane == "speech" and case.fixture not in self.files else f"no title for {case.fixture} was seeded"
            for n in names:
                self.ok(n, None, why)
            return
        if self.reader_jobs.get(case.fixture) != lane:
            self.ok(f"reader_{lane}_indexed", False,
                    f"the sync queued the title on {self.reader_jobs.get(case.fixture)!r}, expected {lane!r}")
            return
        before = self.tmp_names()
        t0 = time.time()
        base_kb = self.sampler.samples[-1]["app_kb"] if self.sampler.samples else 0
        self.put_setting(case.setting, True)            # what a person does on the Settings page
        try:
            finished, lanes = self.wait_lane_done(lane, case.timeout_s)
        finally:
            self.put_setting(case.setting, False)
        self.sampler.wait_for(lambda s: not s["ffmpeg"] and not s.get("prog"), time.time(), 6)    # let its processes end
        self.m[case.budget] = reader_rss_peak(self.sampler.since(t0), base_kb)
        left = new_tmp_names(before, self.tmp_names(), case.tmp_prefixes)
        self.ok(f"reader_{lane}_tmp_gone", not left, f"left in /tmp: {left}" if left else "no private folder of the reader is left in /tmp")
        item = json.loads(self.get(f"/api/items/{item_id}")[2])
        cues = [c["text"] for c in json.loads(self.get(f"/api/items/{item_id}/cues?around=0&radius=5")[2])["cues"]]
        self.detail.setdefault("readers", {})[lane] = {"finished": finished, "lanes": lanes, "item": item, "cues": cues[:6]}
        if not finished:
            stuck = f"the job had not finished after {case.timeout_s:g} s; lane counts {lanes}; state {item.get('sub_state')}"
            for n in (f"reader_{lane}_indexed", f"reader_{lane}_found", *(["reader_ocr_other_track_unread"] if lane == "ocr" else [])):
                self.ok(n, False, stuck)
            return
        self.ok(f"reader_{lane}_indexed", *indexed_verdict(lane, item, cues))
        hits, tries = self.search_for(facts["word"], item_id)
        found, detail = found_verdict(facts["word"], item_id, hits, cues)
        self.ok(f"reader_{lane}_found", found, f"{detail} (after {tries} searches)")
        if lane == "ocr" and not found:       # the other word's absence means nothing while the title itself is not found
            self.ok("reader_ocr_other_track_unread", None, "not run: the search for the title's own word did not find it")
        elif lane == "ocr":
            english = next(t["index"] for t in self.files[case.fixture]["subtitles"] if t["language"] == "eng")
            other = json.loads(self.get(f"/api/search?q={facts['other_word']}")[2]).get("hits", [])
            self.ok("reader_ocr_other_track_unread", *other_track_verdict(item, english, lanes, facts["other_word"], other))

    def filesystem(self) -> None:
        diff = docker("diff", self.cid).stdout.decode().splitlines()
        stray = stray_diff(diff, self.diff_baseline)
        # Three independent proofs that the root is read-only: the daemon's own setting, the root mount's options, and a write by
        # root (which owns /usr, so the write succeeds on a normal root and fails only for want of a writable filesystem).
        host_ro = docker("inspect", "-f", "{{.HostConfig.ReadonlyRootfs}}", self.cid, check=False).stdout.decode().strip() == "true"
        mount_ro = root_mount_readonly(in_container(self.cid, ["cat", "/proc/mounts"]).stdout.decode(errors="replace"))
        w = docker("exec", "--user", "0", self.cid, "sh", "-c", "touch /usr/gate-write-test; echo rc=$?", check=False)
        out = (w.stdout + w.stderr).decode(errors="replace")
        wrote = "rc=0" in out
        refused_by_fs = "Read-only file system" in out
        self.m["rootfs_stray_writes"] = float(len(stray) + (1 if wrote else 0))
        self.ok("read_only_root", host_ro and mount_ro and refused_by_fs and not wrote,
                f"HostConfig.ReadonlyRootfs {host_ro}, root mount ro {mount_ro}, write to /usr by root "
                + ("succeeded" if wrote else "refused: read-only file system" if refused_by_fs else "refused for another reason"))
        self.detail["docker_diff_stray"] = stray[:20]
        self.detail["docker_diff_baseline"] = self.diff_baseline[:20]
        self.m["media_changes"] = float(sum(1 for k, v in self._media_hash().items() if self.media_hash0.get(k) != v))

    def shutdown(self) -> None:
        assert self.sampler  # noqa: S101 - narrows an Optional for the type checker
        hdr = self.item("uhd_hdr10.mkv")
        ex = concurrent.futures.ThreadPoolExecutor(2)
        futures = [ex.submit(self._shutdown_request, hdr, i) for i in range(2)]
        t_wait = time.time()
        seen = self.sampler.wait_for(lambda s: s.get("ffn", 0) > 0, t_wait, 20)
        t_pre = time.time()
        probe = self.sampler.wait_for(lambda s: True, t_pre, 5) if seen is not None else None   # alive right before the signal
        alive, why = render_alive(probe)
        self.ok("sigterm_had_live_ffmpeg", alive, why if seen is not None else "no ffmpeg (ffprobe does not count) appeared for the renders")
        events = in_container(self.cid, ["cat", "/sys/fs/cgroup/memory.events"])
        self.final_oom = parse_oom_kill(events.stdout.decode(errors="replace")) if events.returncode == 0 else None
        self.ok("sampler_healthy", *sampler_health(self.sampler.samples, time.time(), self.sampler.alive()))
        t0 = time.time()
        r = docker("stop", "-t", "30", self.cid, check=False, timeout=60)
        took = time.time() - t0
        code = int(docker("inspect", "-f", "{{.State.ExitCode}}", self.cid).stdout.decode().strip())
        killed = docker("inspect", "-f", "{{.State.OOMKilled}}", self.cid, check=False).stdout.decode().strip()
        self.state_oom_killed = {"true": True, "false": False}.get(killed)
        time.sleep(0.5)
        answers = []
        for f in futures:
            try:
                answers.append(f.result(timeout=15))
            except Exception as e:  # a request that never finished is a bad answer
                answers.append({"status": "no answer", "error": repr(e)})
        ex.shutdown(wait=False, cancel_futures=True)
        self.detail["shutdown_answers"] = answers
        bad = [a for a in answers if not shutdown_answer_ok(a)]
        self.ok("shutdown_answers", not bad, f"answers {[a.get('status') for a in answers]}"
                + (f"; expected 200 or 503 with Retry-After, got {bad}" if bad else ""))
        self.m["sigterm_exit"] = took if r.returncode == 0 else None
        self.m["sigterm_exit_code"] = float(code)
        if alive:      # without a render alive at the signal there is nothing to have been left behind
            self.m["ffmpeg_after_sigterm"] = float(ffmpeg_left_after(self.sampler.since(t0), t0))

    def _shutdown_request(self, item: int, i: int) -> dict[str, Any]:
        """A render in flight when the stop comes. Its answer is judged on its own and is not counted among the 5xx."""
        try:
            st, hd, _, _ = self.post("/api/clip", {"item": item, "start": 300 + i * 50, "end": 2800, "format": "gif", "preset": "full"},
                                     timeout=60, tag="shutdown")
        except (OSError, http.client.HTTPException) as e:
            return {"status": "dropped", "error": repr(e)}
        return {"status": st, "retry_after": "retry-after" in hd}

    def summarise(self) -> None:
        """Run-wide figures from the sampler, taken once the container has stopped, so the shutdown window is included."""
        assert self.sampler  # noqa: S101 - narrows an Optional for the type checker
        sm = summarise_samples(self.sampler.samples)
        self.m.update({k: v for k, v in sm.items() if k != "oom_kill"})
        self.m["oom_kill"] = total_oom_kills(sm["oom_kill"], self.state_oom_killed, self.final_oom)

    # -- orchestration
    def steps(self) -> list[tuple[str, Callable[[], Any]]]:
        """The steps after start-up, in order. The readers come after the sampler-sensitive steps and before the filesystem check."""
        return [("idle", self.idle), ("limits", self.limits), ("thumbnails", self.thumbs), ("stills", self.stills),
                ("clips", self.clips), ("strips", self.strips_and_meme), ("shapes", self.shapes), ("ts-tail", self.ts_tail), ("search", self.search),
                ("pressure", self.pressure), ("small-jobs", self.small_behind_large), ("cancel", self.cancel),
                ("seed-readers", self.seed_readers), *((f"reader-{c.lane}", lambda lane=c.lane: self.reader_step(lane)) for c in READER_CASES),
                ("filesystem", self.filesystem), ("shutdown", self.shutdown)]

    def run(self) -> dict[str, Any]:
        try:
            if docker("inspect", "-f", "{{.Id}}", self.name, check=False).returncode == 0:
                raise GateRefused(f"a container named {self.name} already exists and is not this run's: the name is already in use, "
                                  "so it is left alone. Pick another with --name.")
            digest = docker("inspect", "-f", "{{.Id}}", self.a.image, check=False).stdout.decode().strip()
            ffv = self.run_container("--rm", "--entrypoint", "ffmpeg", self.a.image, "-hide_banner", "-version",
                                     check=False).stdout.decode().splitlines()
            print(f"gate: image {self.a.image} {digest[:19]}", file=sys.stderr, flush=True)
            self.step("seed", self.seed)
            self.step("start", self.start)
            if self.sampler is not None:
                for label, fn in self.steps():
                    self.step(label, fn)
                self.sampler.stop()
                self.step("summary", self.summarise)
            self.m["http_5xx"] = float(self.http.five_xx) if self.http.log else None      # answers during shutdown are judged on their own
            self.detail["dropped_connections_outside_pressure"] = self.http.dropped
            self.detail["requests"] = self.http.log
            self.detail["sample_count"] = len(self.sampler.samples) if self.sampler else 0
            logs = docker("logs", "--tail", "40", self.cid, check=False) if self.cid else None
            self.detail["container_log_tail"] = (logs.stdout + logs.stderr).decode(errors="replace").splitlines()[-40:] if logs else []
            return build_report(image=self.a.image, digest=digest, ffmpeg=(ffv[0] if ffv else ""), key=self.manifest.get("key", ""),
                                calibrate=self.a.calibrate, measurements=self.m, checks=self.c, detail=self.detail)
        finally:
            self.cleanup()


def _unwind(signum: int, frame: Any) -> None:
    """A stop from the CI runner or a Ctrl-C: raise, so the `finally` that removes this run's containers runs."""
    raise SystemExit(128 + signum)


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
    signal.signal(signal.SIGTERM, _unwind)
    signal.signal(signal.SIGINT, _unwind)
    try:
        report = Gate(a).run()
    except GateRefused as e:
        print(f"gate: {e}", file=sys.stderr)
        return 2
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
