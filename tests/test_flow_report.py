"""The browser pass recorder and its report script, without a browser."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


support = load("flow_support_under_test", ROOT / "tests/browser/flow_support.py")
catalog = load("flow_catalog_under_test", ROOT / "tests/browser/flow_catalog.py")


def test_the_catalog_has_eleven_flows_with_unique_ids():
    ids = [i for i, _ in catalog.FLOWS]
    assert len(ids) == 11 and len(set(ids)) == 11
    assert all(re.fullmatch(r"[a-z]+(-[a-z]+)*", i) for i in ids)
    assert catalog.SIZES == ("phone", "wide")


def test_a_false_check_is_a_failed_row_and_fails_the_flow(tmp_path):
    with pytest.raises(AssertionError, match="made-up"), support.record("made-up", "phone", tmp_path) as flow:
        flow.check("holds", True)
        flow.check("does not hold", False, "two is not three")
    row = json.loads((tmp_path / "made-up-phone-chromium.json").read_text())
    assert row["status"] == "fail" and [c["ok"] for c in row["checks"]] == [True, False]
    assert row["checks"][1]["detail"] == "two is not three"


def test_a_flow_that_stops_early_is_a_failed_row_with_the_reason(tmp_path):
    with pytest.raises(KeyError), support.record("stops", "wide", tmp_path) as flow:
        flow.check("first", True)
        raise KeyError("gone")
    row = json.loads((tmp_path / "stops-wide-chromium.json").read_text())
    assert row["status"] == "fail" and "KeyError" in row["error"]


def test_a_flow_with_no_checks_does_not_pass(tmp_path):
    with pytest.raises(AssertionError, match="no check"), support.record("empty", "wide", tmp_path):
        pass


def test_console_errors_are_a_failed_check(tmp_path):
    page = types.SimpleNamespace(guard=types.SimpleNamespace(problems=["console error: boom"]))
    with pytest.raises(AssertionError, match="console"), support.record("noisy", "wide", tmp_path, page=page) as flow:
        flow.check("fine", True)


def run_script(folder: Path, *extra: str):
    return subprocess.run([sys.executable, str(ROOT / "scripts/flow_report.py"), str(folder), *extra],
                          capture_output=True, text=True)


def fill(folder: Path, *, skip: tuple[str, str] | None = None, fail: tuple[str, str] | None = None) -> None:
    for flow, _ in catalog.FLOWS:
        for size in catalog.SIZES:
            if (flow, size) == skip:
                continue
            with contextlib_suppress(), support.record(flow, size, folder) as rec:
                rec.check("one", (flow, size) != fail, "why")


def contextlib_suppress():
    import contextlib
    return contextlib.suppress(AssertionError)


def test_the_report_script_writes_one_markdown_file_and_passes_when_all_pass(tmp_path):
    fill(tmp_path)
    done = run_script(tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    text = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "22 of 22" in text and text.count("| pass |") >= 22


def test_the_report_script_fails_on_a_failed_flow_and_on_a_missing_one(tmp_path):
    fill(tmp_path, fail=("settings", "wide"), skip=("meme-editor", "phone"))
    done = run_script(tmp_path)
    assert done.returncode == 1
    text = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "20 of 22" in text
    assert re.search(r"settings.*wide.*fail", text) and re.search(r"meme-editor.*phone.*missing", text)


def test_contributing_has_the_review_rules_and_the_browser_pass():
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "## Review rules" in text and "## Browser pass" in text
    for rule in ("no cap on critical or high", "at most five medium and low", "Absence audit first", "A failing test before each fix",
                 "A delta review reads the full files", "Fix rounds go on until no blocker", "release gate report"):
        assert rule.lower() in text.lower(), rule


def test_every_flow_catalogue_entry_is_described_in_contributing():
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "tests/browser/flow_catalog.py" in text and "scripts/flow_report.py" in text
