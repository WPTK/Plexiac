"""Caption rendering with Pillow: one text renderer shared by stills, strips and clips.

User text only ever reaches Pillow, never an FFmpeg filter graph. Captions use Anton; characters Anton lacks are
drawn with the next face in the chain (Noto Sans, Arabic, Hebrew, monochrome emoji) so they never show as empty boxes.
Right-to-left text is ordered here (`visual_runs`) and shaped by Raqm when Pillow has it.
"""
from __future__ import annotations

import io
import unicodedata
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, features

from plexiac.assets import FONT_FILES, font_chain, font_path
from plexiac.media import userfonts
from plexiac.media.imagesafe import load_rgb
from plexiac.models import CaptionBox, CaptionStyle

BASE_SIZE = 0.09          # default font size as a fraction of the image height
MARGIN = 0.03             # gap between a top or bottom caption and the image edge, as a fraction of the height
MAX_BLOCK = 0.30          # a caption block never grows taller than this fraction of the height (stays in its third)
MIN_SIZE = 8
Run = tuple[ImageFont.FreeTypeFont, str]
VisualRun = tuple[ImageFont.FreeTypeFont, str, bool]   # font, text in reading order, drawn right to left
RAQM = features.check("raqm")   # joining and direction need it; without it a right-to-left run is reversed by hand


@lru_cache(maxsize=64)
def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    path = userfonts.path_of(name) if name.startswith(userfonts.PREFIX) else font_path(name)
    if path is None:     # the folder was read again after this render listed its faces: the face is gone, the render goes on
        path = font_path(next(iter(FONT_FILES)))
    return ImageFont.truetype(str(path), size)


@lru_cache(maxsize=4096)
def _has_glyph(name: str, ch: str) -> bool:
    """True when the font draws `ch` as its own shape and not as the missing-glyph box."""
    font = _font(name, 48)

    def ink(text: str) -> bytes:
        img = Image.new("L", (96, 96), 0)
        ImageDraw.Draw(img).text((8, 8), text, font=font, fill=255)
        return img.tobytes()

    return ink(ch) != ink("￿")


_generation = -1
_owner: list[str] = []


def _refresh() -> None:
    """Read the owner's font folder state (one `stat`); the caches forget faces when the folder was read again.
    Called once per render, never per character."""
    global _generation, _owner
    generation, _owner = userfonts.faces()
    if generation != _generation:
        _generation = generation
        _font.cache_clear()
        _has_glyph.cache_clear()


def _chain(primary: str) -> list[str]:
    """The bundled faces, then the owner's."""
    return [*font_chain(primary), *_owner]


def _attaches(ch: str) -> bool:
    """Zero-width joiners and variation selectors have no shape of their own: they follow the previous character."""
    return ch in "\u200c\u200d" or "\ufe00" <= ch <= "\ufe0f"


def _runs(text: str, primary: str, size: int) -> list[Run]:
    """Split text into runs, each drawn with the first face in the chain that has its characters."""
    chain = _chain(primary)
    runs: list[Run] = []
    for ch in text:
        if runs and _attaches(ch):
            runs[-1] = (runs[-1][0], runs[-1][1] + ch)
            continue
        name = primary if ch.isspace() else next((n for n in chain if _has_glyph(n, ch)), primary)
        font = _font(name, size)
        if runs and runs[-1][0] is font:
            runs[-1] = (font, runs[-1][1] + ch)
        else:
            runs.append((font, ch))
    return runs


_RTL = ("R", "AL")
_NUMBER = ("EN", "AN")


def _strong(ch: str) -> bool | None:
    """True for a right-to-left letter, False for a left-to-right letter or a digit, None for a neutral."""
    cls = unicodedata.bidirectional(ch)
    if cls in _RTL:
        return True
    return False if cls == "L" or cls in _NUMBER else None


def is_rtl(text: str) -> bool:
    """True when the first letter in `text` that has a direction reads right to left."""
    return next((d for d in map(_strong, text) if d is not None), False)


