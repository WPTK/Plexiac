"""The speech reader: audio in pieces, the program's lines stitched with offsets, and the job it runs in. The program is
faked (a `run` callable); the tests that need the real program skip when it is not installed and run in the container
job only."""
from __future__ import annotations

import json
import os
import re
import shutil
import struct
from pathlib import Path

import pytest

from plexiac import settings
from plexiac.crawler import readers
from plexiac.crawler.readers import ReadNow, ReadOpts
from plexiac.subtitles import speech
from plexiac.subtitles.parse import parse
from test_crawler_support import FakeDeps, add_item, add_library
from test_crawler_worker import make, running, states, until

RATE = speech.SAMPLE_RATE


def wav(seconds: float, tags: int = 0) -> bytes:
    """A WAV as FFmpeg writes it to a pipe: the data length is not known, so the header says so. `tags` is the size of
    the metadata (LIST) chunk FFmpeg copies from the file's own tags."""
    n = int(seconds * RATE) * 2
    header = (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16)
              + b"LIST" + struct.pack("<I", 4 + tags) + b"INFO" + bytes(tags) + b"data" + struct.pack("<I", 0xFFFFFFFF))
    return header + bytes(n)


class Fake:
    """Stands in for the two programs. `pieces` are the seconds of audio FFmpeg returns, one per start; `lines` the
    program's answer to each piece."""

    def __init__(self, pieces, lines, *, ffmpeg_code=0):
        self.pieces, self.lines, self.calls, self.ffmpeg_code = list(pieces), list(lines), [], ffmpeg_code

    async def __call__(self, argv, stdin, timeout_s):
        self.calls.append((argv, stdin, timeout_s))
        if argv[0] == speech.PROGRAM:
            return 0, self.lines.pop(0).encode(), b""
        if self.ffmpeg_code:
            return self.ffmpeg_code, b"", b"/m/Private Name.mkv: Invalid data found"
        return 0, wav(self.pieces.pop(0)), b""

    def of(self, which):
        return [c for c in self.calls if (c[0][0] == speech.PROGRAM) == (which == "program")]


def opts(timeout_s=1000.0, threads=2, readrate=None, live=None):
    return ReadOpts(readrate, timeout_s, threads, live)


async def go(fake, **kw):
    return await speech.transcribe(Path("/m/film.mkv"), 1, kw.pop("opts", opts()), run=fake, ffmpeg="ffmpeg")


def cues_of(srt: bytes):
    return [(c.start_ms, c.end_ms, c.text) for c in parse(srt, "srt")]


async def test_ten_minute_pieces_are_stitched_with_offsets():
    fake = Fake([600, 600, 125.5], ["[00:00:01.000 --> 00:00:03.500]   First line\n",
                                    "[00:09:59.000 --> 00:10:01.000]   Over the edge\n",
                                    "[00:00:02.000 --> 00:00:04.000]   Last words\n"])
    srt = await go(fake)
    got = cues_of(srt)
    assert [t for *_, t in got] == ["First line", "Over the edge", "Last words"]
    assert got[0][:2] == (1000, 3500)
    assert got[1][:2] == (600_000 + 599_000, 600_000 + 601_000)         # each piece restarts at zero: its start is added
    assert got[2][:2] == (1_200_000 + 2000, 1_200_000 + 4000)
    seeks = [c[0][c[0].index("-ss") + 1] for c in fake.of("ffmpeg")]
    assert seeks == ["0", "600", "1200"] and len(fake.of("program")) == 3


async def test_a_title_whose_audio_ends_inside_the_first_piece_is_one_piece():
    fake = Fake([30], ["[00:00:01.000 --> 00:00:02.000]   Hello\n"])
    assert [t for *_, t in cues_of(await go(fake))] == ["Hello"]
    assert len(fake.of("ffmpeg")) == 1


