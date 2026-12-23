"""Fixture builder pieces that need no FFmpeg: key stability, manifest schema, the invented subtitles and colours."""
from __future__ import annotations

import itertools

import pytest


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


# ---- the optional readers' fixtures: cache key, facts and checks ------------------------------------------------------------

def test_the_key_changes_with_every_file_the_fixtures_are_built_from(fixtures, tmp_path):
    gens = tmp_path / "generators"
    gens.mkdir()
    (gens / "a53.py").write_text("one", encoding="utf-8")
    (gens / "pgs.py").write_text("two", encoding="utf-8")
    base = fixtures.cache_key("s", "ffmpeg 7.1", fixtures.key_extra(None, gens))
    assert base == fixtures.cache_key("s", "ffmpeg 7.1", fixtures.key_extra(None, gens))
    (gens / "pgs.py").write_text("two, changed", encoding="utf-8")
    assert fixtures.cache_key("s", "ffmpeg 7.1", fixtures.key_extra(None, gens)) != base
    (gens / "pgs.py").write_text("two", encoding="utf-8")
    (gens / "extra.py").write_text("a new generator", encoding="utf-8")
    assert fixtures.cache_key("s", "ffmpeg 7.1", fixtures.key_extra(None, gens)) != base


def test_the_key_says_whether_a_recording_was_given_and_which(fixtures, tmp_path):
    none = fixtures.key_extra(None)
    one, two = tmp_path / "one.wav", tmp_path / "two.wav"
    one.write_bytes(b"voice")
    two.write_bytes(b"another voice")
    keys = {fixtures.cache_key("s", "v", extra) for extra in (none, fixtures.key_extra(one), fixtures.key_extra(two))}
    assert len(keys) == 3
    assert fixtures.key_extra(one) == fixtures.key_extra(one)
    assert fixtures.cache_key("s", "v") == fixtures.cache_key("s", "v", "")          # no extra: the key is what it was


def test_the_real_generators_are_part_of_the_key(fixtures):
    names = {p.name for p in fixtures.GENERATORS.glob("*.py")}
    assert {"a53.py", "pgs.py"} <= names
    extra = fixtures.key_extra(None)
    assert "a53.py:" in extra and "pgs.py:" in extra and extra.endswith("speech:none")


def test_the_key_command_takes_the_recording(fixtures, tmp_path, monkeypatch, capsys):
    wav = tmp_path / "jfk.wav"
    wav.write_bytes(b"voice")
    monkeypatch.setattr(fixtures, "ffmpeg_version_line", lambda: "ffmpeg version 7.1")
    keys = []
    for argv in (["--key"], ["--key", "--speech-sample", str(wav)]):
        monkeypatch.setattr("sys.argv", ["build_ci_fixtures.py", *argv])
        assert fixtures.main() == 0
        keys.append(capsys.readouterr().out.strip())
    assert keys[0] != keys[1] and all(len(k) == 16 for k in keys)
    monkeypatch.setattr("sys.argv", ["build_ci_fixtures.py", "--key", "--speech-sample", str(tmp_path / "missing.wav")])
    with pytest.raises(SystemExit):
        fixtures.main()


def test_each_reader_fixture_holds_the_word_the_gate_searches_for(fixtures):
    assert set(fixtures.READER_FACTS) == set(fixtures.READER_TAGS) == {fixtures.PICTURES, fixtures.CAPTIONS, fixtures.SPEECH}
    english = " ".join(t for _, _, t in fixtures.PICTURE_CUES).lower()
    other = " ".join(t for _, _, t in fixtures.OTHER_TRACK_CUES).lower()
    facts = fixtures.READER_FACTS[fixtures.PICTURES]
    assert facts["word"] in english and facts["other_word"] in other and facts["other_word"] not in english
    assert fixtures.READER_FACTS[fixtures.CAPTIONS]["word"] in " ".join(fixtures.CAPTION_LINES).lower()
    assert {f["lane"] for f in fixtures.READER_FACTS.values()} == {"ocr", "captions", "speech"}
    assert all("reader" in tags for tags in fixtures.READER_TAGS.values())       # the first seed leaves these out


def test_the_picture_and_caption_fixtures_are_about_a_minute_and_the_cues_fit_in_it(fixtures):
    assert 30 <= fixtures.READER_SECONDS <= 90
    assert all(end <= fixtures.READER_SECONDS * 1000 for _, end, _ in [*fixtures.PICTURE_CUES, *fixtures.OTHER_TRACK_CUES])
    assert len(fixtures.CAPTION_LINES) * 10 <= fixtures.READER_SECONDS             # a line every ten seconds


def _verifiable(fx, *extra):
    base = good_file
    files = [{**base("uhd_hdr10.mkv"), "width": 3840, "height": 2160, "codec": "hevc", "pix_fmt": "yuv420p10le",
              "color_transfer": "smpte2084", "color_primaries": "bt2020"},
             {**base("uhd_hlg.mkv"), "width": 3840, "height": 2160, "codec": "hevc", "pix_fmt": "yuv420p10le",
              "color_transfer": "arib-std-b67", "color_primaries": "bt2020"},
             {**base("interlaced_mpeg2.ts"), "field_order": "tt", "codec": "mpeg2video"},
             {**base("anamorphic.mkv"), "sar": "32:27"},
             {**base("subs_ass_srt.mkv"), "subtitles": [{}, {}]},
             {**base("long_letterbox.mkv"), "duration": fx.LONG_SECONDS}]
    return files + list(extra)


def reader_files(fx, **change):
    pgs = {"codec": "hdmv_pgs_subtitle"}
    pictures = {**good_file(fx.PICTURES), "subtitles": [{**pgs, "language": "eng", "index": 1}, {**pgs, "language": "jpn", "index": 2}]}
    captions = {**good_file(fx.CAPTIONS), "codec": "mpeg2video"}
    speech = {**good_file(fx.SPEECH), "audio": [{"index": 1, "language": "eng"}]}
    return [{**pictures, **change.get("pictures", {})}, {**captions, **change.get("captions", {})},
            {**speech, **change.get("speech", {})}]


def test_verify_accepts_the_reader_fixtures_as_built(fixtures):
    assert fixtures.verify(_verifiable(fixtures, *reader_files(fixtures))) == []
    assert fixtures.verify(_verifiable(fixtures, *reader_files(fixtures)[:2])) == []          # no recording: no speech file


def test_verify_rejects_a_picture_file_without_its_other_language_track(fixtures):
    one = [{"codec": "hdmv_pgs_subtitle", "language": "eng", "index": 1}]
    bad = fixtures.verify(_verifiable(fixtures, *reader_files(fixtures, pictures={"subtitles": one})))
    assert bad and fixtures.PICTURES in bad[0]
    swapped = [{"codec": "hdmv_pgs_subtitle", "language": "jpn", "index": 1}, {"codec": "hdmv_pgs_subtitle", "language": "eng", "index": 2}]
    assert fixtures.verify(_verifiable(fixtures, *reader_files(fixtures, pictures={"subtitles": swapped})))


def test_verify_rejects_a_speech_file_with_the_wrong_audio_or_a_subtitle_track(fixtures):
    assert fixtures.verify(_verifiable(fixtures, *reader_files(fixtures, speech={"audio": [{"index": 1, "language": "fra"}]})))
    assert fixtures.verify(_verifiable(fixtures, *reader_files(fixtures, speech={"audio": []})))
    assert fixtures.verify(_verifiable(fixtures, *reader_files(fixtures, speech={"subtitles": [{"codec": "subrip"}]})))
