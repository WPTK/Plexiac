"""Turn subtitle file bytes into clean, time-ordered cues."""
from __future__ import annotations

import codecs
import html
import itertools
import re
import xml.etree.ElementTree as ET

import pysubs2
from charset_normalizer import from_bytes

from plexiac.models import Cue
from plexiac.textnorm import display_text

_FORMATS = {"srt": "srt", "subrip": "srt", "ass": "ass", "ssa": "ass", "webvtt": "vtt", "vtt": "vtt",
            "microdvd": "microdvd", "subviewer": "subviewer", "text": "mpl2", "smi": None, "ttml": "ttml"}
_BOMS = ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"), (codecs.BOM_UTF8, "utf-8-sig"),
         (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"))

_DRAWING = re.compile(r"\{[^}]*\\p[1-9][^}]*\}.*?(?:\{[^}]*\\p0[^}]*\}|$)", re.DOTALL)
_ASS_TAG = re.compile(r"\{[^}]*\}")
_MARKUP = re.compile(r"</?[A-Za-z][^>]*>|<\d\d:\d\d[^>]*>")
_BRACKETED = re.compile(r"\[[^\]]*\]|\([^)]*\)", re.DOTALL)
_SPEAKER = re.compile(r"^[A-Z][A-Z0-9 .'-]{0,24}:\s+")
_MUSIC = re.compile(r"[♪♫♬]")
_NO_WORDS = re.compile(r"^[\W_]*$")


def decode(data: bytes) -> str:
    """Decode by BOM first, then strict UTF-8, then charset-normalizer, then cp1252 as a last resort."""
    for bom, name in _BOMS:
        if data.startswith(bom):
            return data.decode(name, errors="replace").lstrip("\ufeff")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    best = from_bytes(data).best()
    return str(best) if best is not None else data.decode("cp1252", errors="replace")


def _clean(raw: str) -> str:
    text = _DRAWING.sub("", raw)
    text = _ASS_TAG.sub("", text).replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    return html.unescape(_MARKUP.sub("", text))


def _strip_sdh(text: str) -> str:
    """Drop [sound descriptions], (asides), music-note lines and 'MAN:' speaker labels."""
    kept = []
    for line in _BRACKETED.sub("", text).split("\n"):
        if _MUSIC.search(line):
            continue
        line = _SPEAKER.sub("", line.strip())
        if not _NO_WORDS.match(line):
            kept.append(line)
    return "\n".join(kept)


# What pysubs2 lets out for text that is not the format asked for: its own error, and, from the TTML reader only, the XML parse error,
# a missing "end" attribute (KeyError) and a time it cannot read (NotImplementedError). Nothing wider is caught.
_NOT_THIS_FORMAT = (pysubs2.exceptions.Pysubs2Error, ET.ParseError, KeyError, NotImplementedError)


def _load(text: str, codec_hint: str | None) -> pysubs2.SSAFile:
    """Parse as the hint says; if that finds nothing (a wrong hint), detect the format from the content."""
    fmt = _FORMATS.get((codec_hint or "").lower())
    if fmt is not None:
        try:
            subs = pysubs2.SSAFile.from_string(text, format_=fmt)
        except _NOT_THIS_FORMAT:
            subs = None
        if subs:
            return subs
    try:
        return pysubs2.SSAFile.from_string(text)
    except _NOT_THIS_FORMAT:
        raise ValueError("unrecognised subtitle format") from None


def parse(data: bytes, codec_hint: str | None = None, *, strip_sdh: bool = False) -> list[Cue]:
    """Parse SRT, ASS/SSA, WebVTT, MicroDVD and other timed text into cues.

    Comments, drawings and markup are removed; cues are sorted by start; empty cues are dropped; an identical
    line that follows without a break is merged into the previous cue; negative times are clamped to zero and a
    cue that is partly overlapped by the next one ends where the next starts. Raises ValueError when the format
    is not recognised; empty input gives no cues."""
    text = decode(data)
    if not text.strip():
        return []
    raw: list[tuple[int, int, str]] = []
    for ev in _load(text, codec_hint):
        if ev.is_comment:
            continue
        body = _clean(ev.text)
        if strip_sdh:
            body = _strip_sdh(body)
        body = display_text(body)
        if body:
            start = max(0, ev.start)
            raw.append((start, max(start, ev.end), body))
    raw.sort(key=lambda r: r[0])

    merged: list[list] = []
    for start, end, body in raw:
        if merged and merged[-1][2] == body and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end, body])
    for cur, nxt in itertools.pairwise(merged):
        if cur[0] < nxt[0] < cur[1] <= nxt[1]:   # partial overlap only; a cue nested inside another is left alone
            cur[1] = nxt[0]
    return [Cue(seq=i, start_ms=s, end_ms=e, text=t) for i, (s, e, t) in enumerate(merged)]
