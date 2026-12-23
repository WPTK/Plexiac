"""Build a small MPEG-2 video that carries EIA-608 closed captions, with FFmpeg and a few lines of Python.

FFmpeg's encoder passes caption side data through but nothing can make it from text, so the caption bytes are written
into the stream by hand: one pair of 608 bytes in a user-data block after each picture header (field 1, channel CC1).
"""
from __future__ import annotations

import subprocess
from pathlib import Path


def _odd(b: int) -> int:
    """EIA-608 bytes carry odd parity in the top bit."""
    return b | (0 if bin(b & 0x7F).count("1") % 2 else 0x80)


def _pair(a: int, b: int) -> bytes:
    return bytes([_odd(a), _odd(b)])


def _pairs(text: str) -> list[bytes]:
    data = text.encode("ascii")
    if len(data) % 2:
        data += b" "
    return [_pair(data[i], data[i + 1]) for i in range(0, len(data), 2)]


def roll_up_script(lines: list[str], frames_per_line: int = 45) -> dict[int, bytes]:
    """frame number -> its caption pair. Roll-up (RU2), each line typed then a carriage return."""
    script: dict[int, bytes] = {0: _pair(0x14, 0x25)}
    script[1] = _pair(0x14, 0x25)                       # control codes are sent twice
    at = 2
    for n, text in enumerate(lines):
        for pair in _pairs(text):
            script[at] = pair
            at += 1
        script[at] = _pair(0x14, 0x2D)                  # carriage return
        script[at + 1] = _pair(0x14, 0x2D)
        at = (n + 1) * frames_per_line
    return script


def user_data(pair: bytes) -> bytes:
    cc = bytes([0xFC]) + pair                           # cc_valid, field 1
    return b"\x00\x00\x01\xb2GA94\x03" + bytes([0xC0 | 1]) + b"\xff" + cc + b"\xff"


def make_captioned(ffmpeg: str, out: Path, script: dict[int, bytes], seconds: int = 4, size: str = "64x64") -> Path:
    """An MPEG-2 elementary stream (30 fps, no B frames, so decode order is display order) with `script` in it."""
    raw = out.with_suffix(".raw.m2v")
    subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30:duration={seconds}",  # noqa: S603 - argument list built by our own code, no shell
                    "-c:v", "mpeg2video", "-bf", "0", "-g", "15", "-y", str(raw)], check=True)
    data = raw.read_bytes()
    picture, slice_ = b"\x00\x00\x01\x00", b"\x00\x00\x01\x01"
    pieces, frame, pos = [], 0, 0
    while True:
        at = data.find(picture, pos)
        if at < 0:
            pieces.append(data[pos:])
            break
        first_slice = data.find(slice_, at)
        pieces.append(data[pos:first_slice])
        if frame in script:
            pieces.append(user_data(script[frame]))
        pos, frame = first_slice, frame + 1
    out.write_bytes(b"".join(pieces))
    raw.unlink()
    return out
