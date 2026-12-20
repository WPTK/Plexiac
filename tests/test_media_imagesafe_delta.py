"""Image opening: no warning filters, and a WebP header is checked before Pillow builds a decoder."""
from __future__ import annotations

import tracemalloc
import warnings

import pytest
from PIL import Image

from plexiac.media import imagesafe


def _webp_header(width: int, height: int, *, animated: bool = True) -> bytes:
    flags = b"\x02\x00\x00\x00" if animated else b"\x00\x00\x00\x00"
    body = b"VP8X" + (10).to_bytes(4, "little") + flags + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WEBP" + body


def test_a_webp_header_claiming_a_huge_canvas_is_refused_before_pillow_opens_it(monkeypatch) -> None:
    def boom(*_a, **_k):
        raise AssertionError("Image.open must not be reached")
    monkeypatch.setattr(Image, "open", boom)
    tracemalloc.start()
    with pytest.raises(imagesafe.ImageTooLarge):
        imagesafe.open_image_safely(_webp_header(16383, 16383))
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 1_000_000


def test_a_webp_file_header_is_checked_from_disk(tmp_path, monkeypatch) -> None:
    path = tmp_path / "x.webp"
    path.write_bytes(_webp_header(16383, 16383))
    monkeypatch.setattr(Image, "open", lambda *a, **k: (_ for _ in ()).throw(AssertionError("opened")))
    with pytest.raises(imagesafe.ImageTooLarge):
        imagesafe.open_image_safely(path)


def test_a_small_webp_still_opens(tmp_path) -> None:
    path = tmp_path / "ok.webp"
    Image.new("RGB", (32, 24), "red").save(path, "WEBP")
    with imagesafe.open_image_safely(path) as img:
        assert img.size == (32, 24)


def test_opening_images_does_not_touch_the_warning_filters() -> None:
    before = list(warnings.filters)
    from io import BytesIO
    buffer = BytesIO()
    Image.new("RGB", (4, 4)).save(buffer, "PNG")
    imagesafe.open_image_safely(buffer.getvalue()).close()
    assert list(warnings.filters) == before
