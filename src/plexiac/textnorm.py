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
