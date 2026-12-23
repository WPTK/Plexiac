"""The gate's own arithmetic: percentiles, budget evaluation, "skipped means failed", the report shape."""
from __future__ import annotations

import json

import pytest


def full(gate, **over):
    """A measurement set in which every budget sits at half its limit, with `over` applied."""
    m = {b["name"]: b["limit"] / 2 for b in gate.BUDGETS}
    m.update(over)
    return m


def checks_ok(gate):
    return {n: {"ok": True, "detail": ""} for n in gate.CHECKS}


def test_p95_nearest_rank(gate):
    assert gate.p95([1.0]) == 1.0
    assert gate.p95(list(map(float, range(1, 21)))) == 19.0       # 20 samples: the 19th, the maximum is left out
    assert gate.p95([5.0, 1.0, 3.0]) == 5.0
    assert gate.p95([float(i) for i in range(1, 101)]) == 95.0
    with pytest.raises(ValueError):
        gate.p95([])


def test_budget_table_is_well_formed(gate):
    names = [b["name"] for b in gate.BUDGETS]
    assert len(names) == len(set(names))
    for b in gate.BUDGETS:
        assert set(b) == {"name", "limit", "unit", "what"}
        assert b["limit"] >= 0 and b["unit"] and b["what"]
    limits = {b["name"]: b["limit"] for b in gate.BUDGETS}
    # The owner-approved memory figures, exactly. Time budgets may be tightened by calibration, never loosened past
    # the ceilings that were approved.
    assert limits["oom_kill"] == 0 and limits["memory_peak"] == 1.6 and limits["ffmpeg_rss_sum_max"] == 1024
    assert limits["ffmpeg_rss_single_max"] == 640 and limits["http_5xx"] == 0
    ceilings = {"app_rss_idle": 250, "thumb_cached_p95": 150, "thumb_cold_p95_long": 1.0, "thumb_cold_p95_4k": 3.0,
                "still_cold_long": 2.0, "still_cold_4k": 4.0, "clip_m20_gif": 10, "clip_m20_webp": 8, "clip_m20_mp4": 8,
                "clip_4k_gif": 30, "clip_4k_webp": 20, "clip_4k_mp4": 20, "strip_long": 10, "strip_4k": 20,
                "sigterm_exit": 10}
    assert all(limits[name] <= ceiling for name, ceiling in ceilings.items())


def test_evaluate_pass_fail_and_boundary(gate):
    rows = {r["name"]: r for r in gate.evaluate(full(gate, memory_peak=1.6, strip_4k=20.01, oom_kill=1))}
    assert rows["memory_peak"]["status"] == "pass"            # at the limit holds
    assert rows["strip_4k"]["status"] == "fail" and not rows["strip_4k"]["passed"]
    assert rows["oom_kill"]["status"] == "fail" and rows["oom_kill"]["slack"] is None
    assert rows["app_rss_idle"]["slack"] == pytest.approx(2.0)


def test_skipped_means_failed(gate):
    m = full(gate)
    del m["strip_long"]
    m["clip_m20_gif"] = None
    rows = {r["name"]: r for r in gate.evaluate(m)}
    assert rows["strip_long"]["status"] == "not_run" and rows["clip_m20_gif"]["status"] == "not_run"
    assert not rows["strip_long"]["passed"]
    assert not gate.verdict(gate.evaluate(m), gate.evaluate_checks(checks_ok(gate)))
    assert gate.verdict(gate.evaluate(full(gate)), gate.evaluate_checks(checks_ok(gate)))


def test_a_check_that_did_not_run_fails(gate):
    c = checks_ok(gate)
    del c["shape_vfr"]
    c["meme_renders"] = {"ok": None, "detail": "boom"}
    c["pressure_ran"] = {"ok": False, "detail": "x"}
    rows = {r["name"]: r for r in gate.evaluate_checks(c)}
    assert rows["shape_vfr"]["status"] == "not_run"
    assert rows["meme_renders"]["status"] == "not_run"
    assert rows["pressure_ran"]["status"] == "fail"
    assert not gate.verdict(gate.evaluate(full(gate)), list(rows.values()))


def test_suggestions_only_above_two_x_slack(gate):
    assert gate.suggest_limit(0.5, 1.0) is None            # exactly 2x is not more than 2x
    assert gate.suggest_limit(0.4, 1.0) == pytest.approx(0.6)
    assert gate.suggest_limit(0.0, 1.0) is None and gate.suggest_limit(0.1, 0) is None
    adv = gate.calibration_advice(gate.evaluate(full(gate, app_rss_idle=60.0)))
    assert [a["name"] for a in adv] == ["app_rss_idle"] and adv[0]["suggested"] == 90