def visual_runs(line: str, rtl: bool | None = None) -> list[tuple[str, bool]]:
    """Split a line into direction runs, in the order they appear from left to right on screen.

    Each run is (text in reading order, drawn right to left). `rtl` is the paragraph direction; None takes it from
    the first letter. A neutral character (space, punctuation, emoji) joins its neighbours when both read the same
    way and the paragraph otherwise. Digits read left to right. shortcut: one embedding level and no mirrored
    brackets, upgrade when a real caption needs nested quotes in right-to-left text.
    """
    if not line:
        return []
    base = is_rtl(line) if rtl is None else rtl
    dirs: list[bool | None] = [_strong(ch) for ch in line]
    for i, ch in enumerate(line):          # marks and joiners take the direction of what they follow
        if dirs[i] is None and (unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Cf")) and i:
            dirs[i] = dirs[i - 1]
    i = 0
    while i < len(dirs):
        if dirs[i] is not None:
            i += 1
            continue
        j = i
        while j < len(dirs) and dirs[j] is None:
            j += 1
        before = dirs[i - 1] if i else base
        after = dirs[j] if j < len(dirs) else base
        dirs[i:j] = [before if before == after else base] * (j - i)
        i = j
    runs: list[tuple[str, bool]] = []
    for ch, d in zip(line, dirs, strict=True):
        if runs and runs[-1][1] == d:
            runs[-1] = (runs[-1][0] + ch, runs[-1][1])
        else:
            runs.append((ch, bool(d)))
    return runs[::-1] if base else runs


def _visual(line: str, primary: str, size: int, rtl: bool) -> list[VisualRun]:
    """Font runs in on-screen order. A right-to-left direction run keeps its text in reading order; its font runs
    are placed from right to left."""
    out: list[VisualRun] = []
    for text, run_rtl in visual_runs(line, rtl):
        parts = _runs(text, primary, size)
        out.extend((font, s, run_rtl) for font, s in (parts[::-1] if run_rtl else parts))
    return out


def _shape(text: str, rtl: bool) -> tuple[str, dict]:
    """The text and the Pillow keywords that draw one run in its direction."""
    if RAQM:
        return text, {"direction": "rtl" if rtl else "ltr"}
    return (text[::-1] if rtl else text), {}


def _run_width(font: ImageFont.FreeTypeFont, text: str, rtl: bool) -> float:
    shaped, kw = _shape(text, rtl)
    return font.getlength(shaped, **kw)


def _width(runs: list[VisualRun]) -> float:
    return sum(_run_width(font, s, rtl) for font, s, rtl in runs)


def _is_wide(ch: str) -> bool:
    """A character that may start a line on its own: a CJK ideograph, kana or Hangul syllable (not punctuation)."""
    return unicodedata.east_asian_width(ch) in ("W", "F") and not unicodedata.category(ch).startswith("P")


_SKIN_TONES = ("\U0001F3FB", "\U0001F3FF")     # the five emoji skin tones: each colours the emoji before it


def _joins(before: str, ch: str) -> bool:
    """True when `ch` belongs to `before`: a mark, joiner, variation selector or skin tone after it, or anything
    after a joiner."""
    return before == "‍" or _attaches(ch) or unicodedata.category(ch).startswith("M") or _SKIN_TONES[0] <= ch <= _SKIN_TONES[1]


def _pieces(paragraph: str) -> list[tuple[str, str]]:
    """(separator, piece) pairs: words split at spaces, and also around every wide character, which has no spaces
    to wrap on. shortcut: no kinsoku beyond keeping punctuation with the character before it, upgrade when a real
    caption starts a line with a closing bracket."""
    out: list[tuple[str, str]] = []
    for word in paragraph.split():
        sep, start = (" " if out else ""), 0
        for i in range(1, len(word)):
            if _joins(word[i - 1], word[i]):
                continue
            if _is_wide(word[i]) or (_is_wide(word[i - 1]) and not unicodedata.category(word[i]).startswith("P")):
                out.append((sep, word[start:i]))
                sep, start = "", i
        out.append((sep, word[start:]))
    return out


def _wrap(text: str, primary: str, size: int, limit: float, rtl: bool = False) -> list[str]:
    """Greedy wrap on spaces and between wide characters; a piece wider than the limit stays on its own line (the
    caller then shrinks)."""
    lines: list[str] = []
    for paragraph in text.split("\n"):
        current = ""
        for sep, piece in _pieces(paragraph):
            trial = f"{current}{sep}{piece}" if current else piece
            if current and _width(_visual(trial, primary, size, rtl)) > limit:
                lines.append(current)
                current = piece
            else:
                current = trial
        lines.append(current)
    return lines


def _layout(text: str, primary: str, size: int, limit: float, max_height: float, stroke_ratio: float, rtl: bool):
    """Wrap, then shrink the font until the block fits both `limit` (width) and `max_height`."""
    while True:
        stroke = round(size * stroke_ratio)
        lines = _wrap(text, primary, size, limit - 2 * stroke, rtl)
        line_h = round(size * 1.12)
        widths = [_width(_visual(line, primary, size, rtl)) for line in lines]
        height = line_h * len(lines) + 2 * stroke
        if size <= MIN_SIZE or (max(widths) + 2 * stroke <= limit and height <= max_height):
            return size, stroke, line_h, lines, widths
        size = max(MIN_SIZE, min(size - 1, int(size * 0.94)))


def _draw_box(draw: ImageDraw.ImageDraw, size: tuple[int, int], box: CaptionBox, style: CaptionStyle) -> None:
    w, h = size
    text = box.text.upper() if style.uppercase else box.text
    if not text.strip():
        return
    rtl = is_rtl(text)   # shortcut: one paragraph direction per caption box, upgrade if a box mixes paragraphs
    start = max(MIN_SIZE, round(h * BASE_SIZE * box.size))
    size_px, stroke, line_h, lines, widths = _layout(
        text, style.font, start, w * style.max_width, h * MAX_BLOCK, style.stroke_ratio, rtl)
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
        for font, run, run_rtl in _visual(line, style.font, size_px, rtl):
            shaped, kw = _shape(run, run_rtl)
            draw.text((x, y), shaped, font=font, fill=style.fill, stroke_width=stroke, stroke_fill=style.stroke, **kw)
            x += font.getlength(shaped, **kw)


MISSING_MAX = 20


def missing(text: str, style: CaptionStyle) -> str:
    """The distinct characters of `text` that no face in the chain draws, in order of appearance (at most 20)."""
    _refresh()
    chain = _chain(style.font)
    text = text.upper() if style.uppercase else text
    found: dict[str, None] = {}
    for ch in text:
        if ch.isspace() or _attaches(ch) or unicodedata.category(ch) in ("Cc", "Cf") or ch in found:
            continue
        if not any(_has_glyph(name, ch) for name in chain):
            found[ch] = None
    return "".join(found)[:MISSING_MAX]


def caption_layer(size: tuple[int, int], boxes: list[CaptionBox], style: CaptionStyle) -> Image.Image:
    """A transparent RGBA image of `size` with every box drawn on it."""
    _refresh()
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    for box in boxes:
        _draw_box(draw, size, box, style)
    return layer


def open_image(source: bytes | Path) -> Image.Image:
    """Decode an image from bytes or a file into RGB, fully loaded so the file can be closed."""
    return load_rgb(source)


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
