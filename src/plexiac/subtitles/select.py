"""Pick the one subtitle track worth indexing for a media item, or say why there is none."""
from __future__ import annotations

import re
from collections.abc import Sequence
from typing import cast

from plexiac.models import SubtitleTrack, TrackChoice
from plexiac.subtitles.langs import DEFAULT, NAMES, canonical, in_order

TEXT_CODECS = frozenset({"srt", "subrip", "ass", "ssa", "mov_text", "webvtt", "vtt", "text", "microdvd",
                         "subviewer", "ttml", "smi"})
BITMAP_CODECS = frozenset({"pgs", "hdmv_pgs_subtitle", "vobsub", "dvd_subtitle", "dvdsub", "dvb_subtitle",
                           "dvbsub", "xsub"})
CAPTION_CODECS = frozenset({"eia_608", "eia_708"})
# The picture formats the picture reader can render. The others (DVB, XSUB) stay "images that cannot be read".
READABLE_BITMAP_CODECS = frozenset({"pgs", "hdmv_pgs_subtitle", "vobsub", "dvd_subtitle", "dvdsub"})

_NOT_DIALOGUE = re.compile(r"\b(commentary|commentaries|signs|songs)\b", re.IGNORECASE)
# Audio that is not the programme itself: a spoken commentary, or a track that describes the picture.
_NOT_PROGRAMME_AUDIO = re.compile(r"\b(commentary|commentaries|audio description|descriptive|described)\b", re.IGNORECASE)
_SDH_TITLE = re.compile(r"\bsdh\b|hearing[ -]impaired", re.IGNORECASE)


def is_english_code(language: str | None) -> bool:
    return canonical(language) == "en"


def _is_english(track: SubtitleTrack) -> bool:
    return is_english_code(track.language)


def _is_sdh(track: SubtitleTrack) -> bool:
    return track.hearing_impaired or bool(track.title and _SDH_TITLE.search(track.title))


def _is_dialogue(track: SubtitleTrack) -> bool:
    return not track.forced and not (track.title and _NOT_DIALOGUE.search(track.title))


def _usable(track: SubtitleTrack) -> bool:
    """Plex can serve it, or we can extract it from the container."""
    return track.key is not None or track.index is not None


def choose_track(tracks: list[SubtitleTrack], has_closed_captions: bool, prefer_sdh: bool = False,
                 languages: Sequence[str] = DEFAULT) -> TrackChoice:
    """Choose a subtitle track. Text only: the wanted `languages` in order, unlabelled as a last resort, never
    forced, commentary, signs or songs. Plain before SDH unless `prefer_sdh`; a track Plex serves beats an
    embedded one of the same quality; ties keep Plex's order. The picture and speech readers know English only, so
    they are named only when English is wanted."""
    def rank(t: SubtitleTrack) -> int | None:
        if t.language is None:
            return len(languages)
        code = canonical(t.language)
        return languages.index(code) if code in languages else None

    def name(t: SubtitleTrack) -> str:
        return NAMES[canonical(t.language) or languages[0]]

    english_wanted = "en" in languages
    dialogue = [t for t in tracks if _is_dialogue(t)]
    wanted = sorted((t for t in dialogue if rank(t) is not None), key=lambda t: cast(int, rank(t)))
    candidates = [t for t in wanted if t.codec.lower() in TEXT_CODECS and _usable(t)]
    if candidates:
        best = min(candidates, key=lambda t: (rank(t), _is_sdh(t) != prefer_sdh, t.key is None))
        label = "unlabelled" if best.language is None else name(best)
        kind = " SDH" if _is_sdh(best) else ""
        if best.key is not None:
            return TrackChoice("api", best, f"Using the {label}{kind} {best.codec} track that Plex serves.")
        return TrackChoice("embedded", best, f"Using the {label}{kind} {best.codec} track inside the video file.")

    pictures = [t for t in wanted if t.codec.lower() in BITMAP_CODECS]
    if pictures:
        # Only a track tagged English is ever handed to the picture reader, which has English data only: reading an
        # untagged one with it could turn another language into nonsense and index that.
        readable = [t for t in pictures if english_wanted and _is_english(t)
                    and t.codec.lower() in READABLE_BITMAP_CODECS and t.index is not None]
        best = readable[0] if readable else None
        return TrackChoice("bitmap", best, f"The only {name(pictures[0])} subtitles are images, which cannot be searched yet.",
                           "ocr" if best else None)
    if has_closed_captions or any(t.codec.lower() in CAPTION_CODECS for t in dialogue):
        return TrackChoice("captions", None, "The only subtitles are closed captions inside the video stream.", "captions")
    others = [t for t in dialogue if rank(t) is None]
    if others:
        codes = [canonical(t.language) for t in others]
        found = in_order(c for c in codes if c)
        where = "other languages"
        if found and None not in codes:      # never "only in French" beside a language we cannot name
            names = [NAMES[c] for c in found]
            where = " and ".join([", ".join(names[:-1]), names[-1]] if names[1:] else names)
        return TrackChoice("foreign", None, f"Subtitles exist only in {where}.", languages=found)
    if tracks:
        return TrackChoice("none", None, "The only subtitle tracks are forced, commentary, signs or songs.")
    return TrackChoice("none", None, "The file has no subtitle tracks.", "speech" if english_wanted else None)


NO_ENGLISH_AUDIO = "No English audio track."


def english_audio_index(streams: list[dict]) -> int | None:
    """The FFmpeg stream index of the audio the speech reader should listen to, or None when there is none it can read.
    The reader's model knows English only, so a title qualifies only through an audio stream tagged English, or tagged
    with no language at all (the same last resort the subtitle choice makes); a spoken commentary or a track that
    describes the picture never does. A labelled English stream beats an unlabelled one; ties keep Plex's order."""
    found = []
    for s in streams:
        if s.get("streamType") != 2 or type(s.get("index")) is not int:
            continue
        code = (s.get("languageCode") or "").strip()
        if _NOT_PROGRAMME_AUDIO.search(s.get("title") or s.get("displayTitle") or ""):
            continue
        if code and not is_english_code(code):
            continue
        found.append((not code, s["index"]))
    return min(found, key=lambda f: f[0], default=(False, None))[1]


def with_audio(choice: TrackChoice, audio_index: int | None) -> TrackChoice:
    """A title the speech reader would take, but with no audio it can read, gets no reader: nothing is queued."""
    if choice.reader == "speech" and audio_index is None:
        return TrackChoice("none", None, NO_ENGLISH_AUDIO)
    return choice
