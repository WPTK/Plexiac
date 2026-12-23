"""scripts/soak.py: the verdict, the request mix and the run loop, against fakes. Nothing here starts Docker."""
from __future__ import annotations

import http.client
import json
import random
import re
import sys
import threading
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import soak
from gate import sampler

MIB_KB = 1024          # the sampler reports app memory in KiB
STEP_S = 30.0
MINUTES = 20


def points(rss_mib=lambda m: 100.0, fds=lambda m: 40, n=None, oom=0, peak_gib=0.8, held_gib=0.6):
    """One point every 30 s for 20 minutes; the callables take the minute."""
    n = n or int(MINUTES * 60 / STEP_S)
    out = []
    for i in range(n):
        minute = i * STEP_S / 60
        out.append({"ts": 1000.0 + i * STEP_S, "app_kb": int(rss_mib(minute) * MIB_KB), "cur": int(0.5 * 2**30),
                    "peak": int(peak_gib * 2**30),
                    "held": int(held_gib * 2**30), "held_peak": int(held_gib * 2**30), "oom_kill": oom, "fds": fds(minute), "ffn": 0, "sampler_alive": True})
    return out


OK_REQUESTS = [{"path": "/api/search?q=a", "status": 200, "s": 0.01}, {"path": "/api/frame", "status": 429, "s": 0.01}]


def failed(rows):
    return {r["name"] for r in rows if not r["ok"]}


def test_a_steady_run_passes():
    rows = soak.verdict(points(rss_mib=lambda m: 100 + (m % 2)), OK_REQUESTS, healthy=True)
    assert failed(rows) == set()
    assert soak.passed(rows)


def test_a_climbing_rss_fails():
    rows = soak.verdict(points(rss_mib=lambda m: 100 + 5 * m), OK_REQUESTS, healthy=True)
    assert {"rss_slope", "rss_quarters"} <= failed(rows)
    assert not soak.passed(rows)


def test_a_climbing_fd_count_fails():
    rows = soak.verdict(points(fds=lambda m: 40 + 10 * m), OK_REQUESTS, healthy=True)
    assert failed(rows) == {"fd_growth"}


def test_warm_up_is_discarded():
    """Memory that climbs while the caches fill (the first fifth of the run) is not growth."""
    rows = soak.verdict(points(rss_mib=lambda m: 100 + 8 * m if m < 4 else 132, fds=lambda m: 40 + 5 * m if m < 4 else 60),
                        OK_REQUESTS, healthy=True)
    assert failed(rows) == set()


def test_a_5xx_fails():
    bad = [*OK_REQUESTS, {"path": "/api/clip", "status": 500, "s": 0.1}]
    assert failed(soak.verdict(points(), bad, healthy=True)) == {"no_5xx"}


def test_a_dropped_connection_fails():
    bad = [*OK_REQUESTS, {"path": "/api/clip", "status": None, "s": 0.1}]
    assert failed(soak.verdict(points(), bad, healthy=True)) == {"no_5xx"}


def test_an_oom_kill_and_held_memory_over_the_limit_fail():
    limit = soak.LIMITS["memory_held_gib"]
    assert failed(soak.verdict(points(oom=1), OK_REQUESTS, healthy=True)) == {"oom_kill"}
    assert failed(soak.verdict(points(peak_gib=1.9, held_gib=limit + 0.1), OK_REQUESTS, healthy=True)) == {"memory_held"}


def test_file_cache_in_the_peak_is_not_held_memory():
    rows = soak.verdict(points(peak_gib=1.72, held_gib=0.63), OK_REQUESTS, healthy=True)
    assert failed(rows) == set()
    assert "1.72 GiB" in next(r["detail"] for r in rows if r["name"] == "memory_held")


def test_no_held_reading_fails():
    pts = [{**p, "held": None, "held_peak": None} for p in points()]
    assert failed(soak.verdict(pts, OK_REQUESTS, healthy=True)) == {"memory_held"}
    later = points()                       # read once, then not again: the carried maximum must not stand in for readings
    later[1:] = [{**p, "held": None} for p in later[1:]]
    assert failed(soak.verdict(later, OK_REQUESTS, healthy=True)) == {"memory_held"}


