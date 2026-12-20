"""One way to open an image that did not come from our own FFmpeg run: uploads, saved files, strip and meme inputs.

The header is read first and the image is refused above a pixel cap or a side limit before any pixel is decoded, so a
small file that claims a huge canvas cannot use gigabytes of memory.
"""
from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

MAX_PIXELS = 40_000_000
MAX_SIDE = 16_384
Image.MAX_IMAGE_PIXELS = MAX_PIXELS     # Pillow's own limit, set once here; our checks do not rely on warning filters


class ImageTooLarge(ValueError):
    """The picture is bigger than Plexiac will decode."""


def _webp_size(head: bytes) -> tuple[int, int] | None:
    """The canvas (VP8X) or frame (VP8, VP8L) size from a WebP header, None when it is not one or is cut short.

    Pillow builds the animation decoder when it opens a file, before any check of ours could run on its result,
    so the claimed size is read here first.
    """
    if len(head) < 30 or head[:4] != b"RIFF" or head[8:12] != b"WEBP":
        return None
    kind = head[12:16]
    if kind == b"VP8X":
        return int.from_bytes(head[24:27], "little") + 1, int.from_bytes(head[27:30], "little") + 1
    if kind == b"VP8L" and head[20] == 0x2F:
        bits = int.from_bytes(head[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if kind == b"VP8 " and head[23:26] == bytes((0x9D, 0x01, 0x2A)):
        return int.from_bytes(head[26:28], "little") & 0x3FFF, int.from_bytes(head[28:30], "little") & 0x3FFF
    return None


def _too_big(width: int, height: int) -> bool:
    return width < 1 or height < 1 or width * height > MAX_PIXELS or max(width, height) > MAX_SIDE


def open_image_safely(source: bytes | Path) -> Image.Image:
    """An opened, not yet decoded image. Raises ImageTooLarge, or OSError when Pillow cannot read the file."""
    if isinstance(source, bytes):
        head = source[:32]
    else:
        with source.open("rb") as handle:
            head = handle.read(32)
    claimed = _webp_size(head)
    if claimed is not None and _too_big(*claimed):
        raise ImageTooLarge("The picture is too large to process.")
    stream = io.BytesIO(source) if isinstance(source, bytes) else source
    try:
        img = Image.open(stream)
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as e:
        raise ImageTooLarge("The picture is too large to process.") from e
    if _too_big(*img.size):
        img.close()
        raise ImageTooLarge("The picture is too large to process.")
    return img


def load_rgb(source: bytes | Path, *, fit: tuple[int, int] | None = None) -> Image.Image:
    """The first frame as RGB, fully loaded. With `fit`, decoded at reduced size where the format allows (JPEG)
    and shrunk to fit inside it."""
    with open_image_safely(source) as img:
        if fit is not None:
            img.draft("RGB", fit)
        img.seek(0)
        out = img.convert("RGB")
    if fit is not None:
        out.thumbnail(fit, Image.Resampling.LANCZOS)
    return out
