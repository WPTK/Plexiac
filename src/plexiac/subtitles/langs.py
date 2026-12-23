"""The subtitle languages a person can choose. The order here is the order of the page, and the order of preference
when a title has more than one of them. Chinese and Japanese are written without spaces, which `textnorm` handles;
Thai needs a dictionary to split into words and is not offered."""
from __future__ import annotations

import re

# code: (name, the other codes Plex may use for it)
_TABLE: dict[str, tuple[str, str]] = {
    "en": ("English", "eng"),
    "ar": ("Arabic", "ara"),
    "bg": ("Bulgarian", "bul"),
    "zh": ("Chinese", "chi zho cmn yue"),
    "hr": ("Croatian", "hrv scr"),
    "cs": ("Czech", "cze ces"),
    "da": ("Danish", "dan"),
    "nl": ("Dutch", "dut nld"),
    "fi": ("Finnish", "fin"),
    "fr": ("French", "fre fra"),
    "de": ("German", "ger deu"),
    "el": ("Greek", "gre ell"),
    "he": ("Hebrew", "heb"),
    "hu": ("Hungarian", "hun"),
    "id": ("Indonesian", "ind"),
    "it": ("Italian", "ita"),
    "ja": ("Japanese", "jpn"),
    "ko": ("Korean", "kor"),
    "no": ("Norwegian", "nor nob nno nb nn"),
    "pl": ("Polish", "pol"),
    "pt": ("Portuguese", "por pob"),
    "ro": ("Romanian", "rum ron"),
    "ru": ("Russian", "rus"),
    "sr": ("Serbian", "srp scc"),
    "es": ("Spanish", "spa"),
    "sv": ("Swedish", "swe"),
    "tr": ("Turkish", "tur"),
    "uk": ("Ukrainian", "ukr"),
    "vi": ("Vietnamese", "vie"),
}
CODES = tuple(_TABLE)
NAMES = {code: name for code, (name, _) in _TABLE.items()}
_ALIASES = {alias: code for code, (_, others) in _TABLE.items() for alias in (code, *others.split())}
DEFAULT = ("en",)


def canonical(language: str | None) -> str | None:
    """Our code for a language code as Plex gives it ("fre", "pt-BR"), or None when it is not one we offer."""
    if language is None:
        return None
    return _ALIASES.get(re.split("[-_]", language.strip().lower(), maxsplit=1)[0])


def in_order(codes) -> tuple[str, ...]:
    """The known codes among `codes`, once each, in the order of the table."""
    wanted = set(codes)
    return tuple(c for c in CODES if c in wanted)
