from __future__ import annotations

import pysubs2
import pytest

from plexiac.subtitles import parse as parse_module
from plexiac.subtitles.parse import parse

SRT = """1
00:00:01,000 --> 00:00:03,000
<i>Hello</i> there.

2
00:00:04,000 --> 00:00:06,000
Second line
wraps here.
"""


def texts(cues):
    return [c.text for c in cues]


def test_srt_basic():
    cues = parse(SRT.encode())
    assert [(c.seq, c.start_ms, c.end_ms, c.text) for c in cues] == [
        (0, 1000, 3000, "Hello there."), (1, 4000, 6000, "Second line wraps here.")]


def test_ass_styles_tags_drawings_comments():
    ass = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\an8\\i1}Hello{\\i0}\\Nworld
Comment: 0,0:00:02.00,0:00:03.00,Default,,0,0,0,,translator note
Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,{\\p1}m 0 0 l 100 0 100 100{\\p0}
Dialogue: 0,0:00:05.00,0:00:06.00,Default,,0,0,0,,Back{\\p1}m 0 0 l 5 5{\\p0} again
"""
    assert texts(parse(ass.encode(), "ass")) == ["Hello world", "Back again"]


def test_webvtt_voice_tags_and_cue_settings():
    vtt = """WEBVTT

NOTE a comment

1
00:00:01.000 --> 00:00:03.000 align:start position:10%
<v Alex>Hello <c.loud>there</c>.</v>

00:00:04.000 --> 00:00:05.000
Second &amp; last
"""
    cues = parse(vtt.encode(), "webvtt")
    assert texts(cues) == ["Hello there.", "Second & last"]
    assert cues[0].start_ms == 1000


def test_utf16_with_bom():
    data = SRT.replace("Hello", "Héllo").encode("utf-16")
    assert data.startswith(b"\xff\xfe")
    assert parse(data)[0].text == "Héllo there."


def test_cp1252_curly_quotes():
    body = "1\n00:00:01,000 --> 00:00:03,000\nShe said “don’t go” and left the old café quietly.\n"
    cues = parse(body.encode("cp1252"))
    assert cues[0].text == "She said \"don't go\" and left the old café quietly."


def test_overlapping_and_unsorted_cues():
    srt = """1
00:00:10,000 --> 00:00:12,000
Late

2
00:00:01,000 --> 00:00:05,000
First

3
00:00:03,000 --> 00:00:06,000
Second
"""
    cues = parse(srt.encode())
    assert texts(cues) == ["First", "Second", "Late"]
    assert [c.seq for c in cues] == [0, 1, 2]
    assert cues[0].end_ms == 3000      # trimmed to where the next starts
    assert cues[1].end_ms == 6000


def test_nested_cue_keeps_outer_end():
    srt = "1\n00:00:00,000 --> 00:00:10,000\nLong\n\n2\n00:00:03,000 --> 00:00:04,000\nShort\n"
    assert parse(srt.encode())[0].end_ms == 10000


def test_negative_times_clamped(monkeypatch):
    subs = pysubs2.SSAFile()
    subs.append(pysubs2.SSAEvent(start=-500, end=-100, text="Early"))
    monkeypatch.setattr(parse_module, "_load", lambda text, hint, fps: subs)
    cues = parse(b"x")
    assert (cues[0].start_ms, cues[0].end_ms) == (0, 0)


def test_duplicate_consecutive_lines_merge():
    srt = """1
00:00:01,000 --> 00:00:02,000
Same

2
00:00:02,000 --> 00:00:03,000
Same

3
00:00:20,000 --> 00:00:21,000
Same
"""
    cues = parse(srt.encode())
    assert [(c.start_ms, c.end_ms) for c in cues] == [(1000, 3000), (20000, 21000)]


def test_empty_cues_and_empty_input():
    srt = "1\n00:00:01,000 --> 00:00:02,000\n{\\an8}\n\n2\n00:00:03,000 --> 00:00:04,000\nReal\n"
    assert texts(parse(srt.encode())) == ["Real"]
    assert parse(b"") == []
    assert parse(b"   \n") == []


def test_unrecognised_format_raises():
    with pytest.raises(ValueError, match="unrecognised"):
        parse(b"this is not a subtitle file at all")


def test_hint_mismatch_falls_back_to_detection():
    assert texts(parse(SRT.encode(), "ass"))[0] == "Hello there."


@pytest.mark.parametrize(("raw", "kept"), [
    ("[door slams] Get out!", "Get out!"),
    ("(SIGHS)", None),
    ("(sighs) Fine.", "Fine."),
    ("MAN: Hello", "Hello"),
    ("MAN: Hello\nWOMAN: Hi", "Hello Hi"),
    ("♪ la la la ♪", None),
    ("Hello\n♪ la la ♪", "Hello"),
    ("- [laughs]\n- Right.", "- Right."),
    ("[door\nslams]\nWait.", "Wait."),
    ("Meet me at 5: bring it.", "Meet me at 5: bring it."),
])
def test_strip_sdh(raw, kept):
    srt = f"1\n00:00:01,000 --> 00:00:03,000\n{raw}\n"
    cues = parse(srt.encode(), strip_sdh=True)
    assert texts(cues) == ([kept] if kept else [])


def test_sdh_kept_by_default():
    srt = "1\n00:00:01,000 --> 00:00:03,000\n[door slams]\n"
    assert texts(parse(srt.encode())) == ["[door slams]"]
