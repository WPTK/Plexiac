"""Strip composition: widths, heights, gaps, captions per panel."""
from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image

from plexiac.media.strip import compose_strip
from plexiac.models import CaptionBox, CaptionStyle

STYLE = CaptionStyle()
# different aspect ratios on purpose: 16:9, 4:3, 2.39:1, 1:1
SIZES = [(640, 360), (400, 300), (956, 400), (300, 300)]
COLOURS = [(200, 30, 30), (30, 200, 30), (30, 30, 200), (200, 200, 30)]


def png(size: tuple[int, int], colour: tuple[int, int, int]) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, "PNG")
    return out.getvalue()


def panels(n: int, boxes=()):
    return [(png(SIZES[i], COLOURS[i]), list(boxes)) for i in range(n)]


@pytest.mark.parametrize("n", [2, 3, 4])
@pytest.mark.parametrize("fmt", ["png", "jpeg"])
def test_width_and_height_are_sum_of_scaled_panels_plus_gaps(n: int, fmt: str) -> None:
    out = Image.open(io.BytesIO(compose_strip(panels(n), STYLE, width=480, gap=8, fmt=fmt)))
    expected = sum(round(h * 480 / w) for w, h in SIZES[:n]) + 8 * (n - 1)
    assert out.size == (480, expected)


@pytest.mark.parametrize("n", [0, 1, 5])
def test_panel_count_outside_two_to_four_is_rejected(n: int) -> None:
    with pytest.raises(ValueError):
        compose_strip(panels(1) * n if n else [], STYLE)


def test_panels_are_stacked_in_order_with_background_in_gaps() -> None:
    out = Image.open(io.BytesIO(compose_strip(panels(3), STYLE, width=300, gap=10, background="#00ff00", fmt="png")))
    h0 = round(360 * 300 / 640)
    h1 = round(300 * 300 / 400)
    assert out.getpixel((150, h0 // 2)) == COLOURS[0]
    assert out.getpixel((150, h0 + 5)) == (0, 255, 0)
    assert out.getpixel((150, h0 + 10 + h1 // 2)) == COLOURS[1]
    assert out.getpixel((150, out.height - 5)) == COLOURS[2]


def test_default_width_is_720() -> None:
    assert Image.open(io.BytesIO(compose_strip(panels(2), STYLE))).width == 720


def test_each_panel_carries_its_own_captions() -> None:
    two = [(png(SIZES[0], (90, 90, 90)), [CaptionBox("FIRST", position="top")]), (png(SIZES[1], (90, 90, 90)), [])]
    out = Image.open(io.BytesIO(compose_strip(two, STYLE, width=480, gap=0, fmt="png"))).convert("RGB")
    first_h = round(360 * 480 / 640)
    top = out.crop((0, 0, 480, first_h))
    rest = out.crop((0, first_h, 480, out.height))
    assert (np.asarray(top) == 255).all(axis=2).any()
    assert not (np.asarray(rest) == 255).all(axis=2).any()


def test_panels_accept_paths(tmp_path) -> None:
    a = tmp_path / "a.png"
    a.write_bytes(png(SIZES[0], COLOURS[0]))
    out = Image.open(io.BytesIO(compose_strip([(a, []), (png(SIZES[1], COLOURS[1]), [])], STYLE, width=200, fmt="png")))
    assert out.width == 200
