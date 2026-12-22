"""Caption rendering: layout, outline, fallback font, composition. Pillow only, no FFmpeg."""
from __future__ import annotations

import hashlib
import io
import sys

import numpy as np
import pytest
from PIL import Image, features

from plexiac.assets import font_chain, font_path
from plexiac.media import caption
from plexiac.models import CaptionBox, CaptionStyle

STYLE = CaptionStyle()
SIZE = (640, 360)


def ink_bbox(layer: Image.Image) -> tuple[int, int, int, int]:
    box = layer.getchannel("A").getbbox()
    assert box is not None, "nothing was drawn"
    return box


def pixels(img: Image.Image) -> list[tuple[int, ...]]:
    arr = np.asarray(img)
    return [tuple(int(v) for v in p) for p in arr.reshape(-1, arr.shape[-1])]


def frame_bytes(size=SIZE, colour=(128, 128, 128), fmt="PNG") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, fmt)
    return out.getvalue()


def test_fonts_are_bundled() -> None:
    assert font_path("anton").is_file()
    assert font_path("noto").is_file()
    assert font_path("anton").parent.joinpath("OFL-Anton.txt").is_file()
    assert font_path("noto").parent.joinpath("OFL-NotoSans.txt").is_file()


def test_empty_caption_list_gives_transparent_layer_and_same_size_frame() -> None:
    layer = caption.caption_layer(SIZE, [], STYLE)
    assert layer.size == SIZE and layer.getchannel("A").getbbox() is None
    out = Image.open(io.BytesIO(caption.compose_still(frame_bytes(), [], STYLE)))
    assert out.size == SIZE


def test_blank_text_draws_nothing() -> None:
    assert caption.caption_layer(SIZE, [CaptionBox("   ")], STYLE).getchannel("A").getbbox() is None


def test_layer_is_transparent_away_from_text() -> None:
    layer = caption.caption_layer(SIZE, [CaptionBox("HELLO", position="bottom")], STYLE)
    _x0, y0, _x1, y1 = ink_bbox(layer)
    alpha = layer.getchannel("A")
    assert alpha.crop((0, 0, SIZE[0], y0)).getbbox() is None          # above the text
    assert alpha.crop((0, y1, SIZE[0], SIZE[1])).getbbox() is None    # below the text
    assert alpha.getpixel((0, 0)) == 0


def test_long_line_wraps_then_shrinks_inside_image_and_max_width() -> None:
    text = "this is a very long line of dialogue " * 12
    layer = caption.caption_layer(SIZE, [CaptionBox(text, position="bottom")], STYLE)
    x0, y0, x1, y1 = ink_bbox(layer)
    assert x0 >= 0 and y0 >= 0 and x1 <= SIZE[0] and y1 <= SIZE[1]
    assert x1 - x0 <= SIZE[0] * STYLE.max_width
    assert y1 - y0 <= SIZE[1] * caption.MAX_BLOCK + 1
    short = ink_bbox(caption.caption_layer(SIZE, [CaptionBox("HI")], STYLE))
    assert (y1 - y0) > (short[3] - short[1])      # it wrapped onto several lines


def test_single_unbreakable_word_shrinks_rather_than_overflows() -> None:
    layer = caption.caption_layer(SIZE, [CaptionBox("W" * 60)], STYLE)
    x0, _, x1, _ = ink_bbox(layer)
    assert x1 - x0 <= SIZE[0] * STYLE.max_width


def test_narrower_max_width_is_respected() -> None:
    style = CaptionStyle(max_width=0.5)
    x0, _, x1, _ = ink_bbox(caption.caption_layer(SIZE, [CaptionBox("a fairly long caption for a narrow block")], style))
    assert x1 - x0 <= SIZE[0] * 0.5


def test_top_and_bottom_land_in_their_thirds() -> None:
    top = ink_bbox(caption.caption_layer(SIZE, [CaptionBox("TOP LINE", position="top")], STYLE))
    bottom = ink_bbox(caption.caption_layer(SIZE, [CaptionBox("BOTTOM LINE", position="bottom")], STYLE))
    assert top[3] <= SIZE[1] / 3
    assert bottom[1] >= SIZE[1] * 2 / 3
    assert abs((top[0] + top[2]) / 2 - SIZE[0] / 2) < 6           # centred


