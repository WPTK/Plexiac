"""Read the speech of a title that has no subtitles at all, with a speech-to-text program built into the image.

FFmpeg decodes one audio stream to 16 kHz mono samples, ten minutes at a time, and hands each piece to `whisper-cli` on
its standard input as WAV; the program answers with SRT on its standard output. The pieces are stitched with
their offsets and returned as SRT bytes, so the parse, the write and the index are the ones every other reader uses.
No audio file is written and memory does not grow with the length of the title (one piece is about 19 MB).

The program and its two model files are put in the image at build time, at the fixed places below. Nothing is
downloaded when the app runs, and nothing is configurable: voice-activity filtering is always on, because without it
the program invents sentences over music and noise (measured).
"""
from __future__ import annotations

import asyncio
import re
import shutil
import struct
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from plexiac.media.admission import AUDIO_MB, SPEECH_MB
from plexiac.media.chains import input_threads, output_threads
from plexiac.media.runner import communicate_tail, ffmpeg_argv, spawn_low_priority

if TYPE_CHECKING:       # the table in crawler/readers.py imports this module, so this one cannot import it back
    from plexiac.crawler.readers import ReadNow, ReadOpts

PROGRAM = "/usr/local/bin/whisper-cli"
MODEL = "/opt/models/ggml-base.en-q5_1.bin"
VAD_MODEL = "/opt/models/ggml-silero-v5.1.2.bin"

PIECE_S = 600                 # seconds of audio handed to the program at once
SAMPLE_RATE = 16000
# Quality flags, from the experiment that chose them: no speech above 0.6 probability of silence, drop lines whose
# average log-probability is under -1.0 or whose compression ratio is over 2.4, suppress non-speech tokens. The default
# context stays (`-mc 0` made the program invent sentences over music and misspell a name), and the voice filter is on.
QUALITY = ["-sns", "-nth", "0.6", "-lpt", "-1.0", "-et", "2.4", "--vad", "-vm", VAD_MODEL]

# (argv, standard input or None, seconds allowed) -> (exit code, standard output, standard error). A test hands in a fake.
Run = Callable[[list[str], bytes | None, float], Awaitable[tuple[int, bytes, bytes]]]


class SpeechError(RuntimeError):
    """FFmpeg or the speech program is missing or failed."""


def installed() -> bool:
    """Whether the program and both model files are in this install. The Settings switch reads this, so a version
    without them shows 'not in this version yet' instead of failing every job."""
    return all(Path(p).is_file() for p in (PROGRAM, MODEL, VAD_MODEL))


def audio_command(ffmpeg: str, path: Path, audio_index: int, start_s: int, readrate: float | None) -> list[str]:
    """One piece of the audio as bare samples on stdout (16-bit, one channel, SAMPLE_RATE). The media is only an input.
    Seek options come before the thread count."""
    rate = ["-readrate", str(readrate)] if readrate is not None else []
    return ffmpeg_argv(ffmpeg, [*rate, "-ss", str(start_s), "-t", str(PIECE_S), *input_threads(1), "-i", str(path),
                                "-map", f"0:{audio_index}", "-vn", "-sn", "-ar", str(SAMPLE_RATE), "-ac", "1",
                                "-c:a", "pcm_s16le", *output_threads(1), "-f", "s16le", "pipe:1"])


def speech_command(threads: int) -> list[str]:
    """The program reading WAV from stdin and writing SRT to stdout (`-np`: nothing else is printed). `-of - -osrt` is
    what makes it answer at all: with its input on stdin the program prints no lines as it goes, and writes only the
    output forms it is asked for, to stdout when the output name is `-`. No file is written."""
    return [PROGRAM, "-m", MODEL, "-f", "-", "-of", "-", "-osrt", "-t", str(max(1, threads)), "-np", *QUALITY]


