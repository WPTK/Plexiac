"""Turn subtitle file bytes into clean, time-ordered cues."""
from __future__ import annotations

import codecs
import html
import itertools
import re
import xml.etree.ElementTree as ET

import pysubs2
import pysubs2.formats.substation as _substation
from charset_normalizer import from_bytes

from plexiac.models import Cue
from plexiac.textnorm import display_text

_FORMATS = {"srt": "srt", "subrip": "srt", "ass": "ass", "ssa": "ass", "webvtt": "vtt", "vtt": "vtt",
            "microdvd": "microdvd", "subviewer": "subviewer", "text": "mpl2", "smi": None, "ttml": "ttml"}
_BOMS = ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"), (codecs.BOM_UTF8, "utf-8-sig"),
         (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"))

_MICRODVD = re.compile(rb"^(?:\xef\xbb\xbf)?\s*\{\d+\}\{\d*\}")
_MARKUP = re.compile(r"</?[A-Za-z][^>]*>|<\d\d:\d\d[^>]*>")
_P_ON = re.compile(r"\\p[1-9]")      # a drawing block starts
_P_OFF = re.compile(r"\\p0")         # and ends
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


def _strip_tags(raw: str) -> str:
    """Remove {override blocks} and the drawings between {\\p1} and {\\p0} (to the end if never closed), in one pass.

    A block runs from a "{" to the first "}" after it. Regular expressions for this take time that grows with the square
    of the length on a long line of "{" with no "}" (each "{" scans to the end), so the blocks are found with `find`:
    a "{" with no "}" after it ends the search, because no later "{" can have one either."""
    out: list[str] = []
    i = 0
    drawing = False
    while (a := raw.find("{", i)) >= 0 and (b := raw.find("}", a + 1)) >= 0:
        block = raw[a:b + 1]
        if drawing:
            drawing = not _P_OFF.search(block)
        else:
            out.append(raw[i:a])
            drawing = bool(_P_ON.search(block))
        i = b + 1
    tail = raw[i:]
    # An open drawing takes the rest of the text but not a final newline (the pattern this replaces stopped at "$").
    out.append(("\n" if tail.endswith("\n") else "") if drawing else tail)
    return "".join(out)


def _drop_markup(text: str) -> str:
    """Remove <tags> and <00:01:02> timestamps. Nothing can match after the last ">", and cutting there keeps a long run of
    "<a" with no ">" from being rescanned from every "<" (quadratic time)."""
    cut = text.rfind(">") + 1
    return _MARKUP.sub("", text[:cut]) + text[cut:]


def _drop_bracketed(text: str) -> str:
    """Remove [sound descriptions] and (asides), the leftmost opener first. Found with `find` for the reason given in
    `_strip_tags`: an opener whose closer never comes is passed over once, and so is every later opener of its kind."""
    close = {"[": "]", "(": ")"}
    nxt = {k: text.find(k) for k in close}          # where each opener is next
    dead = {k for k, p in nxt.items() if p < 0}      # openers that cannot match any more
    out: list[str] = []
    i = 0
    while True:
        for k in close:
            if k not in dead and nxt[k] < i:
                nxt[k] = text.find(k, i)
                if nxt[k] < 0:
                    dead.add(k)
        live = [(nxt[k], k) for k in close if k not in dead]
        if not live:
            break
        a, opener = min(live)
        b = text.find(close[opener], a + 1)
        if b < 0:
            dead.add(opener)
            continue
        out.append(text[i:a])
        i = b + 1
    out.append(text[i:])
    return "".join(out)


def _clean(raw: str) -> str:
    text = _strip_tags(raw).replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    return html.unescape(_drop_markup(text))


def _strip_sdh(text: str) -> str:
    """Drop [sound descriptions], (asides), music-note lines and 'MAN:' speaker labels."""
    kept = []
    for line in _drop_bracketed(text).split("\n"):
        if _MUSIC.search(line):
            continue
        line = _SPEAKER.sub("", line.strip())
        if not _NO_WORDS.match(line):
            kept.append(line)
    return "\n".join(kept)


# shortcut: the heading pattern in pysubs2's ASS and SSA reader takes time that grows with the square of the line length
# for a line that starts with "[", holds a lowercase letter and has no closing "]" (a 1 MB line takes about 15 minutes).
# The replacement below gives the same answer; the first run in the brackets cannot hold a lowercase letter, so there is
# one way to split the line. Remove it when the library ships a bounded pattern (a test fails when its pattern changes).
_LIBRARY_HEADING_SEEN = _substation.SECTION_HEADING.pattern
if _LIBRARY_HEADING_SEEN == r"^.{,3}\[[^]]*[a-z][^]]*]":
    _substation.SECTION_HEADING = re.compile(r"^.{,3}\[[^]a-z]*[a-z][^]]*]", _substation.SECTION_HEADING.flags)

# What pysubs2 lets out for text that is not the format asked for: its own error, and, from the TTML reader only, the XML parse error,
# a missing "end" attribute (KeyError) and a time it cannot read (NotImplementedError). Nothing wider is caught.
_NOT_THIS_FORMAT = (pysubs2.exceptions.Pysubs2Error, ET.ParseError, KeyError, NotImplementedError)


def counts_frames(data: bytes) -> bool:
    """MicroDVD text, whatever the file is called: its lines are timed in picture frames, so reading it takes the
    video's frame rate."""
    return _MICRODVD.match(data) is not None


def _load(text: str, codec_hint: str | None, fps: float | None = None) -> pysubs2.SSAFile:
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
    except pysubs2.exceptions.UnknownFPSError:       # MicroDVD whose first line does not say the rate
        if not fps:
            raise ValueError("the lines are timed in frames and the video's frame rate is not known") from None
        return pysubs2.SSAFile.from_string(text, format_="microdvd", fps=fps)
    except _NOT_THIS_FORMAT:
        raise ValueError("unrecognised subtitle format") from None


def parse(data: bytes, codec_hint: str | None = None, *, strip_sdh: bool = False, fps: float | None = None) -> list[Cue]:
    """Parse SRT, ASS/SSA, WebVTT, MicroDVD and other timed text into cues.

    Comments, drawings and markup are removed; cues are sorted by start; empty cues are dropped; an identical
    line that follows without a break is merged into the previous cue; negative times are clamped to zero and a
    cue that is partly overlapped by the next one ends where the next starts. Raises ValueError when the format
    is not recognised; empty input gives no cues. `fps` times a MicroDVD file that does not state its own rate."""
    text = decode(data)
    if not text.strip():
        return []
    raw: list[tuple[int, int, str]] = []
    for ev in _load(text, codec_hint, fps):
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