def test_the_sampler_keeps_the_highest_held_reading(tmp_path, monkeypatch, capsys):
    readings = iter([5, 9, None, 3])

    def sleep(_):
        if not readings.__length_hint__():
            raise KeyboardInterrupt

    monkeypatch.setattr(sampler, "OUT", str(tmp_path / "samples.jsonl"))
    monkeypatch.setattr(sampler, "sample", lambda: {"held": next(readings)})
    monkeypatch.setattr(sampler, "time", types.SimpleNamespace(monotonic=lambda: 0.0, sleep=sleep))
    with pytest.raises(KeyboardInterrupt):
        sampler.main()
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["held_peak"] for line in lines] == [5, 9, 9, 9]


def test_held_memory_leaves_out_file_cache_and_reclaimable_slab(tmp_path):
    (tmp_path / "memory.current").write_text("1000\n")
    (tmp_path / "memory.stat").write_text("anon 300\nfile 600\nshmem 50\nfile_dirty 20\nfile_writeback 10\nslab_reclaimable 70\n")
    assert sampler.held_bytes(str(tmp_path)) == 1000 - (600 - 50 - 20 - 10) - 70
    (tmp_path / "memory.stat").write_text("anon 300\n")
    assert sampler.held_bytes(str(tmp_path)) is None


def stopped_after(pts, n, alive=False):
    """The sampler dies after n points: the probe keeps copying its last line, with the app's open files read fresh."""
    last = pts[n - 1]
    return pts[:n] + [{**last, "fds": p["fds"], "sampler_alive": alive} for p in pts[n:]]


def test_a_sampler_that_stops_part_way_fails_even_with_a_leak_in_the_app():
    leak = points(rss_mib=lambda m: 100 + 6 * m)            # what the app really did; the sampler saw it only until minute 6
    seen = stopped_after(leak, 12)
    rows = soak.verdict(seen, OK_REQUESTS, healthy=True)
    by = {r["name"]: r for r in rows}
    assert not soak.passed(rows)
    assert not by["samples"]["ok"] and "no new line" in by["samples"]["detail"]
    assert not by["sampler_alive"]["ok"] and "exited by point 13 of 40" in by["sampler_alive"]["detail"]


def test_the_probe_records_the_samplers_state_and_the_open_file_count(monkeypatch):
    """Probe reads Sampler.alive() and the app's last line; a rename of either must fail here, not in a nightly run."""
    class FakeSampler:
        def __init__(self, container):
            self.container, self.samples, self.live = container, [{"ts": 5.0, "app_kb": 7}], True
        def alive(self):
            return self.live
        def stop(self):
            self.live = False

    monkeypatch.setattr(soak.gate, "Sampler", FakeSampler)
    monkeypatch.setattr(soak.gate, "in_container", lambda c, cmd, timeout=None: types.SimpleNamespace(returncode=0, stdout=b"41"))
    probe = soak.Probe("c")
    assert probe() == {"ts": 5.0, "app_kb": 7, "fds": 41, "sampler_alive": True}
    probe.stop()
    assert probe()["sampler_alive"] is False


def test_the_sampler_row_needs_a_reading_at_every_point():
    """A point that carries no sampler_alive value is a probe that could not read it: the row fails and says so."""
    def row(pts):
        return next(r for r in soak.verdict(pts, OK_REQUESTS, healthy=True) if r["name"] == "sampler_alive")
    pts = points()
    assert row(pts)["ok"]
    gap = [{k: v for k, v in p.items() if k != "sampler_alive"} if i == 5 else p for i, p in enumerate(pts)]
    assert not row(gap)["ok"] and "the sampler's state was not read at point 6 of 40" in row(gap)["detail"]
    assert not row([{k: v for k, v in p.items() if k != "sampler_alive"} for p in pts])["ok"]
    assert not row([{**p, "sampler_alive": None} for p in pts])["ok"]
    dead = [{**p, "sampler_alive": False} if i == 7 else p for i, p in enumerate(pts)]
    assert not row(dead)["ok"] and "exited by point 8 of 40" in row(dead)["detail"]