async def test_a_title_with_no_audio_left_ends_the_read_without_starting_the_program():
    fake = Fake([600, 0], ["[00:00:01.000 --> 00:00:02.000]   Hello\n"])
    await go(fake)
    assert len(fake.of("ffmpeg")) == 2 and len(fake.of("program")) == 1


async def test_cues_with_no_letters_are_dropped_and_a_piece_of_only_those_gives_no_text():
    music = "[00:00:00.000 --> 00:00:05.000]   ♪ ♪\n[00:00:05.000 --> 00:00:09.000]   ♪♪ 1 2 ...\n"
    assert await go(Fake([30], [music])) == b""
    mixed = music + "[00:00:09.000 --> 00:00:10.000]  ♪ Sing it ♪\n"
    assert [t for *_, t in cues_of(await go(Fake([30], [mixed])))] == ["♪ Sing it ♪"]


async def test_silence_gives_no_cues():
    assert await go(Fake([30], [""])) == b""


async def test_the_flags_come_from_the_experiment_and_the_voice_filter_is_always_on():
    fake = Fake([30], ["[00:00:01.000 --> 00:00:02.000]   Hello\n"])
    await go(fake, opts=opts(threads=2, readrate=4.0))
    (argv, stdin, _), = fake.of("program")
    assert argv[0] == "/usr/local/bin/whisper-cli" and argv[argv.index("-m") + 1] == "/opt/models/ggml-base.en-q5_1.bin"
    assert "-mc" not in argv                                      # no context reset: it made the program invent sentences
    assert argv[argv.index("-f") + 1] == "-" and stdin.startswith(b"RIFF")          # WAV on standard input, no audio file
    assert "--vad" in argv and argv[argv.index("-vm") + 1] == "/opt/models/ggml-silero-v5.1.2.bin"
    for flag, value in (("-nth", "0.6"), ("-lpt", "-1.0"), ("-et", "2.4"), ("-t", "2")):
        assert argv[argv.index(flag) + 1] == value
    assert "-sns" in argv and "-of" not in argv and not any(a.startswith("-o") for a in argv)
    (ffargv, _, _), = fake.of("ffmpeg")
    assert ffargv[ffargv.index("-readrate") + 1] == "4.0" and ffargv[-3:] == ["-f", "wav", "pipe:1"]
    assert ffargv[ffargv.index("-map") + 1] == "0:1" and "-vn" in ffargv and ffargv[ffargv.index("-ar") + 1] == "16000"
    assert ffargv.index("-ss") < ffargv.index("-threads") < ffargv.index("-i")        # seek options come first


async def test_the_pace_is_asked_again_before_every_piece():
    pace = iter([ReadNow(None, 2), ReadNow(3.0, 1), ReadNow(3.0, 1)])
    fake = Fake([600, 600, 10], ["", "", ""])
    await go(fake, opts=opts(live=lambda: next(pace)))
    threads = [c[0][c[0].index("-t") + 1] for c in fake.of("program")]
    rates = ["-readrate" in c[0] and c[0][c[0].index("-readrate") + 1] for c in fake.of("ffmpeg")]
    assert threads == ["2", "1", "1"] and rates == [False, "3.0", "3.0"]


async def test_the_whole_read_stops_at_its_time_limit():
    with pytest.raises(TimeoutError):
        await go(Fake([30], [""]), opts=opts(timeout_s=0.0))


async def test_a_failed_decode_is_an_error_that_does_not_carry_the_file_path():
    with pytest.raises(speech.SpeechError) as e:
        await speech.transcribe(Path("/m/Private Name.mkv"), 1, opts(), run=Fake([], [], ffmpeg_code=1), ffmpeg="ffmpeg")
    assert "Private Name" not in str(e.value) and "<input>" in str(e.value)


async def test_the_reader_needs_the_audio_stream_the_sync_recorded():
    with pytest.raises(speech.SpeechError, match="audio"):
        await speech.read_speech(None, Path("/m/a.mkv"), {"audio_index": None}, opts())


