"""Plain data shapes passed between the modules. No behaviour here."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

FACETS = ("library", "kind", "show", "season", "decade", "year", "genre", "actor", "director", "collection",
          "studio", "resolution", "hdr", "watched", "sub_source", "title")
MULTI_VALUED = frozenset({"genre", "actor", "director", "collection"})

# The three optional ways to get text for a title with no usable subtitle track. A reader's name is also its job lane and
# the `sub_source` of the text it makes. A title waiting for a reader keeps the state it had (what the person sees in
# the coverage report) until the text exists; READER_STATE is that state, so a failed job or a rebuild can restore it.
READER_SETTING = {"ocr": "read_pictures", "captions": "read_captions", "speech": "read_speech"}
READER_STATE = {"ocr": "bitmap", "captions": "captions", "speech": "none"}
READER_LANES = tuple(READER_SETTING)


@dataclass(frozen=True)
class Cue:
    seq: int            # position in the item, 0-based, in time order
    start_ms: int
    end_ms: int
    text: str           # display form (see textnorm.display_text)


@dataclass(frozen=True)
class SubtitleTrack:
    """One subtitle stream of one media file, as Plex describes it."""
    stream_id: str
    codec: str                       # srt, ass, mov_text, pgs, ...
    language: str | None             # ISO 639-2 code or None when unlabelled
    title: str | None
    forced: bool
    hearing_impaired: bool
    key: str | None                  # Plex API path when Plex can serve the track itself (sidecar or downloaded)
    index: int | None                # stream index inside the container, for embedded tracks
    external: bool


@dataclass(frozen=True)
class TrackChoice:
    state: Literal["api", "embedded", "none", "bitmap", "captions", "foreign"]
    track: SubtitleTrack | None
    reason: str                      # one plain sentence, shown in the coverage report
    reader: Literal["ocr", "captions", "speech"] | None = None   # the optional reader that can make text for this title
    languages: tuple[str, ...] = ()  # state foreign only: the languages there are (subtitles/langs.py codes)


@dataclass
class PlexItem:
    """A film or episode as read from Plex, before it is stored."""
    rating_key: str
    library_key: str
    kind: Literal["movie", "episode"]
    title: str
    show_title: str | None = None
    season: int | None = None
    episode: int | None = None
    year: int | None = None
    air_date: str | None = None
    duration_ms: int = 0
    added_at: int | None = None
    updated_at: int | None = None
    last_viewed_at: int | None = None
    watched: bool = False
    genres: list[str] = field(default_factory=list)
    actors: list[str] = field(default_factory=list)
    directors: list[str] = field(default_factory=list)
    collections: list[str] = field(default_factory=list)
    studio: str | None = None
    resolution: str | None = None
    hdr: Literal["SDR", "HDR", "Dolby Vision"] = "SDR"
    file: str | None = None          # path of the chosen media file as Plex reports it
    file_size: int = 0
    media: dict = field(default_factory=dict)   # container, video codec, scan type, pixel aspect, DV profile, ...
    subtitle_tracks: list[SubtitleTrack] = field(default_factory=list)
    has_closed_captions: bool = False


@dataclass(frozen=True)
class CueText:
    """One cue of an occurrence with the matched stretches marked as [start, end) offsets into `text`."""
    seq: int
    start_ms: int
    end_ms: int
    text: str
    marks: tuple[tuple[int, int], ...] = ()   # UTF-16 code units, what JavaScript string indexes use


@dataclass(frozen=True)
class Occurrence:
    """One place in an item where the query matches."""
    seq: int            # cue where the match starts
    seq_end: int        # cue where it ends (same as seq unless the phrase runs across cues)
    start_ms: int
    end_ms: int
    text: str           # display text of the cues involved, joined with a space
    marks: tuple[tuple[int, int], ...] = ()   # matched stretches as [start, end) offsets into `text`
    cues: tuple[CueText, ...] = ()            # the same, per cue; offsets there are into each cue's own text


@dataclass
class Hit:
    item_id: int
    occurrences: int                 # how many times the query occurs in this item
    best: Occurrence | None          # the first occurrence; None only if the locator could not place it
    more: list[Occurrence]           # further occurrences ("+N more in this episode"), capped


@dataclass
class SearchResult:
    mode: Literal["exact", "corrected", "near", "none"]
    used_text: str                   # the query that produced the results (differs from the input when corrected)
    total_items: int
    total_occurrences: int | None    # None in "near" mode
    hits: list[Hit]
    facets: dict[str, list[tuple[str, int]]]
    timings_ms: dict[str, float]     # match, rank, facets, locate, total
    truncated: bool = False          # the query was cut to its first words (too long)
    corrected: list[dict[str, str]] = field(default_factory=list)   # [{"from": typed word, "to": word searched}]
    suggestion: dict | None = None       # "did you mean": {"text", "changes": [{"from","to"}], "total_items"}
    incomplete: bool = False         # the near search ran out of time or was cancelled: some matches may be missing


@dataclass(frozen=True)
class MediaFacts:
    """What the frame and clip code needs to know about one media file."""
    path: str                        # local path under the media mount
    duration_ms: int
    width: int
    height: int
    fps: float
    codec: str                       # h264, hevc, mpeg2video, vc1, av1, ...
    interlaced: bool
    sar: float                       # pixel aspect ratio; 1.0 = square pixels
    hdr: Literal["SDR", "HDR10", "HLG", "DV5", "DV-HDR10", "DV-HLG", "DV-SDR"]
    fingerprint: str                 # changes when the file changes
    container: str = ""              # ffprobe's format name ("mpegts", "matroska,webm", ...); "" = ffprobe gave none
    origin_s: float = 0.0            # the file's first timestamp, seconds: what every time in the app counts from
    video_start_s: float | None = None   # the picture's first timestamp, later than `origin_s` when sound leads


@dataclass(frozen=True)
class CaptionBox:
    text: str
    position: Literal["top", "bottom", "custom"] = "bottom"
    x: float = 0.5                   # centre of the box, fractions of the image, used when position = custom
    y: float = 0.9
    size: float = 1.0                # multiplier on the default font size
    align: Literal["left", "center", "right"] = "center"


@dataclass(frozen=True)
class TimedCaption:
    """The boxes shown from `start_ms` to `end_ms`, both relative to the start of the clip."""
    start_ms: int
    end_ms: int
    boxes: tuple[CaptionBox, ...]


@dataclass(frozen=True)
class CaptionStyle:
    font: str = "anton"              # anton | noto
    fill: str = "#ffffff"
    stroke: str = "#000000"
    stroke_ratio: float = 0.07       # outline width as a fraction of the font size
    uppercase: bool = True
    max_width: float = 0.92          # text block width as a fraction of the image width
