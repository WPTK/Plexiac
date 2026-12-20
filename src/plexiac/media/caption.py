"""Caption rendering with Pillow: one text renderer shared by stills, strips and clips.

User text only ever reaches Pillow, never an FFmpeg filter graph. Captions use Anton; characters Anton lacks are
drawn with Noto Sans so they never show as empty boxes.
"""
from __future__ import annotations

import io
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from plexiac.assets import font_path
from plexiac.models import CaptionBox, CaptionStyle

BASE_SIZE = 0.09          # default font size as a fraction of the image height
MARGIN = 0.03             # gap between a top or bottom caption and the image edge, as a fraction of the height
MAX_BLOCK = 0.30          # a caption block never grows taller than this fraction of the height (stays in its third)
MIN_SIZE = 8
Run = tuple[ImageFont.FreeTypeFont, str]


@lru_cache(maxsize=64)
def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(font_path(name)), size)


@lru_cache(maxsize=4096)
def _has_glyph(name: str, ch: str) -> bool:
    """True when the font draws `ch` as its own shape and not as the missing-glyph box."""
    font = _font(name, 48)

    def ink(text: str) -> bytes:
        img = Image.new("L", (96, 96), 0)
        ImageDraw.Draw(img).text((8, 8), text, font=font, fill=255)
        return img.tobytes()

    return ink(ch) != ink("￿")


def _runs(text: str, primary: str, size: int) -> list[Run]:
    """Split text into runs, each drawn with the first font that has its characters."""
    fallback = "noto" if primary != "noto" else "anton"
    runs: list[Run] = []
    for ch in text:
        name = primary if ch.isspace() or _has_glyph(primary, ch) else fallback
        font = _font(name, size)
        if runs and runs[-1][0] is font:
            runs[-1] = (font, runs[-1][1] + ch)
        else:
            runs.append((font, ch))
    return runs


def _width(runs: list[Run]) -> float:
    return sum(font.getlength(s) for font, s in runs)


def _wrap(text: str, primary: str, size: int, limit: float) -> list[str]:
    """Greedy wrap on spaces; a word wider than the limit stays on its own line (the caller then shrinks)."""
    lines: list[str] = []
    for paragraph in text.split("\n"):
        current = ""
        for word in paragraph.split():
            trial = f"{current} {word}" if current else word
            if current and _width(_runs(trial, primary, size)) > limit:
                lines.append(current)
                current = word
            else:
                current = trial
        lines.append(current)
    return lines


def _layout(text: str, primary: str, size: int, limit: float, max_height: float, stroke_ratio: float):
    """Wrap, then shrink the font until the block fits both `limit` (width) and `max_height`."""
    while True:
        stroke = round(size * stroke_ratio)
        lines = _wrap(text, primary, size, limit - 2 * stroke)
        line_h = round(size * 1.12)
        widths = [_width(_runs(line, primary, size)) for line in lines]
        height = line_h * len(lines) + 2 * stroke
        if size <= MIN_SIZE or (max(widths) + 2 * stroke <= limit and height <= max_height):
            return size, stroke, line_h, lines, widths
        size = max(MIN_SIZE, min(size - 1, int(size * 0.94)))


def _draw_box(draw: ImageDraw.ImageDraw, size: tuple[int, int], box: CaptionBox, style: CaptionStyle) -> None:
    w, h = size
    text = box.text.upper() if style.uppercase else box.text
    if not text.strip():
        return
    start = max(MIN_SIZE, round(h * BASE_SIZE * box.size))
    size_px, stroke, line_h, lines, widths = _layout(
        text, style.font, start, w * style.max_width, h * MAX_BLOCK, style.stroke_ratio)
    block_w = max(widths) + 2 * stroke
    block_h = line_h * len(lines) + 2 * stroke
    centre_x = box.x if box.position == "custom" else 0.5
    left = min(max(centre_x * w - block_w / 2, 0), max(w - block_w, 0))
    if box.position == "top":
        top = h * MARGIN
    elif box.position == "bottom":
        top = h * (1 - MARGIN) - block_h
    else:
        top = box.y * h - block_h / 2
    top = min(max(top, 0), max(h - block_h, 0))
    for i, (line, width) in enumerate(zip(lines, widths, strict=True)):
        free = block_w - 2 * stroke - width
        x = left + stroke + {"left": 0, "center": free / 2, "right": free}[box.align]
        y = top + stroke + i * line_h
        for font, run in _runs(line, style.font, size_px):
            draw.text((x, y), run, font=font, fill=style.fill, stroke_width=stroke, stroke_fill=style.stroke)
            x += font.getlength(run)


def caption_layer(size: tuple[int, int], boxes: list[CaptionBox], style: CaptionStyle) -> Image.Image:
    """A transparent RGBA image of `size` with every box drawn on it."""
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    for box in boxes:
        _draw_box(draw, size, box, style)
    return layer


def open_image(source: bytes | Path) -> Image.Image:
    """Decode an image from bytes or a file into RGB, fully loaded so the file can be closed."""
    with Image.open(io.BytesIO(source) if isinstance(source, bytes) else source) as img:
        return img.convert("RGB")


def encode(img: Image.Image, fmt: str) -> bytes:
    """Encode as JPEG or PNG."""
    if fmt not in ("jpeg", "png"):
        raise ValueError(f"unsupported format: {fmt}")
    out = io.BytesIO()
    if fmt == "jpeg":
        img.convert("RGB").save(out, "JPEG", quality=90, optimize=True)
    else:
        img.save(out, "PNG")
    return out.getvalue()


def composite(img: Image.Image, boxes: list[CaptionBox], style: CaptionStyle) -> Image.Image:
    """The RGB image with the captions drawn on it."""
    return Image.alpha_composite(img.convert("RGBA"), caption_layer(img.size, boxes, style)).convert("RGB")


def compose_still(frame: bytes | Path, boxes: list[CaptionBox], style: CaptionStyle, *, fmt: str = "jpeg") -> bytes:
    """Draw the captions onto a frame and return it encoded, at the frame's own size."""
    return encode(composite(open_image(frame), boxes, style), fmt)
