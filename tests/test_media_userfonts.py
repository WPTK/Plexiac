"""The owner's font folder: order, safety limits, rescan, wrapping and the missing-characters report.

The stand-in font is generated here with the standard library (a solid square for each listed character and a hollow
box for everything else), so no font file and no licence is added. It proves the folder and fallback logic, not how
real Chinese, Japanese or Korean glyphs look; that is checked by hand with a real font.
"""
from __future__ import annotations

import contextlib
import logging
import os
import struct
from pathlib import Path

import pytest
from PIL import Image

from plexiac.media import caption, userfonts
from plexiac.models import CaptionBox, CaptionStyle

STYLE = CaptionStyle()
SIZE = (640, 360)
CJK = "中文字幕测试"


def make_font(chars: str) -> bytes:
    """A TrueType font whose glyphs for `chars` are solid squares; every other character is the hollow notdef box."""
    def glyph(contours: list[list[tuple[int, int]]]) -> bytes:
        pts = [p for c in contours for p in c]
        ends, n = [], 0
        for c in contours:
            n += len(c)
            ends.append(n - 1)
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        out = struct.pack(">hhhhh", len(contours), min(xs), min(ys), max(xs), max(ys))
        out += b"".join(struct.pack(">H", e) for e in ends) + struct.pack(">H", 0) + bytes([1]) * len(pts)
        px = py = 0
        for x, _y in pts:
            out += struct.pack(">h", x - px)
            px = x
        for _x, y in pts:
            out += struct.pack(">h", y - py)
            py = y
        return out + b"\0" * (-len(out) % 4)

    square = [(100, 0), (100, 700), (600, 700), (600, 0)]
    notdef = [square, [(150, 50), (550, 50), (550, 650), (150, 650)]]
    codes = sorted(ord(c) for c in set(chars))
    glyphs = [glyph(notdef)] + [glyph([square])] * len(codes)
    glyf, loca = b"", []
    for g in glyphs:
        loca.append(len(glyf) // 2)
        glyf += g
    loca.append(len(glyf) // 2)
    segs = [(c, c, 1 + i - c) for i, c in enumerate(codes)] + [(0xFFFF, 0xFFFF, 1)]
    n = len(segs)
    cmap4 = struct.pack(">HHHHHHH", 4, 16 + 8 * n, 0, 2 * n, 0, 0, 0)
    cmap4 += b"".join(struct.pack(">H", e) for _, e, _ in segs) + b"\0\0"
    cmap4 += b"".join(struct.pack(">H", s) for s, _, _ in segs)
    cmap4 += b"".join(struct.pack(">H", d & 0xFFFF) for _, _, d in segs)
    cmap4 += b"\0\0" * n
    cmap = struct.pack(">HHHHL", 0, 1, 3, 1, 12) + cmap4
    num = len(glyphs)
    tables = {
        b"cmap": cmap,
        b"glyf": glyf,
        b"head": struct.pack(">LLLLHHqqhhhhHHhhh", 0x00010000, 0x00010000, 0, 0x5F0F3CF5, 0, 1000, 0, 0,
                             0, 0, 700, 700, 0, 8, 2, 0, 0),
        b"hhea": struct.pack(">LhhhHhhhhhhhhhhhH", 0x00010000, 800, -200, 0, 700, 0, 0, 700, 1, 0, 0, 0, 0, 0, 0, 0, num),
        b"hmtx": struct.pack(">Hh", 700, 0) * num,
        b"loca": b"".join(struct.pack(">H", v) for v in loca),
        b"maxp": struct.pack(">LHHHHHHHHHHHHHH", 0x00010000, num, 8, 2, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0),
    }
    count = len(tables)
    out = struct.pack(">LHHHH", 0x00010000, count, 64, 2, count * 16 - 64)   # 7 tables
    offset = 12 + 16 * count
    body = b""
    for tag in sorted(tables):
        data = tables[tag]
        out += tag + struct.pack(">LLL", 0, offset + len(body), len(data))
        body += data + b"\0" * (-len(data) % 4)
    return out + body


@pytest.fixture
def data_dir(tmp_path: Path):
    userfonts.set_data_dir(tmp_path)
    yield tmp_path
    userfonts.set_data_dir(None)
    caption._refresh()


def put(data_dir: Path, name: str, chars: str = CJK) -> Path:
    folder = data_dir / "fonts"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(make_font(chars))
    return path


def touch_folder(data_dir: Path, step: int = 5) -> None:
    """Move the folder's modification time so a rescan is certain even on a coarse file system clock."""
    stat = (data_dir / "fonts").stat()
    os.utime(data_dir / "fonts", ns=(stat.st_atime_ns, stat.st_mtime_ns + step * 10**9))


def layer(text: str) -> Image.Image:
    return caption.caption_layer(SIZE, [CaptionBox(text)], STYLE)


def boxes_layer(count: int) -> Image.Image:
    return layer("￿" * count)


def test_the_stand_in_font_loads_and_draws_its_squares(data_dir: Path) -> None:
    put(data_dir, "a.ttf")
    assert userfonts.faces()[1] == ["user:a.ttf"]
    assert caption._has_glyph("user:a.ttf", "中") and not caption._has_glyph("user:a.ttf", "x")


def test_a_character_no_bundled_font_has_is_drawn_from_the_owner_folder(data_dir: Path) -> None:
    assert layer(CJK).tobytes() == boxes_layer(len(CJK)).tobytes(), "precondition: bundled fonts draw boxes"
    put(data_dir, "a.ttf")
    assert layer(CJK).tobytes() != boxes_layer(len(CJK)).tobytes()


def test_owner_fonts_come_after_the_bundled_ones_and_in_file_name_order(data_dir: Path) -> None:
    put(data_dir, "b.ttf", "中")
    put(data_dir, "a.otf", "中字")
    caption._refresh()
    chain = caption._chain("anton")
    assert chain[:5] == ["anton", "noto", "noto-arabic", "noto-hebrew", "noto-emoji"]
    assert chain[5:] == ["user:a.otf", "user:b.ttf"]
    assert caption._runs("中字", "anton", 40)[0][1] == "中字"      # the first face that has both


def test_owner_folder_ignores_links_subfolders_other_names_oversize_and_broken_files(
        data_dir: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    put(data_dir, "good.ttf")
    folder = data_dir / "fonts"
    (folder / "notes.txt").write_text("x")
    (folder / "broken.ttf").write_bytes(b"not a font")
    (folder / "sub.ttf").mkdir()
    (folder / "sub").mkdir()
    (folder / "sub" / "inner.ttf").write_bytes(make_font("中"))
    outside = data_dir / "elsewhere.ttf"
    outside.write_bytes(make_font("中"))
    with contextlib.suppress(OSError):                           # no symlink right on some machines
        (folder / "link.ttf").symlink_to(outside)
    put(data_dir, "small.ttf", "")
    monkeypatch.setattr(userfonts, "MAX_BYTES", len(make_font("")) + 1)
    with caplog.at_level(logging.WARNING, logger="plexiac.fonts"):
        names = userfonts.faces()[1]
    assert names == ["user:small.ttf"]
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert "broken.ttf" in log and "good.ttf" in log
    assert str(data_dir) not in log, "a log line named a path"


def test_at_most_eight_fonts_are_loaded(data_dir: Path) -> None:
    for i in range(10):
        put(data_dir, f"f{i}.ttf", "中")
    assert userfonts.faces()[1] == [f"user:f{i}.ttf" for i in range(8)]


def test_a_linked_fonts_folder_is_not_followed(data_dir: Path) -> None:
    real = data_dir / "real"
    real.mkdir()
    (real / "a.ttf").write_bytes(make_font("中"))
    try:
        (data_dir / "fonts").symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("this machine will not make a directory link")
    assert userfonts.faces()[1] == []


def test_the_folder_is_read_again_only_when_it_changes(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    put(data_dir, "a.ttf")
    first = userfonts.faces()
    scans = []
    real = userfonts._scan
    monkeypatch.setattr(userfonts, "_scan", lambda folder: scans.append(1) or real(folder))
    assert userfonts.faces() == first and userfonts.faces() == first and scans == []
    put(data_dir, "b.ttf")
    touch_folder(data_dir)
    generation, names = userfonts.faces()
    assert names == ["user:a.ttf", "user:b.ttf"] and generation != first[0] and scans == [1]


def test_a_font_removed_from_the_folder_stops_being_used(data_dir: Path) -> None:
    path = put(data_dir, "a.ttf")
    assert layer(CJK).tobytes() != boxes_layer(len(CJK)).tobytes()
    path.unlink()
    touch_folder(data_dir)
    assert layer(CJK).tobytes() == boxes_layer(len(CJK)).tobytes()


def test_a_missing_folder_means_no_owner_fonts(data_dir: Path) -> None:
    assert userfonts.faces()[1] == []
    userfonts.set_data_dir(None)
    assert userfonts.faces()[1] == []


def test_a_chinese_line_wraps_by_character_and_keeps_a_readable_size(data_dir: Path) -> None:
    put(data_dir, "a.ttf")
    text = CJK * 7
    caption._refresh()
    start = round(SIZE[1] * caption.BASE_SIZE)
    size, _stroke, _h, lines, _widths = caption._layout(
        text, "anton", start, SIZE[0] * STYLE.max_width, SIZE[1] * caption.MAX_BLOCK, STYLE.stroke_ratio, False)
    assert len(lines) > 1 and "".join(lines) == text
    assert size > caption.MIN_SIZE * 2


def test_wrapping_still_prefers_spaces_and_keeps_punctuation_with_the_character_before() -> None:
    assert caption._pieces("ab cd") == [("", "ab"), (" ", "cd")]
    assert caption._pieces("你好，世界。") == [("", "你"), ("", "好，"), ("", "世"), ("", "界。")]
    assert caption._pieces("a 中b") == [("", "a"), (" ", "中"), ("", "b")]


def test_missing_characters_are_reported_and_a_font_in_the_folder_clears_them(data_dir: Path) -> None:
    assert caption.missing("Ж 漢 ok", STYLE) == "漢"
    assert caption.missing("Ж ok", STYLE) == ""
    assert caption.missing("漢漢字", STYLE) == "漢字"
    put(data_dir, "a.ttf", "漢")
    assert caption.missing("Ж 漢 ok", STYLE) == ""


def test_missing_ignores_spaces_controls_joiners_and_variation_selectors() -> None:
    assert caption.missing(" \n\t‍️​", STYLE) == ""


def test_missing_reports_at_most_twenty_characters() -> None:
    assert len(caption.missing("".join(chr(0x4E00 + i) for i in range(40)), STYLE)) == 20


def drawn_lines(text: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The text of each drawn line, read from what the public layer function asks Pillow to draw."""
    from PIL import ImageDraw
    rows: dict[float, str] = {}
    real = ImageDraw.ImageDraw.text

    def spy(self, xy, text, *args, **kwargs):
        if "stroke_width" in kwargs:                    # the caption's own draw call, not a glyph probe
            rows[xy[1]] = rows.get(xy[1], "") + text
        return real(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", spy)
    caption.caption_layer((320, 360), [CaptionBox(text)], CaptionStyle(uppercase=False))
    return [rows[y] for y in sorted(rows)]


@pytest.mark.parametrize("unit", [
    "\U0001F468\u200d\U0001F469\u200d\U0001F467",      # family: man, woman, girl joined with ZWJ
    "\u231a\ufe0f",                                    # watch followed by a variation selector
    "\u4e2d\u0301",                                    # a wide letter with a combining mark
    "\u4e2d\u0301\u0302",                              # two marks
], ids=["zwj-family", "variation-selector", "combining-mark", "two-marks"])
def test_a_wrapped_line_never_splits_a_joined_character_sequence(unit: str, monkeypatch: pytest.MonkeyPatch) -> None:
    lines = drawn_lines(unit * 40, monkeypatch)
    assert len(lines) > 1, "the text was meant to wrap"
    assert "".join(lines) == unit * 40
    for line in lines:
        assert line.startswith(unit) and line.endswith(unit), ascii(line)
        assert line.count(unit) * len(unit) == len(line), ascii(line)


def test_pieces_keep_a_joiner_with_both_neighbours() -> None:
    family = "\U0001F468\u200d\U0001F469"
    assert caption._pieces(family + "\U0001F467") == [("", family), ("", "\U0001F467")]


def test_pieces_keep_a_mark_or_selector_with_the_character_before() -> None:
    assert caption._pieces("\u4e2d\u0301\u4e2d") == [("", "\u4e2d\u0301"), ("", "\u4e2d")]
    assert caption._pieces("\u231a\ufe0f\u4e2d") == [("", "\u231a\ufe0f"), ("", "\u4e2d")]


def test_pieces_keep_a_skin_tone_with_the_emoji_before() -> None:
    wave = "\U0001F44B\U0001F3FD"                              # a waving hand and its skin tone: one picture
    assert caption._pieces(wave + wave) == [("", wave), ("", wave)]


def test_a_font_removed_while_a_render_is_under_way_falls_back_to_the_built_in_fonts(
        data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = put(data_dir, "a.ttf")
    caption._refresh()                         # this render saw the font in the folder ...
    path.unlink()
    touch_folder(data_dir)
    userfonts.faces()                          # ... and another render read the folder again before this one drew
    monkeypatch.setattr(caption, "_refresh", lambda: None)
    assert layer(CJK).tobytes() == boxes_layer(len(CJK)).tobytes()
    assert caption.missing(CJK, STYLE) == "".join(dict.fromkeys(CJK))


def test_a_crowd_of_fonts_warns_once_for_the_scan_and_other_files_are_not_counted(
        data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    for i in range(10):
        put(data_dir, f"f{i}.ttf", "中")
    (data_dir / "fonts" / "zz-README").write_text("x")
    (data_dir / "fonts" / "zz-notes.txt").write_text("x")
    with caplog.at_level(logging.WARNING, logger="plexiac.fonts"):
        assert len(userfonts.faces()[1]) == userfonts.MAX_FILES
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1 and "more than 8 fonts" in messages[0], messages
    assert "f8" not in messages[0] and "README" not in messages[0]


def test_other_files_never_start_the_crowd_warning(data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    for i in range(8):
        put(data_dir, f"f{i}.ttf", "中")
    (data_dir / "fonts" / "zz-README").write_text("x")
    with caplog.at_level(logging.WARNING, logger="plexiac.fonts"):
        assert len(userfonts.faces()[1]) == 8
    assert caplog.records == []


def test_a_hostile_file_name_is_escaped_in_the_log(data_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="plexiac.fonts"):
        assert userfonts._loads(data_dir / "bad\x1b[2Jname.ttf") is False    # the name alone is enough; no file needed
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert "bad" in log and "\x1b" not in log


def test_a_font_over_the_size_limit_is_skipped_and_the_log_says_so(
        data_dir: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    put(data_dir, "big.ttf", "中")
    put(data_dir, "small.ttf", "")
    monkeypatch.setattr(userfonts, "MAX_BYTES", len(make_font("")) + 1)
    with caplog.at_level(logging.WARNING, logger="plexiac.fonts"):
        assert userfonts.faces()[1] == ["user:small.ttf"]
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert "big.ttf" in log and "larger than" in log


def test_no_log_line_carries_a_path(data_dir: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    put(data_dir, "big.ttf", "中")
    (data_dir / "fonts" / "broken.ttf").write_bytes(b"not a font")
    for i in range(userfonts.MAX_FILES):
        put(data_dir, f"z{i}.ttf", "")
    monkeypatch.setattr(userfonts, "MAX_BYTES", len(make_font("")) + 1)
    with caplog.at_level(logging.WARNING, logger="plexiac.fonts"):
        userfonts.faces()
    assert len(caplog.records) >= 2
    for record in caplog.records:
        text = record.getMessage()
        assert str(data_dir) not in text and os.sep not in text and "/" not in text, text
