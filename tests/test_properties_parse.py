"""Property tests for the subtitle parsers: any bytes give cues or a ValueError, and the cues are always in order."""
from __future__ import annotations

import itertools

import pytest

pytest.importorskip("hypothesis")
from hypothesis import given
from hypothesis import strategies as st

from plexiac.models import Cue
from plexiac.subtitles.parse import _FORMATS, parse
from plexiac.textnorm import display_text

# pysubs2 warns about a line it may have skipped; random bytes hit that all the time and it is not a fault here
pytestmark = pytest.mark.filterwarnings("ignore::pysubs2.warnings.PossibleMissedSubtitleWarning")

HINTS = [None, *sorted(_FORMATS)]
SEEDS = [
    b"1\n00:00:01,000 --> 00:00:02,000\nHello there\n\n2\n00:00:03,000 --> 00:00:04,000\nGeneral Kenobi\n",
    b"WEBVTT\n\n00:01.000 --> 00:02.000\nHello there\n\n00:03.000 --> 00:04.000\nGeneral Kenobi\n",
    b"[Script Info]\nScriptType: v4.00+\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
    b"Effect, Text\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello there\n",
    b'<?xml version="1.0"?><tt xmlns="http://www.w3.org/ns/ttml"><body><div><p begin="00:00:01.000" '
    b'end="00:00:02.000">Hello</p></div></body></tt>',
    b"{10}{20}Hello there\n{30}{40}General Kenobi\n",
]


TTML_NO_END = b'<tt xmlns="http://www.w3.org/ns/ttml"><body><div><p></p></div></body></tt>'
TTML_BAD_TIME = b'<tt xmlns="http://www.w3.org/ns/ttml"><body><div><p end=""></p></div></body></tt>'


def _mutate(seed: bytes, cuts: list[tuple[int, int]], noise: bytes) -> bytes:
    for at, n in cuts:
        at %= max(1, len(seed))
        seed = seed[:at] + noise[:n] + seed[at + n:]
    return seed


mutated = st.builds(_mutate, st.sampled_from(SEEDS), st.lists(st.tuples(st.integers(0, 400), st.integers(0, 6)), max_size=4),
                    st.binary(max_size=6))
any_bytes = st.one_of(st.binary(max_size=400), mutated, st.sampled_from(SEEDS))


def _stamp(ms: int, sep: str) -> str:
    s, ms = divmod(ms, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


lines = st.text(alphabet="abc XYZ.,!?-", min_size=0, max_size=12)
cue_rows = st.lists(st.tuples(st.integers(0, 4_000_000), st.integers(0, 60_000), lines), max_size=12)


def _srt(rows) -> bytes:
    return "\n".join(f"{i}\n{_stamp(a, ',')} --> {_stamp(a + d, ',')}\n{t}\n" for i, (a, d, t) in enumerate(rows, 1)).encode()


def _vtt(rows) -> bytes:
    return ("WEBVTT\n\n" + "\n".join(f"{_stamp(a, '.')} --> {_stamp(a + d, '.')}\n{t}\n" for a, d, t in rows)).encode()


def _check(cues: list[Cue]) -> None:
    assert [c.seq for c in cues] == list(range(len(cues)))
    for c in cues:
        assert 0 <= c.start_ms <= c.end_ms
        assert c.text and c.text == display_text(c.text)
    for cur, nxt in itertools.pairwise(cues):
        assert cur.start_ms <= nxt.start_ms
        assert not cur.start_ms < nxt.start_ms < cur.end_ms <= nxt.end_ms      # no partial overlap, only nesting
        assert not (cur.text == nxt.text and nxt.start_ms <= cur.end_ms)       # touching repeats are merged


@given(data=any_bytes, hint=st.sampled_from(HINTS), strip=st.booleans())
def test_parse_raises_only_value_error(data, hint, strip):
    try:
        cues = parse(data, hint, strip_sdh=strip)
    except ValueError:
        return
    assert isinstance(cues, list)
    assert all(isinstance(c, Cue) for c in cues)


@given(data=any_bytes, hint=st.sampled_from(HINTS))
def test_cues_are_ordered_and_sane(data, hint):
    try:
        cues = parse(data, hint)
    except ValueError:
        return
    _check(cues)


@given(data=any_bytes, hint=st.sampled_from(HINTS))
def test_parse_is_repeatable_and_strip_sdh_only_removes(data, hint):
    try:
        plain = parse(data, hint)
    except ValueError:
        with pytest.raises(ValueError):
            parse(data, hint, strip_sdh=True)
        return
    assert parse(data, hint) == plain
    stripped = parse(data, hint, strip_sdh=True)
    assert len(stripped) <= len(plain)
    assert sum(len(c.text) for c in stripped) <= sum(len(c.text) for c in plain)


@given(rows=cue_rows, kind=st.sampled_from(["srt", "vtt"]), shuffled=st.randoms(use_true_random=False))
def test_well_formed_files_keep_every_distinct_cue(rows, kind, shuffled):
    shuffled.shuffle(rows)
    cues = parse((_srt if kind == "srt" else _vtt)(rows), kind)
    _check(cues)
    spoken = [(a, display_text(t)) for a, _, t in rows if display_text(t)]
    # only a line repeated right after itself is merged, so cues can be fewer than lines but never more, and no spoken
    # line is lost: some cue with that text is on screen at the moment it starts
    assert len(cues) <= len(spoken)
    for start, text in spoken:
        assert any(c.text == text and c.start_ms <= start <= c.end_ms for c in cues)
    assert {c.text for c in cues} == {t for _, t in spoken}


# Only the cases that fail without the fix: the TTML reader is reached by the hint; the same inputs with no hint
# are read by another format's reader and passed either way, so they are left out.
NOT_XML = [(b"\x00", "nul"), (b"<tt", "cut-tag"), (b"<?xml", "cut-declaration"), (TTML_NO_END, "no-end"), (TTML_BAD_TIME, "bad-time")]


@pytest.mark.parametrize("data", [d for d, _ in NOT_XML], ids=[i for _, i in NOT_XML])
def test_text_that_is_not_xml_is_an_unrecognised_format(data):
    """Found by test_parse_raises_only_value_error: the TTML reader let an XML ParseError, a KeyError and a
    NotImplementedError out, so a failed job was recorded as 'unclosed token: line 1, column 0' instead of the format sentence."""
    with pytest.raises(ValueError, match="unrecognised subtitle format"):
        parse(data, "ttml")
