"""Multi-panel strips: two to four frames stacked at one width, each with its own captions."""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from PIL import Image

from plexiac.media.caption import composite, encode, open_image
from plexiac.models import CaptionBox, CaptionStyle


def compose_strip(panels: Sequence[tuple[bytes | Path, list[CaptionBox]]], style: CaptionStyle, *, width: int = 720,
                  gap: int = 6, background: str = "#000000", fmt: str = "jpeg") -> bytes:
    """Stack the panels top to bottom. Each is scaled to `width` keeping its own aspect ratio, then captioned."""
    if not 2 <= len(panels) <= 4:
        raise ValueError(f"a strip takes 2 to 4 panels, got {len(panels)}")
    scaled = []
    for source, boxes in panels:
        img = open_image(source)
        height = max(1, round(img.height * width / img.width))
        scaled.append(composite(img.resize((width, height), Image.Resampling.LANCZOS), boxes, style))
    total = sum(p.height for p in scaled) + gap * (len(scaled) - 1)
    strip = Image.new("RGB", (width, total), background)
    y = 0
    for panel in scaled:
        strip.paste(panel, (0, y))
        y += panel.height + gap
    return encode(strip, fmt)
