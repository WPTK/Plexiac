"""The release gate report: one row per gate, PASS only when every row passed, and no pass for a part that did not run."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


gate = load("release_gate_under_test", ROOT / "scripts/release_gate.py")
catalog = load("flow_catalog_for_gate_test", ROOT / "tests/browser/flow_catalog.py")

SHA = "0123456789abcdef0123456789abcdef01234567"
CI = """name: ci
on:
  push:
jobs:
  guards:
    name: guards (attribution)
    runs-on: x
  test:
    name: lint and tests
  gate:
    runs-on: x
"""
JOBS = ["guards (attribution)", "lint and tests", "gate"]


def runs(**override):
    out = [{"id": i, "name": n, "status": "completed", "conclusion": "success"} for i, n in enumerate(JOBS, 1)]
    for r in out:
        r.update(override.get(r["name"], {}))
    return out


def browser_folder(tmp_path, drop=None, bad=None):
    folder = tmp_path / "pass"
    folder.mkdir()
    for engine in ("chromium", "webkit"):
        for flow, _ in catalog.FLOWS:
            for size in catalog.SIZES:
                if (engine, flow, size) == drop:
                    continue
                status = "fail" if (engine, flow, size) == bad else "pass"
                (folder / f"{flow}-{size}-{engine}.json").write_text(
                    json.dumps({"engine": engine, "flow": flow, "size": size, "status": status}))
    return folder


def metrics(tmp_path, **change):
    data = {"schema": 1, "passed": True, "budgets": [{"name": "peak", "value": 600.0, "passed": True}],
            "checks": [{"name": "boots", "passed": True}]}
    data.update(change)
    p = tmp_path / "gate-metrics.json"
    p.write_text(json.dumps(data))
    return p


def write(tmp_path, name, data):
    p = tmp_path / name
    p.write_text(json.dumps(data))
    return p


def scorecard(tmp_path, **change):
    data = {"verdict": "pass", "reachable": True, "warned": [], "instance": {"app": "2026.12.21." + SHA[:12]},
            "budgets": [{"name": "x", "value": 1.0, "status": "pass"}]}
    data.update(change)
    return write(tmp_path, "scorecard.json", data)


def everything(tmp_path, **kw):
    args = dict(browser_report=browser_folder(tmp_path), gate_metrics=metrics(tmp_path),
                dependency_report=write(tmp_path, "audit.json", {"dependencies": [{"name": "a", "vulns": []}]}),
                image_report=write(tmp_path, "trivy.json", {"Results": [{"Vulnerabilities": [
                    {"Severity": "HIGH", "FixedVersion": ""}, {"Severity": "LOW", "FixedVersion": "2"}]}]}),
                scorecard=scorecard(tmp_path))
    args.update(kw)
    return gate.build(SHA, CI, args.pop("runs", runs()), catalog.FLOWS, catalog.SIZES, **args)


def test_required_job_names_come_from_ci_yml():
    real = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    names = gate.required_jobs(real)
    assert "lint and tests" in names and len(names) >= 6
    assert gate.required_jobs(CI) == JOBS


def test_all_green_passes_and_exits_zero(tmp_path):
    text, word = everything(tmp_path)
    assert word == "PASS" and text.startswith("# Release gate: PASS")
    assert "NOT RUN" not in text and "fail |" not in text


def test_nothing_given_is_partial_never_pass(tmp_path):
    text, word = gate.build(SHA, CI, runs(), catalog.FLOWS, catalog.SIZES)
    assert word == "PARTIAL"
    for name in ("Browser pass", "Container gate", "Dependency audit", "Image scan", "Real-media scorecard"):
        assert f"| {name}" in text
    assert text.count("NOT RUN") == 5


def test_a_missing_file_is_not_run_not_pass(tmp_path):
    text, word = everything(tmp_path, image_report=tmp_path / "gone.json")
    assert word == "PARTIAL" and "| Image scan | NOT RUN |" in text


def test_a_missing_job_is_not_run(tmp_path):
    _, word = everything(tmp_path, runs=runs()[:2])
    assert word == "PARTIAL"
    rows = gate.ci_rows(JOBS, runs()[:2])
    assert rows[2]["status"] == gate.NOT_RUN and "never a pass" in rows[2]["detail"]


def test_unreadable_check_runs_are_not_run():
    assert {r["status"] for r in gate.ci_rows(JOBS, None)} == {gate.NOT_RUN}


def test_a_failed_skipped_or_unfinished_job_blocks(tmp_path):
    rows = gate.ci_rows(JOBS, runs(**{"gate": {"conclusion": "skipped"}, "lint and tests": {"status": "in_progress", "conclusion": None}}))
    assert [r["status"] for r in rows] == [gate.PASS, gate.NOT_RUN, gate.FAIL]


def test_a_failure_outranks_not_run(tmp_path):
    _, word = everything(tmp_path, runs=runs(gate={"conclusion": "failure"}), scorecard=None)
    assert word == "FAIL"


def test_the_latest_run_of_a_job_counts():
    rows = gate.ci_rows(["gate"], [{"id": 1, "name": "gate", "status": "completed", "conclusion": "failure"},
                                   {"id": 2, "name": "gate", "status": "completed", "conclusion": "success"}])
    assert rows[0]["status"] == gate.PASS


def test_a_dropped_browser_flow_blocks(tmp_path):
    folder = browser_folder(tmp_path, drop=("webkit", "settings", "phone"))
    r = gate.browser_row(folder, catalog.FLOWS, catalog.SIZES)
    assert r["status"] == gate.FAIL and "1 without a result" in r["detail"]


def test_a_failed_browser_flow_blocks(tmp_path):
    r = gate.browser_row(browser_folder(tmp_path, bad=("chromium", "settings", "wide")), catalog.FLOWS, catalog.SIZES)
    assert r["status"] == gate.FAIL and "chromium 21 of 22" in r["detail"]


def test_an_empty_browser_folder_is_not_run(tmp_path):
    empty = tmp_path / "e"
    empty.mkdir()
    assert gate.browser_row(empty, catalog.FLOWS, catalog.SIZES)["status"] == gate.NOT_RUN


def test_a_null_budget_blocks(tmp_path):
    p = metrics(tmp_path, budgets=[{"name": "peak", "value": None, "passed": False}])
    assert gate.gate_metrics_row(p)["status"] == gate.FAIL


def test_gate_metrics_schema_change_blocks(tmp_path):
    assert gate.gate_metrics_row(metrics(tmp_path, schema=2))["status"] == gate.FAIL


def test_a_vulnerable_dependency_blocks(tmp_path):
    p = write(tmp_path, "a.json", {"dependencies": [{"name": "a", "vulns": [{"id": "X"}]}]})
    r = gate.dependency_row(p)
    assert r["status"] == gate.FAIL and "1 known" in r["detail"]


def test_only_fixable_high_findings_block_the_image(tmp_path):
    p = write(tmp_path, "t.json", {"Results": [{"Vulnerabilities": [{"Severity": "CRITICAL", "FixedVersion": "1.2"}]}]})
    assert gate.image_row(p)["status"] == gate.FAIL
    p = write(tmp_path, "t2.json", {"Results": [{"Vulnerabilities": [{"Severity": "CRITICAL"}]}, {"Target": "x"}]})
    assert gate.image_row(p)["status"] == gate.PASS


def test_a_scorecard_from_another_build_blocks(tmp_path):
    p = scorecard(tmp_path, instance={"app": "2026.12.21.ffffffffffff"})
    r = gate.scorecard_row(p, SHA)
    assert r["status"] == gate.FAIL and "another build" in r["detail"]


def test_a_warned_scorecard_blocks(tmp_path):
    assert gate.scorecard_row(scorecard(tmp_path, warned=["slow_thing"]), SHA)["status"] == gate.FAIL


def test_the_scorecard_row_carries_counts_only(tmp_path):
    p = scorecard(tmp_path, warned=["a Secret Title"], checks=[{"name": "Secret Title"}], titles=["Secret Title"])
    r = gate.scorecard_row(p, SHA)
    assert "Secret" not in json.dumps(r)


def test_exit_code_is_zero_only_when_every_row_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "resolve", lambda c: SHA)
    monkeypatch.setattr(gate, "gh_check_runs", lambda sha: runs())
    monkeypatch.setattr(gate, "required_jobs", lambda text: JOBS)
    monkeypatch.setattr(gate, "ci_yml_at", lambda sha: CI)
    monkeypatch.setattr(gate, "commit_time", lambda sha: 0)
    out = tmp_path / "out" / "RELEASE_GATE.md"
    full = ["--browser-report", str(browser_folder(tmp_path)), "--gate-metrics", str(metrics(tmp_path)),
            "--dependency-report", str(write(tmp_path, "a.json", {"dependencies": [{"name": "a", "vulns": []}]})),
            "--image-report", str(write(tmp_path, "t.json", {"Results": []})), "--scorecard", str(scorecard(tmp_path))]
    assert gate.main([SHA, "--out", str(out), *full]) == 0
    assert out.read_text().startswith("# Release gate: PASS")
    assert gate.main([SHA, "--out", str(out), *full[:-2]]) == 1
    assert out.read_text().startswith("# Release gate: PARTIAL")


def test_gh_is_called_per_use_with_no_token_stored(monkeypatch):
    seen = []

    def fake(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout='{"id":1,"name":"a","status":"completed","conclusion":"success"}\n', stderr="")

    assert gate.gh_check_runs(SHA, run=fake)[0]["name"] == "a"
    assert seen[0][:3] == ["gh", "api", "--paginate"] and "token" not in " ".join(seen[0]).lower()
    assert gate.gh_check_runs(SHA, run=lambda c, **k: subprocess.CompletedProcess(c, 1, stdout="", stderr="x")) is None


def test_a_missing_engine_is_not_a_pass(tmp_path):
    folder = tmp_path / "chromium-only"
    folder.mkdir()
    for flow, _ in catalog.FLOWS:
        for size in catalog.SIZES:
            (folder / f"{flow}-{size}-chromium.json").write_text(
                json.dumps({"engine": "chromium", "flow": flow, "size": size, "status": "pass"}))
    r = gate.browser_row(folder, catalog.FLOWS, catalog.SIZES)
    assert r["status"] != gate.PASS and "webkit" in r["detail"]


def test_required_jobs_are_read_from_the_commit_not_the_checkout(monkeypatch):
    calls = []

    def fake(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=CI, stderr="")

    monkeypatch.setattr(gate.subprocess, "run", fake)
    assert gate.ci_yml_at(SHA) == CI
    assert calls[0][:2] == ["git", "show"] and calls[0][2] == f"{SHA}:.github/workflows/ci.yml"


def test_the_metrics_row_names_the_image_digest(tmp_path):
    r = gate.gate_metrics_row(metrics(tmp_path, image_digest="sha256:abc123def4567890"))
    assert "abc123def456" in r["detail"]


def test_stale_input_files_are_named(tmp_path):
    old = tmp_path / "old.json"
    old.write_text("{}")
    import os
    os.utime(old, (1000, 1000))
    fresh = tmp_path / "fresh.json"
    fresh.write_text("{}")
    assert gate.stale_inputs({"gate metrics": old, "audit": fresh, "none": None}, 2000) == ["gate metrics"]


def test_a_workflow_with_no_parseable_jobs_is_not_run():
    text, verdict = gate.build(SHA, "name: x\njobs: {}\n", [], catalog.FLOWS, catalog.SIZES)
    assert "| CI |" in text and "NOT RUN" in text
    assert verdict != "PASS"


def test_a_clean_trivy_report_without_results_passes(tmp_path):
    p = write(tmp_path, "t.json", {"SchemaVersion": 2, "ArtifactName": "img", "ArtifactType": "container_image"})
    r = gate.image_row(p)
    assert r["status"] == gate.PASS and "0 fixable" in r["detail"]
    assert gate.image_row(write(tmp_path, "t3.json", {"foo": 1}))["status"] == gate.FAIL


def test_skipped_or_empty_pip_audit_is_not_a_pass(tmp_path):
    skipped = write(tmp_path, "s.json", {"dependencies": [
        {"name": "a", "version": "1", "vulns": []}, {"name": "b", "skip_reason": "not on the index"}]})
    assert gate.dependency_row(skipped)["status"] != gate.PASS
    assert gate.dependency_row(write(tmp_path, "e.json", {"dependencies": []}))["status"] != gate.PASS