async def run_process(argv: list[str], stdin: bytes | None, timeout_s: float) -> tuple[int, bytes, bytes]:
    """The one place the reader starts a process: below normal priority, killed on timeout and on cancellation."""
    proc = await spawn_low_priority(*argv, stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE,
                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(communicate_tail(proc, stdin), timeout_s)
    except BaseException:
        proc.kill()
        await communicate_tail(proc)  # reap it and close its pipes
        raise
    return proc.returncode if proc.returncode is not None else -1, out, err


def wav_of(pcm: bytes) -> bytes:
    """The samples FFmpeg sent, as a complete WAV. The header is written here, with both of its lengths, and not by
    FFmpeg: on a pipe FFmpeg cannot go back to fill the lengths in and writes "unknown" in their place. This way the
    count of samples is exact and the program is handed a plain, complete file."""
    pcm = pcm[:len(pcm) - len(pcm) % 2]
    fmt = struct.pack("<IHHIIHH", 16, 1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16)
    return b"".join((b"RIFF", struct.pack("<I", 36 + len(pcm)), b"WAVEfmt ", fmt, b"data", struct.pack("<I", len(pcm)), pcm))


_TIMES = re.compile(r"(\d+):(\d\d):(\d\d)[.,](\d{3}) --> (\d+):(\d\d):(\d\d)[.,](\d{3})$")


def _ms(h: str, m: str, s: str, ms: str) -> int:
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(ms)


def cues_from_output(text: str) -> list[tuple[int, int, str]]:
    """(start ms, end ms, text) for each block of the program's SRT: a number, a line of times, then the words up to
    the next empty line. A block with no letter in it (the music notes the program writes over music) is not speech and
    is dropped."""
    cues = []
    lines = [line.strip() for line in text.splitlines()]
    for at, line in enumerate(lines):
        m = _TIMES.match(line)
        if not m:
            continue
        end = next((n for n in range(at + 1, len(lines)) if not lines[n]), len(lines))
        words = " ".join(" ".join(lines[at + 1:end]).split())
        if any(c.isalpha() for c in words):
            cues.append((_ms(*m.group(1, 2, 3, 4)), _ms(*m.group(5, 6, 7, 8)), words))
    return cues


def _stamp(ms: int) -> str:
    s, ms = divmod(ms, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def to_srt(cues: list[tuple[int, int, str]]) -> bytes:
    return "".join(f"{n}\n{_stamp(a)} --> {_stamp(b)}\n{t}\n\n" for n, (a, b, t) in enumerate(cues, 1)).encode("utf-8")


def _tail(err: bytes, path: Path) -> str:
    text = err.decode(errors="replace").strip()[-300:]
    return text.replace(str(path), "<input>").replace(str(path).replace("\\", "/"), "<input>")


async def transcribe(path: Path, audio_index: int, opts: ReadOpts, *, run: Run = run_process,
                     ffmpeg: str | None = None) -> bytes:
    """The speech of one audio stream as SRT bytes (empty when no speech was heard). Between pieces the pace is asked
    again (`opts.now()`), so a stream that starts meanwhile slows the next piece at once. The programs together may run
    for `opts.timeout_s` (TimeoutError); waiting for memory, and a run stopped to free it, are not counted."""
    ffmpeg = ffmpeg or shutil.which("ffmpeg")
    if ffmpeg is None:
        raise SpeechError("ffmpeg was not found on PATH")
    left = opts.timeout_s

    async def child(weight_mb: int, command: Callable[[ReadNow], list[str]],
                    stdin: bytes | None) -> tuple[int, bytes, bytes]:
        nonlocal left

        async def once() -> tuple[tuple[int, bytes, bytes], float]:
            if left <= 0:
                raise TimeoutError("speech reading took too long")
            argv = command(opts.now())      # the pace of the moment it starts, after any wait
            began = time.monotonic()
            return await run(argv, stdin, left), time.monotonic() - began

        result, took = await opts.beside(weight_mb, once)
        left -= took
        return result

    cues: list[tuple[int, int, str]] = []
    start = 0
    while True:
        code, pcm, err = await child(
            AUDIO_MB, lambda now, start=start: audio_command(ffmpeg, path, audio_index, start, now.readrate), None)
        if code != 0:
            raise SpeechError(f"ffmpeg exited with {code}: {_tail(err, path)}")
        samples = len(pcm) // 2
        if samples == 0:
            break
        wav = wav_of(pcm)
        del pcm
        code, out, err = await child(SPEECH_MB, lambda now: speech_command(now.threads), wav)
        del wav
        if code != 0:
            raise SpeechError(f"the speech program exited with {code}: {_tail(err, path)}")
        text = out.decode("utf-8", "replace")
        found = cues_from_output(text)
        if text.strip() and not any(_TIMES.match(ln.strip()) for ln in text.splitlines()):
            raise SpeechError("the speech program printed output in an unexpected form")   # never read as silence
        cues += [(a + start * 1000, b + start * 1000, t) for a, b, t in found]
        if samples < (PIECE_S - 1) * SAMPLE_RATE:         # a short piece is the last one
            break
        start += PIECE_S
    return to_srt(cues)


async def read_speech(deps: Any, path: Path, track: dict, opts: ReadOpts) -> bytes:
    """The reader the crawler runs for a speech job. `track` carries `audio_index`, the stream the sync chose."""
    audio_index = track.get("audio_index")
    if not isinstance(audio_index, int):
        raise SpeechError("no English audio stream was recorded for this title")
    return await transcribe(path, audio_index, opts)


read_speech.installed = lambda: installed()         # type: ignore[attr-defined]  (the table in crawler/readers.py reads it)
