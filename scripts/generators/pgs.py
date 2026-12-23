"""Build a small Matroska file with a picture subtitle track (Blu-ray PGS), with Pillow, FFmpeg and a few lines of Python.

FFmpeg cannot encode a picture subtitle track from text, so the track is written by hand as a `.sup` stream: for each
line, one display set that shows it (presentation, window, palette, object and end segments, the picture run-length
coded) and one that clears it. FFmpeg then muxes the stream next to a generated video and tags its language.

No dependency beyond Pillow, which the app already needs. Nothing here reads or writes anything but the files it is given.
"""
from __future__ import annotations

import struct
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

PCS, WDS, PDS, ODS, END = 0x16, 0x17, 0x14, 0x15, 0x80
LEVELS = 16                 # palette entries 1..16: white at rising opacity (0 is transparent)
CANVAS = (1920, 1080)       # what a Blu-ray track declares; FFmpeg draws its frames at this size
MARGIN_BOTTOM = 140         # pixels between the line and the bottom of the canvas


def segment(kind: int, pts_ms: int, payload: bytes) -> bytes:
    """One PGS segment: "PG", presentation time and decode time (90 kHz ticks), type, length, payload."""
    return b"PG" + struct.pack(">IIBH", pts_ms * 90, 0, kind, len(payload)) + payload


def rle(pixels: list[list[int]]) -> bytes:
    """The picture's run-length coding: a lone colour is its own byte, a run is 00 then flags and length."""
    out = bytearray()
    for row in pixels:
        x = 0
        while x < len(row):
            colour, n = row[x], 1
            while x + n < len(row) and row[x + n] == colour and n < 16383:
                n += 1
            x += n
            if colour != 0 and n < 3:
                out += bytes([colour]) * n
            elif colour == 0:
                out += b"\x00" + (bytes([n]) if n < 64 else bytes([0x40 | n >> 8, n & 0xFF]))
            else:
                out += b"\x00" + (bytes([0x80 | n, colour]) if n < 64 else bytes([0xC0 | n >> 8, n & 0xFF, colour]))
        out += b"\x00\x00"
    return bytes(out)


def _font(size: int):
    """Pillow's bundled font: the same on every host, so the drawn text (and the OCR word match) does not depend on
    which system fonts exist."""
    return ImageFont.load_default(size=size)


def draw_line(text: str, size: int = 56) -> Image.Image:
    """The line as an 8-bit coverage picture (255 = ink), cut to its own box."""
    canvas = Image.new("L", (CANVAS[0], 200), 0)
    ImageDraw.Draw(canvas).text((20, 20), text, fill=255, font=_font(size))
    return canvas.crop(canvas.getbbox() or (0, 0, 1, 1))


def display_set(ms: int, text: str, number: int, *, width: int = CANVAS[0], height: int = CANVAS[1],
                break_length: bool = False) -> bytes:
    """The segments that put `text` on the screen at `ms`. `break_length` writes a wrong object length (a test aid: the
    proof that FFmpeg itself checks the stream)."""
    ink = draw_line(text)
    w, h = ink.size
    x, y = (width - w) // 2, height - MARGIN_BOTTOM - h
    pixels = [[round(v * LEVELS / 255) for v in row] for row in
              (list(ink.crop((0, r, w, r + 1)).tobytes()) for r in range(h))]
    data = rle(pixels)
    entries = [(0, 16, 128, 128, 0)] + [(i, 235, 128, 128, round(i * 255 / LEVELS)) for i in range(1, LEVELS + 1)]
    palette = bytes([0, 0]) + b"".join(bytes(e) for e in entries)       # palette 0, version 0, then id, Y, Cr, Cb, alpha
    pcs = struct.pack(">HHBHBBBB", width, height, 0x10, number, 0x80, 0, 0, 1) + struct.pack(">HBBHH", 0, 0, 0, x, y)
    wds = bytes([1, 0]) + struct.pack(">HHHH", x, y, w, h)
    declared = len(data) + 4 + (7 if break_length else 0)
    ods = struct.pack(">HBB", 0, 0, 0xC0) + declared.to_bytes(3, "big") + struct.pack(">HH", w, h) + data
    return b"".join([segment(PCS, ms, pcs), segment(WDS, ms, wds), segment(PDS, ms, palette), segment(ODS, ms, ods),
                     segment(END, ms, b"")])


def clear_set(ms: int, number: int, *, width: int = CANVAS[0], height: int = CANVAS[1]) -> bytes:
    pcs = struct.pack(">HHBHBBBB", width, height, 0x10, number, 0x00, 0, 0, 0)
    return segment(PCS, ms, pcs) + segment(WDS, ms, bytes([1, 0]) + struct.pack(">HHHH", 0, 0, 1, 1)) + segment(END, ms, b"")


def make_sup(out: Path, cues: list[tuple[int, int, str]], *, break_length: bool = False) -> Path:
    """`cues` is (start ms, end ms, text). Writes the `.sup` stream."""
    # A track that opens with a picture at 1 s would be shifted to start at 0 by the muxer, so it opens with a clear at 0.
    parts, number = [clear_set(0, 0)], 1
    for start, end, text in cues:
        parts += [display_set(start, text, number, break_length=break_length), clear_set(end, number + 1)]
        number += 2
    out.write_bytes(b"".join(parts))
    return out


def make_subtitled(ffmpeg: str, out: Path, cues: list[tuple[int, int, str]], *, language: str = "eng",
                   seconds: int | None = None, size: str = "320x180") -> Path:
    """A Matroska file: a generated video (stream 0) and the picture track (stream 1) tagged `language`."""
    seconds = seconds or (max(end for _, end, _ in cues) // 1000 + 2)
    sup = make_sup(out.with_suffix(".sup"), cues)
    subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=10:duration={seconds}",  # noqa: S603 - argument list built by our own code, no shell
                    "-i", str(sup), "-map", "0:v", "-map", "1:s", "-c:v", "mpeg2video", "-c:s", "copy",
                    "-metadata:s:s:0", f"language={language}", "-y", str(out)], check=True)
    sup.unlink()
    return out