def test_the_reader_is_in_the_table_and_the_switch_can_be_turned_on(monkeypatch):
    monkeypatch.setattr(speech, "installed", lambda: True)
    assert readers.READERS["speech"] is speech.read_speech and "speech" in readers.readers_available()


def test_the_switch_reads_not_in_this_version_when_the_program_or_a_model_is_missing(con, monkeypatch):
    monkeypatch.setattr(speech, "installed", lambda: False)
    assert "speech" not in readers.readers_available()
    with pytest.raises(ValueError, match="cannot read titles this way yet"):
        settings.set(con, "read_speech", True)


def test_installed_needs_the_program_and_both_models(tmp_path, monkeypatch):
    files = [tmp_path / n for n in ("program", "model", "vad")]
    for name, f in zip(("PROGRAM", "MODEL", "VAD_MODEL"), files, strict=True):
        monkeypatch.setattr(speech, name, str(f))
    assert not speech.installed()
    for f in files:
        f.write_bytes(b"x")
    assert speech.installed()
    files[2].unlink()
    assert not speech.installed()


@pytest.mark.parametrize("tags", [0, 4, 600, 5000])
def test_a_wav_with_long_metadata_still_counts_its_samples(tags):
    assert speech.wav_samples(wav(3, tags)) == 3 * RATE


async def test_a_title_with_long_metadata_is_read_not_called_silent():
    class Tagged(Fake):
        async def __call__(self, argv, stdin, timeout_s):
            code, out, err = await Fake.__call__(self, argv, stdin, timeout_s)
            return code, (wav(5, 600) if argv[0] != speech.PROGRAM else out), err

    tagged = Tagged([5], ["[00:00:01.000 --> 00:00:02.000]   Heard.\n"])
    srt = await go(tagged)
    assert cues_of(srt) and len(tagged.of("program")) == 1


async def test_output_the_reader_cannot_parse_is_an_error_not_silence():
    with pytest.raises(speech.SpeechError, match="unexpected"):
        await go(Fake([30], ["Hello there, no timestamps.\n"]))


async def test_every_process_the_reader_starts_goes_through_the_low_priority_helper(monkeypatch):
    started = []

    class Proc:
        returncode = 0

        async def communicate(self, data=None):
            return b"out", b""

    async def fake_spawn(*argv, **kw):
        started.append((argv, kw))
        return Proc()
    monkeypatch.setattr(speech, "spawn_low_priority", fake_spawn)
    assert await speech.run_process(["ffmpeg", "-x"], None, 5) == (0, b"out", b"")
    assert await speech.run_process(["whisper-cli"], b"data", 5) == (0, b"out", b"")
    assert [a for a, _ in started] == [("ffmpeg", "-x"), ("whisper-cli",)] and "low_priority" not in started[0][1]


# ---- the job -----------------------------------------------------------------------------------------------------

def speech_item(con, lib, title, **kw):
    item = add_item(con, lib, title, lane="speech", state="none", **kw)
    con.execute("UPDATE item SET media = ? WHERE id = ?", (json.dumps({"file": "/m/s.mkv", "audio_index": 3}), item))
    return item


class Heard:
    def __init__(self, text="[00:00:01.000 --> 00:00:02.000]   We have spoken.\n"):
        self.calls, self.text, self.running, self.peak = [], text, 0, 0

    async def __call__(self, deps, path, track, opts):
        self.calls.append((track, opts))
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            return speech.to_srt(speech.cues_from_output(self.text))
        finally:
            self.running -= 1


async def test_a_title_with_no_subtitles_is_transcribed_when_the_setting_is_on(con, tmp_path, monkeypatch):
    lib = add_library(con)
    item = speech_item(con, lib, "Spoken")
    heard = Heard()
    monkeypatch.setitem(readers.READERS, "speech", heard)
    settings.set(con, "read_speech", True)
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await until(lambda: fake.indexed == [item])
    db = tmp_path / "plexiac.db"
    assert states(db, "item", "sub_state")[item] == "indexed" and states(db, "item", "sub_source")[item] == "speech"
    assert states(db)[item] == "done"
    assert heard.calls[0][0]["audio_index"] == 3                      # the worker hands the reader the recorded stream
    assert "speech" in json.loads(states(db, "item", "sub_detail")[item])["reason"]


