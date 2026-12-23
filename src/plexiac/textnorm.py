"""Text normalisation shared by indexing and searching. Both sides must use exactly these functions."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from functools import lru_cache

# Written between two cues that are far apart in time, so a phrase can never match across a scene break.
# Normalised text only contains letters, digits, marks and spaces, so an underscore cannot come from dialogue.
GAP = "_"

_QUOTES = str.maketrans({"‘": "'", "’": "'", "ʼ": "'", "“": '"', "”": '"',
                         "–": "-", "—": "-", "…": "..."})
_WS = re.compile(r"\s+")
_APOSTROPHE = re.compile(r"(?<=\w)'(?=\w)")
_NOT_WORD = re.compile(r"[^0-9a-z]+")
_QUOTE_MARKS = {k: v for k, v in _QUOTES.items() if v in ("'", '"', "-")}
# Letters that do not come apart into a plain letter and an accent, and two that are only forms of another.
_LETTERS = str.maketrans({"ß": "ss", "ø": "o", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "æ": "ae", "œ": "oe",
                          "ı": "i", "ς": "σ", "ё": "е", "ى": "ي", "\u0640": ""})
_KANA_MARKS = "\uff9e\uff9f"                 # half-width voicing marks: letters to Unicode, marks to a reader
# Han and kana are written without spaces between words.
_UNSPACED = re.compile("[\u3005\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff]")


def display_text(s: str) -> str:
    """Tidy a subtitle line for showing to people: straight quotes, single spaces, no line breaks."""
    return _WS.sub(" ", s.translate(_QUOTES)).strip()


def norm_text(s: str) -> str:
    """The searchable form: lower case, accents removed, apostrophes dropped ("don't" -> "dont"), all other
    punctuation turned into spaces. Returns words separated by single spaces. A script written without spaces
    (Chinese, Japanese) gives one word per character, so a phrase is a run of neighbouring words."""
    s = s.translate(_QUOTES)
    if not s.isascii():      # accented Latin folds one character for one, so most of it can go the fast way too
        folded = s.translate(_LATIN)
        if folded.isascii():
            s = folded
    if s.isascii():      # most lines of an English library: the same answer as below, several times faster
        return _NOT_WORD.sub(" ", _APOSTROPHE.sub("", s.lower())).strip()
    return " ".join(w for w, _, _ in word_spans(s))


def unspaced(word: str) -> bool:
    """Whether a normalised word is one character of a script written without spaces."""
    return _UNSPACED.match(word) is not None


def words(s: str) -> list[str]:
    n = norm_text(s)
    return n.split(" ") if n else []


@lru_cache(maxsize=65536)
def _fold(cluster: str) -> str:
    """One character with the marks that follow it, as it is indexed."""
    if unicodedata.category(cluster[0]) == "Cf":          # zero-width and direction marks
        return ""
    decomposed = unicodedata.normalize("NFKD", cluster)
    base = decomposed[0]
    if base < "\u0900" and not "\u0400" <= base <= "\u052f":   # Latin, Greek, Hebrew, Arabic: accents and points go
        folded = "".join(c for c in decomposed if unicodedata.category(c)[0] != "M")
    else:            # elsewhere a mark is part of the letter (short i, kana voicing, Hangul); only Cyrillic stress goes
        folded = unicodedata.normalize("NFKC", cluster).replace("\u0301", "")
    return folded.lower().translate(_LETTERS)


def _is_word(folded: str) -> bool:
    return folded[:1].isalnum() and all(c.isalnum() or unicodedata.category(c)[0] == "M" for c in folded)


def _latin_table() -> dict[int, str]:
    """What each character of the Latin blocks above ASCII becomes, where that is plain ASCII."""
    table = {}
    for code in range(0x80, 0x250):
        if unicodedata.category(chr(code)) == "Cf":
            continue
        folded = _fold(chr(code))
        if not _is_word(folded):
            table[code] = " "
        elif folded.isascii():
            table[code] = folded
    table.update({ord("♪"): " ", ord("♫"): " "})     # the commonest non-ASCII marks in English subtitles
    return table


_LATIN = _latin_table()


def _clusters(text: str) -> Iterator[tuple[str, int, int]]:
    """(character with its marks, first char, end char)."""
    i, n = 0, len(text)
    while i < n:
        j = i + 1
        hangul = "\u1100" <= text[i] <= "\u11ff" or "\uac00" <= text[i] <= "\ud7a3"
        while j < n and (text[j] in _KANA_MARKS or (not text[j].isascii() and unicodedata.category(text[j])[0] == "M")
                         or (hangul and "\u1160" <= text[j] <= "\u11ff")):   # decomposed vowels and finals
            j += 1
        yield text[i:j], i, j
        i = j


def word_spans(text: str) -> list[tuple[str, int, int]]:
    """The normalised words of a display text with where each one sits in it: (word, first char, end char).

    This is the rule `norm_text` follows, so a word found in the index can be marked in the text people read."""
    text = text.translate(_QUOTE_MARKS)          # one character for one, so positions hold
    out: list[tuple[str, int, int]] = []
    chars: list[str] = []
    first = last = 0

    def close() -> None:
        if chars:
            out.append(("".join(chars), first, last))
            chars.clear()

    for cluster, i, j in _clusters(text):
        folded = _fold(cluster)
        if not folded:
            continue                      # ignored: it neither joins nor separates
        if _UNSPACED.match(folded):
            close()
            out.extend((c, i, j) for c, _, _ in _clusters(folded) if _is_word(c))
        elif _is_word(folded):
            if not chars:
                first = i
            chars.append(folded)
            last = j
        elif not (cluster == "'" and chars and j < len(text) and _is_word(_fold(text[j]))):   # "don't" is "dont"
            close()
    close()
    return out


def phrases(text: str, limit: int) -> list[str]:
    """The first `limit` words of a query, with the characters of one Chinese or Japanese run (nothing between them)
    kept together as one phrase. Every other word is a phrase of its own."""
    if text.isascii():        # no run to keep together
        return words(text)[:limit]
    text = text.translate(_QUOTES)
    out: list[str] = []
    end = 0
    for word, a, b in word_spans(text)[:limit]:
        if out and unspaced(word) and unspaced(out[-1].rsplit(" ", 1)[-1]) and all(unicodedata.category(c) == "Cf" for c in text[end:a]):
            out[-1] += " " + word
        else:
            out.append(word)
        end = b
    return out


def utf16_offset(text: str, index: int) -> int:
    """A character index as a count of UTF-16 code units, which is what JavaScript string indexes use."""
    return index if text.isascii() else len(text[:index].encode("utf-16-le")) // 2


def find_marks(cue_texts: list[str], words: list[str], *, prefix: bool = False,
               near: bool = False) -> list[list[tuple[int, int]]]:
    """Where the query sits in a run of neighbouring cues: per cue, a list of (start, end) offsets into that cue's text.

    A phrase is marked as one stretch per cue it touches (the one that starts in the first cue and ends in the last
    is preferred); a near match marks each wanted word or phrase (see `phrases`). Offsets are UTF-16 code units. Cues where nothing could be
    placed get an empty list, so a caller can always show the text unmarked."""
    per_cue = [word_spans(t) for t in cue_texts]
    marks: list[list[tuple[int, int]]] = [[] for _ in cue_texts]
    if not words:
        return marks
    stream = [(k, w, a, b) for k, spans in enumerate(per_cue) for w, a, b in spans]
    if near:
        for phrase in set(words):
            parts = phrase.split(" ")
            for i in range(len(stream) - len(parts) + 1):
                run = stream[i:i + len(parts)]
                if [r[1] for r in run] == parts:
                    for k, _, a, b in _stretches(run):
                        marks[k].append((a, b))
        marks = [_merged(m) for m in marks]
    else:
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


def _merged(marks: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The marks in order, with those that overlap made one (two phrases can share characters)."""
    out: list[tuple[int, int]] = []
    for a, b in sorted(marks):
        if out and a < out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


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
