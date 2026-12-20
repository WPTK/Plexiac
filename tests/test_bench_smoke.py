"""Keeps bench/search_bench.py alive: a tiny synthetic run, start to finish."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_synthetic_benchmark_runs(tmp_path):
    out = tmp_path / "result.json"
    done = subprocess.run([sys.executable, str(ROOT / "bench" / "search_bench.py"), "--synthetic", "40",
                           "--data-dir", str(tmp_path / "data"), "--json", str(out)],
                          capture_output=True, text=True, cwd=ROOT, env={**__import__("os").environ, "PYTHONPATH": str(ROOT / "src")},
                          timeout=300)
    assert done.returncode == 0, done.stderr
    result = json.loads(out.read_text())
    assert result["build"]["items"] == 40
    classes = result["query"]["classes"]
    assert {"word_common", "phrase_across_cues", "typo", "prefix"} <= set(classes)
    assert all("locate" in c["stages"] for c in classes.values())
    assert "| word_common |" in done.stdout
