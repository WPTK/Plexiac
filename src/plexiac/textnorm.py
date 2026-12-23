"""Text normalisation shared by indexing and searching. Both sides must use exactly these functions."""
from __future__ import annotations

import re
import unicodedata

# Written between two cues that are far apart in time, so a phrase can never match across a scene break.
# Normalised text only contains a-z, 0-9 and spaces, so an underscore cannot come from dialogue.
GAP = "_"

_QUOTES = str.maketrans({"‘": "'", "’": "'", "ʼ": "'", "“": '"', "”": '"',
                         "–": "-", "—": "-", "…": "..."})
_WS = re.compile(r"\s+")
_APOSTROPHE = re.compile(r"(?<=\w)'(?=\w)")
_NOT_WORD = re.compile(r"[^0-9a-z]+")


def display_text(s: str) -> str:
    """Tidy a subtitle line for showing to people: straight quotes, single spaces, no line breaks."""
    return _WS.sub(" ", s.translate(_QUOTES)).strip()


def norm_text(s: str) -> str:
    """The searchable form: lower case, accents removed, apostrophes dropped ("don't" -> "dont"),
    all other punctuation turned into spaces. Returns words separated by single spaces."""
    s = unicodedata.normalize("NFKD", s.translate(_QUOTES)).encode("ascii", "ignore").decode().lower()
    return _NOT_WORD.sub(" ", _APOSTROPHE.sub("", s)).strip()


def words(s: str) -> list[str]:
    n = norm_text(s)
    return n.split(" ") if n else []


def _fold(ch: str) -> str:
    return unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode().lower()


def word_spans(text: str) -> list[tuple[str, int, int]]:
    """The normalised words of a display text with where each one sits in it: (word, first char, end char).

    Follows `norm_text` character by character (accents folded, an apostrophe between two letters dropped, other
    punctuation separates words), so a word found in the index can be marked in the text people read."""
    out: list[tuple[str, int, int]] = []
    chars: list[str] = []
    first = 0
    n = len(text)
    for i, ch in enumerate(text):
        folded = _fold(ch)
        if folded and folded.isalnum():
            if not chars:
                first = i
            chars.append(folded)
            continue
        if ch == "'" and 0 < i < n - 1 and _fold(text[i - 1]).isalnum() and _fold(text[i + 1]).isalnum():
            continue                      # "don't" is one word, "dont"
        if chars:
            out.append(("".join(chars), first, i))
            chars = []
    if chars:
        out.append(("".join(chars), first, n))
    return out


def utf16_offset(text: str, index: int) -> int:
    """A character index as a count of UTF-16 code units, which is what JavaScript string indexes use."""
    return index if text.isascii() else len(text[:index].encode("utf-16-le")) // 2


def find_marks(cue_texts: list[str], words: list[str], *, prefix: bool = False,
               near: bool = False) -> list[list[tuple[int, int]]]:
    """Where the query sits in a run of neighbouring cues: per cue, a list of (start, end) offsets into that cue's text.

    A phrase is marked as one stretch per cue it touches (the one that starts in the first cue and ends in the last
    is preferred); a near match marks each wanted word. Offsets are UTF-16 code units. Cues where nothing could be
    placed get an empty list, so a caller can always show the text unmarked."""
    per_cue = [word_spans(t) for t in cue_texts]
    marks: list[list[tuple[int, int]]] = [[] for _ in cue_texts]
    if not words:
        return marks
    if near:
        wanted = set(words)
        for k, spans in enumerate(per_cue):
            marks[k] = [(a, b) for w, a, b in spans if w in wanted]
    else:
        stream = [(k, w, a, b) for k, spans in enumerate(per_cue) for w, a, b in spans]
        n = len(words)
        best = None
        for i in range(len(stream) - n + 1):
            run = stream[i:i + n]
            if not all(r[1] == w for r, w in zip(run[:-1], words[:-1], strict=True)):
                continue
            tail = run[-1][1]
            if not (tail.startswith(words[-1]) if prefix else tail == words[-1]):
                continue
            if run[0][0] == 0 and run[-1][0] == len(cue_texts) - 1:
                best = run
                break
            if best is None and run[0][0] == 0:
                best = run
        for k, _, a, b in ([] if best is None else _stretches(best)):
            marks[k].append((a, b))
    return [[(utf16_offset(t, a), utf16_offset(t, b)) for a, b in m] for t, m in zip(cue_texts, marks, strict=True)]


def _stretches(run: list[tuple[int, str, int, int]]) -> list[tuple[int, str, int, int]]:
    """One (cue, word, start, end) stretch per cue the run touches."""
    out: list[tuple[int, str, int, int]] = []
    for k, w, a, b in run:
        if out and out[-1][0] == k:
            out[-1] = (k, out[-1][1], out[-1][2], b)
        else:
            out.append((k, w, a, b))
    return out


_DASH = r"[-\u2013\u2014]"


def caption_from_line(text: str) -> str:
    """The words of a line as a caption: speaker dashes removed, each speaker's part on its own row.

    "- I support you. - How?" becomes two rows. A dash inside a line that does not begin with one is left alone.
    shortcut: a hyphen between spaces inside a dialogue line also splits; real lines rarely have one, revisit if they do.
    """
    rows: list[str] = []
    for row in str(text).replace("\r", "").split("\n"):
        row = row.strip()
        if re.match(rf"{_DASH}\s*\S", row):
            parts = re.split(rf"\s+{_DASH}\s+", re.sub(rf"^{_DASH}\s*", "", row))
            rows.extend(p.strip() for p in parts if p.strip())
        elif row:
            rows.append(row)
    return "\n".join(rows)