def test_a_sampler_that_hangs_without_exiting_fails_on_its_repeated_lines():
    rows = soak.verdict(stopped_after(points(), 12, alive=True), OK_REQUESTS, healthy=True)
    assert failed(rows) == {"samples"}
    assert "stalled or stopped" in next(r for r in rows if r["name"] == "samples")["detail"]


def test_repeated_samples_are_not_points():
    """Forty points that are really three sample times do not reach the minimum, and say so."""
    rows = soak.verdict(stopped_after(points(), 3, alive=True), OK_REQUESTS, healthy=True)
    detail = next(r for r in rows if r["name"] == "samples")["detail"]
    assert "samples" in failed(rows) and detail.startswith("3 distinct sample times in 40 points")


def test_one_closing_point_that_repeats_the_last_sample_is_not_a_stall():
    pts = points()
    pts.append({**pts[-1]})
    assert failed(soak.verdict(pts, OK_REQUESTS, healthy=True)) == set()


def test_a_missing_sampler_fails_rather_than_passes():
    assert not soak.passed(soak.verdict([], OK_REQUESTS, healthy=True))
    assert "samples" in failed(soak.verdict(points(n=3), OK_REQUESTS, healthy=True))


def test_missing_fd_counts_and_missing_oom_counters_fail_rather_than_pass():
    no_fds = [{**p, "fds": None} for p in points()]
    no_oom = [{**p, "oom_kill": None} for p in points()]
    assert "fd_growth" in failed(soak.verdict(no_fds, OK_REQUESTS, healthy=True))
    assert "oom_kill" in failed(soak.verdict(no_oom, OK_REQUESTS, healthy=True))


def test_no_requests_and_an_unhealthy_end_fail():
    assert "requests" in failed(soak.verdict(points(), [], healthy=True))
    assert "healthy_at_end" in failed(soak.verdict(points(), OK_REQUESTS, healthy=False))
    assert "healthy_at_end" in failed(soak.verdict(points(), OK_REQUESTS, healthy=None))


def test_the_slope_is_a_least_squares_figure_in_mib_per_hour():
    series = [(i * 60.0, (50 + i) * MIB_KB) for i in range(10)]    # 1 MiB a minute
    assert soak.slope_mib_per_hour(series) == pytest.approx(60.0)
    assert soak.slope_mib_per_hour([(0.0, 5)]) == 0.0


# ---- the request mix -------------------------------------------------------------------------------------------------

ITEMS = [{"id": 1, "duration_ms": 600_000, "words": ["harbour", "ferry"]}, {"id": 2, "duration_ms": 90_000, "words": []}]
SAFE = re.compile(r"^(GET /api/(search|frame|items/\d+(/cues)?)|POST /api/(meme|strip|clip))\b")


def test_the_walk_only_uses_read_routes_and_the_three_render_routes():
    rng = random.Random(7)
    seen = set()
    for _ in range(600):
        method, path, body = soak.plan_step(rng, ITEMS)
        assert SAFE.match(f"{method} {path}"), (method, path)
        seen.add(path.split("?")[0].rstrip("0123456789/") if method == "GET" else path)
        if method == "POST":
            assert body is not None
    assert {"/api/search", "/api/frame", "/api/clip", "/api/strip", "/api/meme"} <= seen


def test_the_same_seed_walks_the_same_way():
    a = [soak.plan_step(random.Random(3), ITEMS) for _ in range(1)]
    b = [soak.plan_step(random.Random(3), ITEMS) for _ in range(1)]
    r1, r2 = random.Random(11), random.Random(11)
    assert [soak.plan_step(r1, ITEMS) for _ in range(50)] == [soak.plan_step(r2, ITEMS) for _ in range(50)]
    assert a == b


