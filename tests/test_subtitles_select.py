from __future__ import annotations

import pytest

from plexiac.models import SubtitleTrack
from plexiac.subtitles.select import choose_track


def T(sid, codec="srt", lang="eng", title=None, forced=False, sdh=False, key=None, index=None, external=False):
    return SubtitleTrack(stream_id=sid, codec=codec, language=lang, title=title, forced=forced,
                         hearing_impaired=sdh, key=key, index=index, external=external)


CASES = [
    ("nothing at all", [], False, False, "none", None),
    ("plain beats sdh", [T("sdh", sdh=True, index=3), T("plain", index=4)], False, False, "embedded", "plain"),
    ("sdh preferred", [T("plain", index=4), T("sdh", sdh=True, index=3)], False, True, "embedded", "sdh"),
    ("sdh from title", [T("sdh", title="English SDH", index=3), T("plain", index=4)], False, False, "embedded", "plain"),
    ("only sdh is used", [T("sdh", sdh=True, index=3)], False, False, "embedded", "sdh"),
    ("forced only", [T("f", forced=True, index=3)], False, False, "none", None),
    ("forced skipped for full", [T("f", forced=True, index=3), T("full", index=4)], False, False, "embedded", "full"),
    ("commentary only", [T("c", title="Director's Commentary", index=3)], False, False, "none", None),
    ("signs and songs skipped", [T("s", title="Signs & Songs", index=3), T("full", index=4)], False, False, "embedded", "full"),
    ("unlabelled last resort", [T("u", lang=None, index=3)], False, False, "embedded", "u"),
    ("labelled beats unlabelled", [T("u", lang=None, index=2), T("e", lang="en", index=3)], False, False, "embedded", "e"),
    ("unlabelled plain loses to labelled sdh", [T("u", lang=None, index=2), T("e", sdh=True, index=3)], False, False, "embedded", "e"),
    ("bitmap only", [T("p", codec="hdmv_pgs_subtitle", index=3)], False, False, "bitmap", "p"),
    ("bitmap beats foreign", [T("p", codec="dvd_subtitle", index=3), T("fr", lang="fre", index=4)], False, False, "bitmap", "p"),
    ("captions flag only", [], True, False, "captions", None),
    ("caption codec track", [T("cc", codec="eia_608", lang=None, index=3)], False, False, "captions", None),
    ("other language only", [T("fr", lang="fre", index=3), T("de", lang="ger", index=4)], False, False, "foreign", None),
    ("foreign text beats nothing but not english", [T("fr", lang="fre", index=3), T("e", index=4)], False, False, "embedded", "e"),
    ("plex-served beats embedded", [T("emb", index=3), T("ext", key="/library/streams/9", external=True)], False, False, "api", "ext"),
    ("equal quality both embedded keeps order", [T("a", index=3), T("b", index=4)], False, False, "embedded", "a"),
    ("plain embedded beats sdh served", [T("srv", sdh=True, key="/k"), T("emb", index=3)], False, False, "embedded", "emb"),
    ("served ass track", [T("a", codec="ass", key="/k")], False, False, "api", "a"),
    ("english region code", [T("e", lang="en-US", index=3)], False, False, "embedded", "e"),
    ("unusable track is ignored", [T("x")], False, False, "none", None),
    ("unknown codec is ignored", [T("x", codec="weird", index=3)], False, False, "none", None),
]


@pytest.mark.parametrize(("name", "tracks", "cc", "sdh", "state", "picked"), CASES, ids=[c[0] for c in CASES])
def test_choose_track(name, tracks, cc, sdh, state, picked):
    choice = choose_track(tracks, cc, prefer_sdh=sdh)
    assert choice.state == state
    assert (choice.track.stream_id if choice.track else None) == picked
    assert choice.reason.endswith(".")


def test_text_track_wins_over_captions_flag():
    assert choose_track([T("e", index=3)], True).state == "embedded"


# The optional readers: which choice names one, and which track the picture reader is handed.
READER_CASES = [
    ("english pgs", [T("p", codec="pgs", index=3)], False, "bitmap", "ocr", "p"),
    ("english dvd picture track", [T("d", codec="dvd_subtitle", index=3)], False, "bitmap", "ocr", "d"),
    ("an untagged picture track is never read, the reader knows English only", [T("u", codec="hdmv_pgs_subtitle", lang=None, index=3)], False, "bitmap", None, None),
    ("tagged english is the one read, untagged is left", [T("u", codec="pgs", lang=None, index=2), T("e", codec="pgs", index=3)], False, "bitmap", "ocr", "e"),
    ("other language pictures are never read", [T("j", codec="pgs", lang="jpn", index=3)], False, "foreign", None, None),
    ("english pictures beat other language ones", [T("j", codec="pgs", lang="jpn", index=2), T("e", codec="pgs", index=3)],
     False, "bitmap", "ocr", "e"),
    ("forced pictures are not dialogue", [T("f", codec="pgs", forced=True, index=3)], False, "none", None, None),
    ("a picture format the reader cannot render", [T("v", codec="dvb_subtitle", index=3)], False, "bitmap", None, None),
    ("a picture track with no stream number", [T("x", codec="pgs", key="/k")], False, "bitmap", None, None),
    ("captions flag", [], True, "captions", "captions", None),
    ("caption stream in the list", [T("cc", codec="eia_608", lang=None, index=3)], False, "captions", "captions", None),
    ("no tracks at all", [], False, "none", "speech", None),
    ("forced only is not speech work", [T("f", forced=True, index=3)], False, "none", None, None),
    ("other languages only is not speech work", [T("fr", lang="fre", index=3)], False, "foreign", None, None),
    ("a text track needs no reader", [T("e", index=3)], True, "embedded", None, "e"),
    ("a served text track needs no reader", [T("e", key="/k")], False, "api", None, "e"),
]


@pytest.mark.parametrize(("name", "tracks", "cc", "state", "reader", "picked"), READER_CASES, ids=[c[0] for c in READER_CASES])
def test_which_choices_name_a_reader(name, tracks, cc, state, reader, picked):
    choice = choose_track(tracks, cc)
    assert (choice.state, choice.reader) == (state, reader)
    assert (choice.track.stream_id if choice.track else None) == picked