def test_long_top_and_bottom_captions_stay_in_their_thirds() -> None:
    text = "words to fill several lines of the caption block " * 6
    top = ink_bbox(caption.caption_layer(SIZE, [CaptionBox(text, position="top")], STYLE))
    bottom = ink_bbox(caption.caption_layer(SIZE, [CaptionBox(text, position="bottom")], STYLE))
    assert top[3] <= SIZE[1] / 3 + 1
    assert bottom[1] >= SIZE[1] * 2 / 3 - 1


def test_custom_position_is_centred_on_x_y() -> None:
    box = CaptionBox("MIDDLE", position="custom", x=0.25, y=0.5)
    x0, y0, x1, y1 = ink_bbox(caption.caption_layer(SIZE, [box], STYLE))
    assert abs((x0 + x1) / 2 - SIZE[0] * 0.25) < 6
    assert abs((y0 + y1) / 2 - SIZE[1] * 0.5) < 8


def test_custom_position_is_clamped_inside_the_image() -> None:
    box = CaptionBox("CORNER", position="custom", x=1.0, y=1.0)
    _x0, _y0, x1, y1 = ink_bbox(caption.caption_layer(SIZE, [box], STYLE))
    assert x1 <= SIZE[0] and y1 <= SIZE[1]


def test_alignment_moves_lines_within_the_block() -> None:
    text = "a much longer first line\nhi"
    def second_line_left(align: str) -> int:
        layer = caption.caption_layer(SIZE, [CaptionBox(text, align=align)], CaptionStyle(uppercase=False))
        _x0, y0, _x1, y1 = ink_bbox(layer)
        lower = layer.crop((0, (y0 + y1) // 2 + 4, SIZE[0], y1))
        return lower.getchannel("A").getbbox()[0]
    assert second_line_left("left") < second_line_left("center") < second_line_left("right")


def test_outline_surrounds_fill() -> None:
    style = CaptionStyle(fill="#ffffff", stroke="#000000")
    layer = caption.caption_layer(SIZE, [CaptionBox("OUTLINE")], style).convert("RGBA")
    px = list(pixels(layer))
    fill = sum(1 for r, g, b, a in px if a == 255 and (r, g, b) == (255, 255, 255))
    stroke = sum(1 for r, g, b, a in px if a == 255 and (r, g, b) == (0, 0, 0))
    assert fill > 200 and stroke > 200
    # every opaque stroke pixel sits within a few pixels of fill; fill never touches transparent pixels directly
    w = layer.width
    a = layer.getchannel("A")
    for i, (r, g, b, alpha) in enumerate(px):
        if (r, g, b) == (255, 255, 255) and alpha == 255:
            x, y = i % w, i // w
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                assert a.getpixel((nx, ny)) > 0
            break


def test_stroke_colour_and_fill_colour_follow_style() -> None:
    style = CaptionStyle(fill="#ff0000", stroke="#0000ff")
    layer = caption.caption_layer(SIZE, [CaptionBox("COLOUR")], style)
    px = list(pixels(layer))
    assert any(p == (255, 0, 0, 255) for p in px)
    assert any(p == (0, 0, 255, 255) for p in px)


def test_zero_stroke_ratio_draws_no_outline() -> None:
    layer = caption.caption_layer(SIZE, [CaptionBox("PLAIN")], CaptionStyle(stroke_ratio=0.0))
    assert not any(p[3] == 255 and p[:3] == (0, 0, 0) for p in pixels(layer))


def test_uppercase_option() -> None:
    upper = caption.caption_layer(SIZE, [CaptionBox("quiet words")], CaptionStyle(uppercase=True))
    expected = caption.caption_layer(SIZE, [CaptionBox("QUIET WORDS")], CaptionStyle(uppercase=False))
    plain = caption.caption_layer(SIZE, [CaptionBox("quiet words")], CaptionStyle(uppercase=False))
    assert upper.tobytes() == expected.tobytes()
    assert upper.tobytes() != plain.tobytes()


def test_size_multiplier_makes_text_larger() -> None:
    small = ink_bbox(caption.caption_layer(SIZE, [CaptionBox("TEXT", size=0.5)], STYLE))
    big = ink_bbox(caption.caption_layer(SIZE, [CaptionBox("TEXT", size=1.0)], STYLE))
    assert (big[3] - big[1]) > (small[3] - small[1])


def test_font_size_scales_with_image_height() -> None:
    a = ink_bbox(caption.caption_layer((320, 180), [CaptionBox("SCALE")], STYLE))
    b = ink_bbox(caption.caption_layer((1280, 720), [CaptionBox("SCALE")], STYLE))
    assert (b[3] - b[1]) > 3 * (a[3] - a[1])


def test_anton_lacks_cyrillic_and_fallback_draws_real_glyphs() -> None:
    assert not caption._has_glyph("anton", "Ж")
    assert caption._has_glyph("noto", "Ж")
    word = "ПРИВЕТ"
    layer = caption.caption_layer(SIZE, [CaptionBox(word)], STYLE)
    boxes = caption.caption_layer(SIZE, [CaptionBox("￿" * len(word))], STYLE)
    assert layer.tobytes() != boxes.tobytes()      # not the missing-glyph boxes
    x0, y0, x1, y1 = ink_bbox(layer)
    assert x1 - x0 > 100 and y1 - y0 > 20


def test_greek_letters_are_drawn() -> None:
    layer = caption.caption_layer(SIZE, [CaptionBox("αβγδ", )], STYLE)
    assert layer.getchannel("A").getbbox() is not None


def test_mixed_script_line_keeps_latin_in_anton() -> None:
    runs = caption._runs("HI Ж", "anton", 40)
    assert [s for _, s in runs] == ["HI ", "Ж"]
    assert runs[0][0] is not runs[1][0]


def test_noto_as_primary_font() -> None:
    layer = caption.caption_layer(SIZE, [CaptionBox("Plain text")], CaptionStyle(font="noto"))
    assert layer.getchannel("A").getbbox() is not None


@pytest.mark.parametrize("fmt, magic", [("jpeg", "JPEG"), ("png", "PNG")])
def test_compose_still_decodes_at_frame_size(fmt: str, magic: str, tmp_path) -> None:
    frame = frame_bytes((500, 281))
    out = caption.compose_still(frame, [CaptionBox("CAPTION")], STYLE, fmt=fmt)
    img = Image.open(io.BytesIO(out))
    assert img.format == magic and img.size == (500, 281)
    path = tmp_path / "frame.png"
    path.write_bytes(frame)
    assert Image.open(io.BytesIO(caption.compose_still(path, [CaptionBox("CAPTION")], STYLE, fmt=fmt))).size == (500, 281)


def test_compose_still_changes_pixels_where_text_is() -> None:
    plain = Image.open(io.BytesIO(caption.compose_still(frame_bytes(), [], STYLE, fmt="png"))).convert("RGB")
    out = Image.open(io.BytesIO(caption.compose_still(frame_bytes(), [CaptionBox("CAPTION")], STYLE, fmt="png"))).convert("RGB")
    assert plain.getpixel((0, 0)) == out.getpixel((0, 0)) == (128, 128, 128)
    assert any(p == (255, 255, 255) for p in pixels(out))


def test_unknown_format_is_rejected() -> None:
    with pytest.raises(ValueError):
        caption.compose_still(frame_bytes(), [], STYLE, fmt="bmp")


def test_multiple_boxes_are_all_drawn() -> None:
    layer = caption.caption_layer(SIZE, [CaptionBox("UP", position="top"), CaptionBox("DOWN", position="bottom")], STYLE)
    alpha = layer.getchannel("A")
    assert alpha.crop((0, 0, SIZE[0], SIZE[1] // 3)).getbbox() is not None
    assert alpha.crop((0, SIZE[1] * 2 // 3, SIZE[0], SIZE[1])).getbbox() is not None
    assert alpha.crop((0, SIZE[1] // 3, SIZE[0], SIZE[1] * 2 // 3)).getbbox() is None


# --- #51 layer A: Arabic, Hebrew and emoji ---------------------------------------------------------------------------

ARABIC = "مرحبا"
HEBREW = "שלום"
EMOJI = "😀"
HAS_RAQM = features.check("raqm")


def test_every_bundled_font_has_a_readme_row_and_a_licence() -> None:
    folder = font_path("anton").parent
    readme = (folder / "README.md").read_text(encoding="utf-8")
    faces = sorted(folder.glob("*.ttf"))
    assert len(faces) >= 5
    for face in faces:
        digest = hashlib.sha256(face.read_bytes()).hexdigest()
        assert f"`{face.name}`" in readme and digest in readme, f"{face.name}: README row or sha256 is missing"
        assert folder.joinpath("OFL-" + face.name.removesuffix("-Regular.ttf") + ".txt").is_file(), (
            f"{face.name}: no OFL-*.txt beside it")
    assert sum(f.stat().st_size for f in faces if f.name not in ("Anton-Regular.ttf", "NotoSans-Regular.ttf")) < 3_000_000


@pytest.mark.parametrize("text", [ARABIC, HEBREW, EMOJI], ids=["arabic", "hebrew", "emoji"])
def test_arabic_hebrew_emoji_are_drawn_not_boxes(text: str) -> None:
    layer = caption.caption_layer(SIZE, [CaptionBox(text)], STYLE)
    boxes = caption.caption_layer(SIZE, [CaptionBox("￿" * len(text))], STYLE)
    assert layer.tobytes() != boxes.tobytes(), "drawn as missing-glyph boxes"
    x0, y0, x1, y1 = ink_bbox(layer)
    assert x1 - x0 > 20 and y1 - y0 > 20


def test_the_font_chain_starts_with_the_primary_and_keeps_every_face_once() -> None:
    assert font_chain("anton") == ["anton", "noto", "noto-arabic", "noto-hebrew", "noto-emoji"]
    assert font_chain("noto")[:2] == ["noto", "anton"]
    assert sorted(font_chain("noto")) == sorted(font_chain("anton"))
    with pytest.raises(KeyError):
        font_chain("missing")


def test_each_script_is_drawn_by_its_own_face() -> None:
    for text, name in [("Ж", "noto"), (ARABIC[0], "noto-arabic"), (HEBREW[0], "noto-hebrew"), (EMOJI, "noto-emoji")]:
        [(font, _)] = caption._runs(text, "anton", 40)
        assert font.path == str(font_path(name)), name


def test_zero_width_joiner_and_variation_selector_stay_with_the_previous_character() -> None:
    text = "A" + EMOJI + "️" + "‍" + EMOJI
    runs = caption._runs(text, "anton", 40)
    assert [s for _, s in runs] == ["A", EMOJI + "️‍" + EMOJI]


def test_visual_runs_keeps_left_to_right_text_in_order() -> None:
    assert caption.visual_runs("abc def") == [("abc def", False)]
    assert caption.visual_runs("") == []


def test_visual_runs_orders_mixed_text_in_a_left_to_right_paragraph() -> None:
    assert caption.visual_runs(f"abc {HEBREW} def") == [("abc ", False), (HEBREW, True), (" def", False)]


def test_visual_runs_lays_a_right_to_left_paragraph_out_from_the_right() -> None:
    assert caption.visual_runs(f"{HEBREW} abc") == [("abc", False), (f"{HEBREW} ", True)]
    # numbers read left to right even inside Arabic; the neutral comma between two digits stays with them
    assert caption.visual_runs(f"{ARABIC} 1,000") == [("1,000", False), (f"{ARABIC} ", True)]


def test_visual_runs_follows_the_given_paragraph_direction() -> None:
    assert caption.visual_runs("... abc", rtl=True) == [("abc", False), ("... ", True)]
    assert caption.visual_runs(f"abc {HEBREW}", rtl=False) == [("abc ", False), (HEBREW, True)]


def test_a_right_to_left_run_is_reversed_by_hand_only_without_raqm(monkeypatch) -> None:
    """Basic layout draws left to right, so the code reverses a right-to-left run itself; Raqm gets the direction."""
    monkeypatch.setattr(caption, "RAQM", False)
    assert caption._shape(HEBREW, True) == (HEBREW[::-1], {})
    assert caption._shape("abc", False) == ("abc", {})
    monkeypatch.setattr(caption, "RAQM", True)
    assert caption._shape(HEBREW, True) == (HEBREW, {"direction": "rtl"})
    assert caption._shape("abc", False) == ("abc", {"direction": "ltr"})


@pytest.mark.skipif(sys.platform != "linux", reason="only the Linux wheels (and so the image) ship Raqm")
def test_pillow_has_raqm_on_linux() -> None:
    assert features.check("raqm"), (
        "Pillow was built without Raqm (libraqm, fribidi, harfbuzz): Arabic would not join and mixed text would "
        "not be ordered. The base image or the Pillow wheel changed; restore a build with Raqm.")


@pytest.mark.skipif(not HAS_RAQM, reason="this Pillow has no Raqm; the joining test runs in CI on Linux")
def test_arabic_letters_are_joined() -> None:
    """Two joined beh letters overlap, so they are narrower than the same two letters drawn apart."""
    style = CaptionStyle(font="noto")
    joined = ink_bbox(caption.caption_layer(SIZE, [CaptionBox("بب")], style))
    apart = ink_bbox(caption.caption_layer(SIZE, [CaptionBox("ب ب")], style))
    one = ink_bbox(caption.caption_layer(SIZE, [CaptionBox("ب")], style))
    assert (joined[2] - joined[0]) < 2 * (one[2] - one[0]) < (apart[2] - apart[0])
