"""One way to open an image that did not come from our own FFmpeg run: uploads, saved files, strip and meme inputs.

The header is read first and the image is refused above a pixel cap or a side limit before any pixel is decoded, so a
small file that claims a huge canvas cannot use gigabytes of memory.
"""
from __future__ import annotations

import io
import warnings
from pathlib import Path

from PIL import Image

MAX_PIXELS = 40_000_000
MAX_SIDE = 16_384
Image.MAX_IMAGE_PIXELS = MAX_PIXELS     # Pillow's own check then also fires, as an error (see below)


class ImageTooLarge(ValueError):
    """The picture is bigger than Plexiac will decode."""


def open_image_safely(source: bytes | Path) -> Image.Image:
    """An opened, not yet decoded image. Raises ImageTooLarge, or OSError when Pillow cannot read the file."""
    stream = io.BytesIO(source) if isinstance(source, bytes) else source
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(stream)
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as e:
        raise ImageTooLarge("The picture is too large to process.") from e
    width, height = img.size
    if width < 1 or height < 1 or width * height > MAX_PIXELS or max(width, height) > MAX_SIDE:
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
