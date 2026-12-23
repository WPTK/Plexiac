#!/usr/bin/env python3
"""Show what the speech program prints for one media file, using the reader's own two commands.

    python scripts/speech_probe.py <media file> [audio stream index]

It decodes the first ten minutes of the audio the way the speech reader does, hands it to the program the way the reader
does, and prints the exit code, standard output and the end of standard error. Then it repeats the run twice: without
the voice filter, so a recording the filter drops can be told from one the program could not read, and with the header
FFmpeg writes on a pipe (both lengths "unknown") in place of the reader's own, which is why the reader writes its own.
For the container job's log and for finding out why a title came out empty; it changes nothing.

The media file has to be one the app would read (Matroska, MP4 and so on): a bare audio file is refused by the same
guard that refuses it in the app.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from plexiac.subtitles import speech

UNKNOWN = b"\xff\xff\xff\xff"


def show(title: str, argv: list[str], wav: bytes) -> None:
    done = subprocess.run(argv, input=wav, capture_output=True, timeout=600, check=False)  # noqa: S603 - argument list built by our own code, no shell
    print(f"--- {title}: exit {done.returncode}, {len(done.stdout)} bytes on standard output")
    print(done.stdout.decode("utf-8", "replace").strip()[:2000] or "(nothing)")
    print("    standard error, last lines:")
    for line in done.stderr.decode("utf-8", "replace").strip().splitlines()[-12:]:
        print("    " + line)


def main(argv: list[str]) -> int:
    path, index = Path(argv[1]), int(argv[2]) if len(argv) > 2 else 0
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    audio = subprocess.run(speech.audio_command(ffmpeg, path, index, 0, None), capture_output=True, timeout=600, check=False)  # noqa: S603 - argument list built by our own code, no shell
    print(f"audio: exit {audio.returncode}, {len(audio.stdout)} bytes, {len(audio.stdout) / 2 / speech.SAMPLE_RATE:.1f} s")
    if audio.returncode != 0 or not audio.stdout:
        print("    " + audio.stderr.decode("utf-8", "replace").strip()[-600:])
        return 1
    wav = speech.wav_of(audio.stdout)
    command = speech.speech_command(2)
    show("the reader's command", command, wav)
    vad = command.index("--vad")
    show("the same without the voice filter", command[:vad] + command[vad + 3:], wav)
    show("the reader's command, header lengths as FFmpeg pipes them", command, wav[:4] + UNKNOWN + wav[8:40] + UNKNOWN + wav[44:])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
