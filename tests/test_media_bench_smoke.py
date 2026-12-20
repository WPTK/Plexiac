"""The media benchmark runs end to end on generated sources and prints no paths."""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]

BENCH = Path(__file__).resolve().parent.parent / "bench" / "media_bench.py"


def load_bench():
    spec = importlib.util.spec_from_file_location("media_bench", BENCH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["media_bench"] = module
    spec.loader.exec_module(module)
    return module


def test_lavfi_run_reports_every_measurement_and_leaks_nothing(tmp_path, capsys) -> None:
    bench = load_bench()
    out = tmp_path / "result.json"
    assert bench.main(["--lavfi", "--lavfi-seconds", "12", "--json", str(out)]) == 0
    text = capsys.readouterr().out
    data = json.loads(out.read_text(encoding="utf-8"))

    assert len(data["items"]) == 3
    kinds = {bench.group_label(item["label"]) for item in data["items"]}
    assert kinds == {"h264 / SDR / progressive", "mpeg2video / SDR / interlaced", "h264 / HDR10 / progressive"}
    for item in data["items"]:
        ms = item["ms"]
        assert not ms.get("errors"), ms.get("errors")
        for key in ("probe_ms", "preview_ms", "strip_ms", "clip_mp4_ms", "clip_webp_ms", "clip_gif_ms", "gif_longest_ms"):
            assert ms[key] is not None and ms[key] >= 0, key
        assert len(ms["still_cold_ms"]) == 3 and len(ms["still_cached_ms"]) == 3
        # No cached-versus-cold timing comparison here: on small sources it is noise. That a second identical
        # request runs FFmpeg zero times is proven in test_media_frames; latency budgets live in the container gate.
        assert item["gif_peak_ffmpeg_mb"] > 0
        assert set(item["bytes"]) == {"mp4", "webp", "gif", "gif_longest"}
    assert "| group |" in text and "gif peak MB" in text
    assert "plexiac-bench" not in text and ".mkv" not in text and str(tmp_path) not in text
    assert "plexiac-bench" not in out.read_text(encoding="utf-8")
