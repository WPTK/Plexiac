"""Fixture builder pieces that need no FFmpeg: key stability, manifest schema, the invented subtitles and colours."""
from __future__ import annotations

import itertools


def good_file(name="a.mkv"):
    return {"name": name, "tags": ["x"], "duration": 1.0, "width": 2, "height": 2, "codec": "h264", "pix_fmt": "yuv420p",
            "frame_rate": 24.0, "field_order": "progressive", "sar": "1:1", "color_transfer": None, "color_primaries": None,
            "subtitles": [], "bytes": 10}


def test_cache_key_is_stable_and_sensitive(fixtures):
    k = fixtures.cache_key("script", "ffmpeg version 7.1.6")
    assert k == fixtures.cache_key("script", "ffmpeg version 7.1.6\n")
    assert len(k) == 16 and int(k, 16) >= 0
    assert k != fixtures.cache_key("script2", "ffmpeg version 7.1.6")
    assert k != fixtures.cache_key("script", "ffmpeg version 7.1.7")


def test_manifest_validation(fixtures):
    ok = {"key": "k", "ffmpeg": "v", "files": [good_file()]}
    assert fixtures.validate_manifest(ok) == []
    assert fixtures.validate_manifest({"ffmpeg": "v", "files": [good_file()]}) == ["key missing"]
    bad = dict(good_file())
    del bad["field_order"]
    assert fixtures.validate_manifest({"key": "k", "ffmpeg": "v", "files": [bad]}) == ["a.mkv: field_order missing"]
    assert "files missing" in fixtures.validate_manifest({"key": "k", "ffmpeg": "v", "files": []})


def test_every_fixture_has_a_command_and_tags(fixtures, tmp_path):
    cmds = fixtures.commands(tmp_path, tmp_path / "s.srt", tmp_path / "s.ass")
    assert set(cmds) == set(fixtures.TAGS)
    assert all(fixtures.TAGS[n] for n in cmds)
    assert all(c[0] == "ffmpeg" and "drawtext" not in " ".join(c) for c in cmds.values())      # no fonts are installed
    hdr = " ".join(cmds["uhd_hdr10.mkv"])
    assert "setparams=color_primaries=bt2020:color_trc=smpte2084" in hdr and "master-display" in hdr
    assert "color_trc=arib-std-b67" in " ".join(cmds["uhd_hlg.mkv"])


def test_the_small_job_fixture_is_1080p_h264(fixtures, tmp_path):
    cmd = " ".join(fixtures.commands(tmp_path, tmp_path / "s.srt", tmp_path / "s.ass")["hd_sdr.mkv"])
    assert "s=1920x1080" in cmd and "libx264" in cmd and "format=yuv420p" in cmd and "-an" in cmd


def test_palettes_are_distinct_and_in_range(fixtures):
    for n in (7, 12):
        pal = fixtures.palette(n)
        assert len(set(pal)) == n and all(0 <= c <= 255 for p in pal for c in p)
    scenes = fixtures.long_scenes()
    assert scenes[0]["start"] == 0 and scenes[-1]["end"] == fixtures.LONG_SECONDS
    assert all(a["end"] == b["start"] for a, b in itertools.pairwise(scenes))
    assert len(fixtures.second_colours()) == fixtures.SUB_SECONDS


def test_subtitles_name_their_second(fixtures):
    lines = fixtures.sub_lines()
    assert len(lines) == fixtures.SUB_SECONDS and len({t for _, t in lines}) == len(lines)
    srt = fixtures.srt_text()
    assert "00:00:07,000 --> 00:00:07,900\nThe marker is at second seven exactly." in srt
    ass = fixtures.ass_text()
    assert "Dialogue: 0,0:00:03.00,0:00:03.90,Default,,0,0,0,,Ass line three" in ass


def test_variable_frame_rate_detector(fixtures):
    assert fixtures.distinct_gaps([0, 1, 2, 3]) == 1
    assert fixtures.distinct_gaps([0, 1, 3, 4]) == 2
    assert fixtures.distinct_gaps([3, 0, 1, 4]) == 2          # order does not matter