async def test_speech_reading_is_off_by_default_and_jobs_wait(con, tmp_path, monkeypatch):
    lib = add_library(con)
    item = speech_item(con, lib, "Spoken")
    heard = Heard()
    monkeypatch.setitem(readers.READERS, "speech", heard)
    assert settings.get(con, "read_speech") is False
    async with running(make(tmp_path / "plexiac.db", FakeDeps())):
        import asyncio
        await asyncio.sleep(0.3)
    assert heard.calls == [] and states(tmp_path / "plexiac.db")[item] == "pending"


async def test_only_one_speech_job_runs_at_a_time(con, tmp_path, monkeypatch):
    lib = add_library(con)
    for n in range(3):
        speech_item(con, lib, f"S{n}")
    heard = Heard()
    monkeypatch.setitem(readers.READERS, "speech", heard)
    settings.set(con, "read_speech", True)
    settings.set(con, "reading_pace", "fast")
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await until(lambda: len(fake.indexed) == 3)
    assert heard.peak == 1


async def test_a_title_with_only_music_keeps_its_label_and_is_not_read_again(con, tmp_path, monkeypatch):
    lib = add_library(con)
    item = speech_item(con, lib, "Music only")
    monkeypatch.setitem(readers.READERS, "speech", Heard("[00:00:00.000 --> 00:00:05.000]   ♪ ♪\n"))
    settings.set(con, "read_speech", True)
    async with running(make(tmp_path / "plexiac.db", FakeDeps(cues=[]))):
        await until(lambda: states(tmp_path / "plexiac.db")[item] == "done")
    db = tmp_path / "plexiac.db"
    assert states(db, "item", "sub_state")[item] == "none" and states(db, "item", "sub_source")[item] is None


# ---- the real program (container job only) -----------------------------------------------------------------------

real = pytest.mark.skipif(not (speech.installed() and shutil.which("ffmpeg")),
                          reason="the speech program and its models are only in the built image")


@real
async def test_real_whisper_hears_nothing_in_silence(tmp_path):
    """No recorded speech is kept in the repository, so the real program is checked on silence made here: the voice
    filter must give no text at all (without it the program invents lines over silence)."""
    import subprocess
    clip = tmp_path / "silence.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                    "-t", "20", "-c:a", "aac", str(clip)], check=True)
    srt = await speech.transcribe(clip, 0, opts(timeout_s=300))
    assert srt == b""



SAMPLE = os.environ.get("PLEXIAC_SPEECH_SAMPLE")        # a WAV of recorded English speech, handed in by the container job


@real
@pytest.mark.skipif(not SAMPLE, reason="no recorded speech was handed in (PLEXIAC_SPEECH_SAMPLE)")
async def test_real_whisper_writes_the_words_of_recorded_speech(tmp_path):
    """The whole path on a real voice: FFmpeg decodes the audio of a media file, the program hears it through the voice
    filter and prints timed lines, and those lines come back as SRT. The recording is the eleven-second public-domain
    speech that ships with the speech program's source; the container job takes it from the build stage."""
    import subprocess
    clip = tmp_path / "speech.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", SAMPLE, "-c:a", "aac", "-b:a", "96k", str(clip)],
                   check=True)
    cues = parse(await speech.transcribe(clip, 0, opts(timeout_s=600)), "srt")
    heard = re.sub(r"[^a-z ]", "", " ".join(c.text for c in cues).lower())
    assert "ask not what your country can do for you" in heard, heard
    assert cues and cues[0].start_ms < 3000 and cues[-1].end_ms <= 12_000, [(c.start_ms, c.end_ms) for c in cues]