def test_times_stay_inside_the_item():
    rng = random.Random(1)
    for _ in range(300):
        method, _, body = soak.plan_step(rng, ITEMS)
        if method == "POST" and "start" in body:
            item = next(i for i in ITEMS if i["id"] == body["item"])
            assert 0 <= body["start"] < body["end"] <= item["duration_ms"]


# ---- the loop ---------------------------------------------------------------------------------------------------------

def test_the_loop_keeps_at_most_two_requests_in_flight_and_waits_after_a_429(monkeypatch):
    lock = threading.Lock()
    state = {"now": 0, "max": 0, "calls": 0}
    slept = []

    def call(method, path, body=None):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
            state["calls"] += 1
            n = state["calls"]
        time.sleep(0.002)
        with lock:
            state["now"] -= 1
        return (429, {"retry-after": "1"}, b"") if n % 5 == 0 else (200, {}, b"x")

    real_sleep = time.sleep
    monkeypatch.setattr(soak.time, "sleep", lambda s: slept.append(s) if s >= 0.5 else real_sleep(s))
    result = soak.run(call, lambda: {"ts": time.time(), "app_kb": 1, "fds": 1}, ITEMS, seed=1, seconds=0.4, point_every=0.1)
    assert 1 <= state["max"] <= 2
    assert len(result.requests) == state["calls"] > 10
    assert any(r["status"] == 429 for r in result.requests)
    assert slept and max(slept) <= soak.MAX_RETRY_WAIT_S
    assert len(result.points) >= 3


def test_a_dropped_connection_is_recorded_not_raised():
    def call(method, path, body=None):
        raise ConnectionResetError("gone")
    result = soak.run(call, lambda: {"ts": 0.0}, ITEMS, seed=1, seconds=0.1, point_every=0.05)
    assert result.requests and all(r["status"] is None for r in result.requests)


@pytest.mark.parametrize("exc", [http.client.IncompleteRead(b"x"), http.client.BadStatusLine("no"), http.client.RemoteDisconnected("gone")])
def test_a_client_level_http_error_is_a_dropped_connection_too(exc):
    def call(method, path, body=None):
        raise exc
    result = soak.run(call, lambda: {"ts": 0.0}, ITEMS, seed=1, seconds=0.1, point_every=0.05)
    assert result.requests and all(r["status"] is None for r in result.requests)


def test_a_server_that_is_gone_after_the_run_is_reported_as_unhealthy(monkeypatch, tmp_path):
    class Gone:
        def __init__(self, port):
            pass

        def call(self, method, path, body=None, timeout=0):
            raise ConnectionRefusedError

    seen = {}
    monkeypatch.setattr(soak.gate, "Http", Gone)
    monkeypatch.setattr(soak, "Probe", lambda container: types.SimpleNamespace(stop=lambda: None))
    monkeypatch.setattr(soak, "discover", lambda http, items: ITEMS)
    monkeypatch.setattr(soak, "run", lambda *a, **k: soak.Result())
    monkeypatch.setattr(soak, "verdict", lambda points, requests, *, healthy: seen.update(healthy=healthy) or
                        [{"name": "healthy_after", "ok": healthy, "detail": ""}])
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert soak.main(["http://127.0.0.1:1", "c", str(tmp_path)]) == 1
    assert seen == {"healthy": False}


# ---- the file counter added to the in-container sampler -------------------------------------------------------------------

def test_the_sampler_counts_the_open_files_of_the_app_process(tmp_path):
    for pid, cmd, nfd in (("12", b"python\0-m\0plexiac\0serve\0", 7), ("13", b"python\0other.py\0", 99), ("x", b"", 0)):
        d = tmp_path / pid
        (d / "fd").mkdir(parents=True)
        (d / "cmdline").write_bytes(cmd)
        for i in range(nfd):
            (d / "fd" / str(i)).write_text("")
    assert sampler.app_fds(proc=str(tmp_path)) == 7


def test_the_sampler_reports_none_when_there_is_no_app_process(tmp_path):
    assert sampler.app_fds(proc=str(tmp_path)) is None
