"""The isolated subtitle reader: one kept process, a hard time limit, a bounded input and a bounded answer."""
from __future__ import annotations

import sys
import time

import psutil
import pytest

from plexiac.subtitles import isolated
from plexiac.subtitles.isolated import ParseWorker, ReaderFailed, ReaderStopped, TooLarge

SRT = b"1\n00:00:01,000 --> 00:00:02,000\nHello there\n\n2\n00:00:03,000 --> 00:00:04,000\nGeneral Kenobi\n"


@pytest.fixture
def make():
    made: list[ParseWorker] = []

    def build(target: str, limit_s: float = 5.0, **kw) -> ParseWorker:
        w = ParseWorker(target, limit_s=limit_s, **kw)
        made.append(w)
        return w
    yield build
    for w in made:
        w.close()


def gone(pid: int) -> bool:
    return not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE


def test_the_real_reader_gives_the_same_cues_as_a_call_in_this_process(make):
    from plexiac.subtitles.parse import parse
    w = make("plexiac.subtitles.parse:parse")
    assert w.parse(SRT, "srt") == parse(SRT, "srt")
    assert w.parse(SRT, None, strip_sdh=True) == parse(SRT, None, strip_sdh=True)


def test_one_process_serves_many_files(make):
    w = make("hang_readers:echo")
    assert w.parse(b"abc", "srt", strip_sdh=True)[0].text == "3 srt True"
    pid = w.pid
    for _ in range(5):
        w.parse(b"x")
    assert w.pid == pid


def test_not_a_known_format_is_still_a_value_error(make):
    with pytest.raises(ValueError, match="unrecognised subtitle format"):
        make("hang_readers:not_found").parse(b"x")


def test_any_other_error_comes_back_as_a_plain_sentence_and_keeps_the_kind_for_the_log(make):
    w = make("hang_readers:broken")
    with pytest.raises(ReaderFailed) as caught:
        w.parse(b"x")
    assert str(caught.value) == "the file is damaged."
    assert caught.value.kind == "KeyError"
    assert w.parse.__self__ is w and isolated.ReaderFailed.__mro__[1] is isolated.SubtitleReadError


def test_a_reader_that_never_returns_is_stopped_at_the_limit_and_the_next_file_still_works(make):
    w = make("hang_readers:spin", limit_s=1.0)
    t0 = time.monotonic()
    with pytest.raises(ReaderStopped, match="took too long"):
        w.parse(b"x")
    assert 0.9 < time.monotonic() - t0 < 4.0
    assert w.pid is None


def test_the_stopped_process_is_gone_and_a_new_one_serves_the_next_file(make):
    w = make("hang_readers:spin", limit_s=1.0)
    with pytest.raises(ReaderStopped):
        w.parse(b"x")
    # the hanging target is wrong for the next call, so check the replacement with the same worker object but another target
    first = w.last_pid
    assert first is not None and gone(first)
    w.target = "hang_readers:echo"
    assert w.parse(b"x")[0].text.startswith("1 ")
    assert w.pid != first
    pid = w.pid
    w.close()
    assert gone(pid)


def test_a_reader_that_dies_is_a_failure_and_is_replaced(make):
    w = make("hang_readers:dies")
    with pytest.raises(ReaderFailed, match="stopped"):
        w.parse(b"x")
    w.target = "hang_readers:echo"
    assert w.parse(b"x")


def test_a_file_over_the_size_limit_is_refused_before_anything_is_sent(make):
    w = make("hang_readers:echo")
    with pytest.raises(TooLarge, match="too large"):
        w.parse(b"x" * (isolated.MAX_INPUT_BYTES + 1))
    assert w.pid is None
    assert w.parse(b"x" * isolated.MAX_INPUT_BYTES)


def test_an_answer_over_the_limit_is_refused_and_the_process_replaced(make):
    w = make("hang_readers:huge_answer")
    with pytest.raises(ReaderFailed, match="too large"):
        w.parse(b"x")
    assert w.pid is None


def test_the_reader_cannot_open_a_connection_or_start_a_program(make):
    for target in ("hang_readers:open_a_socket", "hang_readers:start_a_program"):
        with pytest.raises(ReaderFailed) as caught:
            make(target).parse(b"x")
        assert caught.value.kind == "PermissionError"
        assert "Error" not in str(caught.value)


def test_a_target_that_cannot_be_imported_is_a_failure_not_a_hang(make):
    with pytest.raises(ReaderFailed, match="could not start"):
        make("no_such_module_here:parse").parse(b"x")


def test_the_traced_call_reports_its_peak_memory(make):
    w = make("hang_readers:hungry")
    cues, peak = w.run(b"x", None, False, trace=True)
    assert cues and peak > 30 * 2**20
    assert w.run(b"x", None, False)[1] is None


def test_a_slow_but_finishing_call_is_not_stopped(make):
    assert make("hang_readers:sleepy", limit_s=3.0).parse(b"x")[0].text == "slow but fine"


def test_the_process_is_not_given_the_open_handles_of_the_server(make, tmp_path):
    keep = tmp_path / "held.txt"
    with keep.open("w") as held:
        w = make("hang_readers:echo")
        w.parse(b"x")
        pid = w.pid
        child_files = {Path(f.path).name for f in psutil.Process(pid).open_files()}
        assert held.name and "held.txt" not in child_files


from pathlib import Path  # noqa: E402


def test_a_large_typeset_subtitle_file_is_still_read(make):
    """A typeset ASS sidecar of several MB is a real file that earlier versions indexed; reading it again must work."""
    head = ("[Script Info]\nScriptType: v4.00+\n\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    line = "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\pos(640,360)\\blur0.6\\bord2\\c&H1A2B3C&}Sign\n"
    data = (head + line * (5 * 2**20 // len(line) + 1)).encode()
    assert len(data) > 5 * 2**20
    cues = make("plexiac.subtitles.parse:parse").parse(data, "ass")
    assert [c.text for c in cues] == ["Sign"]


def test_the_kept_reader_holds_nothing_of_the_last_file_while_it_waits(make):
    w = make("hang_readers:what_is_kept")
    w.parse(b"x" * 1000)
    time.sleep(0.6)
    assert w.parse(b"y")[0].text == "kept:"


def test_a_larger_file_is_given_more_time(make):
    w = make("hang_readers:sleepy", limit_s=0.2)          # the reader takes 0.4 s
    assert w.parse(b"x" * 2**20)[0].text == "slow but fine"


@pytest.mark.skipif(sys.platform == "win32", reason="the address-space limit is Linux only, as the image is")
def test_a_file_that_needs_too_much_memory_fails_as_too_large_and_the_next_file_still_works(make):
    w = make("hang_readers:allocates")
    with pytest.raises(TooLarge, match="too large"):
        w.parse(b"x")
    assert w.pid is None
    w.target = "hang_readers:echo"
    assert w.parse(b"x")


def test_the_largest_file_of_short_lines_is_read_within_the_memory_limit(make):
    head = ("[Script Info]\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    lines, size, i = [head], len(head), 0
    while size < isolated.MAX_INPUT_BYTES - 100:
        lines.append(f"Dialogue: 0,0:{i // 6000 % 60:02d}:{i // 100 % 60:02d}.{i % 100:02d},0:59:59.00,,,0,0,0,,w{i}\n")
        size += len(lines[-1])
        i += 1
    cues = make("plexiac.subtitles.parse:parse").parse("".join(lines).encode(), "ass")
    assert len(cues) > 200_000