def test_report_schema_and_json_round_trip(gate):
    rep = gate.build_report(image="img:x", digest="sha256:abc", ffmpeg="ffmpeg version 7.1", key="k1", calibrate=True,
                            measurements=full(gate, app_rss_idle=50.0), checks=checks_ok(gate), detail={"errors": []})
    again = json.loads(json.dumps(rep))
    assert {"schema", "image", "image_digest", "ffmpeg", "fixture_key", "calibrate", "passed", "budgets", "checks", "measurements",
            "detail", "calibration"} <= set(again)
    assert again["schema"] == 1 and again["passed"] is True
    for row in again["budgets"]:
        assert {"name", "limit", "unit", "what", "value", "status", "passed", "slack"} <= set(row)
    assert {"name", "status", "passed", "detail"} <= set(again["checks"][0])
    plain = gate.build_report(image="i", digest="", ffmpeg="", key="", calibrate=False, measurements={}, checks={}, detail={})
    assert "calibration" not in plain and plain["passed"] is False


def test_markdown_lists_every_budget(gate):
    rep = gate.build_report(image="i", digest="", ffmpeg="f", key="k", calibrate=False, measurements=full(gate, http_5xx=2), checks={},
                            detail={})
    md = gate.markdown(rep)
    assert md.startswith("### Container gate: FAIL")
    for b in gate.BUDGETS:
        assert f"| {b['name']} |" in md
    assert "not_run" in md


def sample(ts, ffmpeg=(), app=100_000, peak=None, cur=None, oom=0):
    return {"ts": ts, "ffmpeg": list(ffmpeg), "app_kb": app, "cur": cur, "peak": peak, "oom_kill": oom}


def test_sample_summary(gate):
    s = [sample(1, [100_000, 200_000], peak=500 * 2**20), sample(2, [300_000], peak=1.5 * 2**30), sample(3, [], oom=2)]
    out = gate.summarise_samples(s)
    assert out["ffmpeg_rss_sum_max"] == pytest.approx(300_000 / 1024)
    assert out["ffmpeg_rss_single_max"] == pytest.approx(300_000 / 1024)
    assert out["memory_peak"] == pytest.approx(1.5) and out["oom_kill"] == 2
    assert out["pids_peak"] is None                            # these samples carry no pids figure
    assert gate.summarise_samples([])["memory_peak"] is None      # no samples: nothing was measured, so it fails as not run


def test_pids_peak_budget_exists_and_summarise_reads_it(gate):
    assert any(b["name"] == "pids_peak" and b["unit"] == "count" for b in gate.BUDGETS)
    with_peak = [{**sample(1, []), "pids": 30, "pids_peak": 80}, {**sample(2, []), "pids": 40, "pids_peak": 75}]
    assert gate.summarise_samples(with_peak)["pids_peak"] == 80
    old_kernel = [{**sample(1, []), "pids": 30, "pids_peak": None}, {**sample(2, []), "pids": 55, "pids_peak": None}]
    assert gate.summarise_samples(old_kernel)["pids_peak"] == 55      # no pids.peak file: the largest sample stands in


def test_ffmpeg_left_after_signal(gate):
    s = [sample(10, [1]), sample(11, [1]), sample(12, [], app=0), sample(13, [5], app=0), sample(25, [5], app=100)]
    assert gate.ffmpeg_left_after(s, 11.0, 10.0) == 2        # one while the app is gone, one more than 10 s after the signal
    assert gate.ffmpeg_left_after([sample(20, [])], 10.0) == 0
    assert gate.ffmpeg_left_after([sample(5, [1])], 10.0) == 0        # before the signal


def test_nearest_hue_is_by_direction(gate):
    pal = [(208, 128), (128, 208), (48, 128), (128, 48)]
    assert gate.nearest_hue(190, 130, pal) == 0
    assert gate.nearest_hue(120, 190, pal) == 1
    assert gate.nearest_hue(60, 120, pal) == 2
    assert gate.nearest_hue(130, 70, pal) == 3


def test_thumbnail_median_behind_large_renders_has_a_5_second_budget(gate):
    b = next(b for b in gate.BUDGETS if b["name"] == "thumb_wait_behind_4k_median")
    assert b["limit"] == 5.0 and b["unit"] == "s"
    rows = {r["name"]: r for r in gate.evaluate(full(gate, thumb_wait_behind_4k_median=5.0))}
    assert rows["thumb_wait_behind_4k_median"]["status"] == "pass"
    rows = {r["name"]: r for r in gate.evaluate(full(gate, thumb_wait_behind_4k_median=5.01))}
    assert rows["thumb_wait_behind_4k_median"]["status"] == "fail"
    del_row = {r["name"]: r for r in gate.evaluate({k: v for k, v in full(gate).items() if k != "thumb_wait_behind_4k_median"})}
    assert del_row["thumb_wait_behind_4k_median"]["status"] == "not_run"      # a skipped step is a failure


def test_small_behind_verdict(gate):
    ok = [200] * 12
    assert gate.small_behind_verdict(ok, [True] * 12)[0]
    assert not gate.small_behind_verdict(ok, [True] * 11 + [False])[0]             # one answer after the renders ended
    assert not gate.small_behind_verdict(ok, [True] * 6 + [False] * 6)[0]          # waited behind nothing: the median proves nothing
    assert not gate.small_behind_verdict([200] * 11, [True] * 11)[0]
    assert not gate.small_behind_verdict([200] * 11 + [429], [True] * 12)[0]
    assert not gate.small_behind_verdict([200] * 11 + ["dropped"], [True] * 12)[0]
