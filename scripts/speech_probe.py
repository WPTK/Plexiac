#!/usr/bin/env python3
"""Show what the speech program prints for one media file, using the reader's own two commands.

    python scripts/speech_probe.py <media file> [audio stream index]

It decodes the first ten minutes of the audio the way the speech reader does, hands it to the program the way the reader
does, and prints the exit code, standard output and the end of standard error. Then it repeats the run without the voice
filter, so a recording the filter drops can be told from one the program could not read. For the container job's log and
for finding out why a title came out empty; it changes nothing.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from plexiac.subtitles import speech


def show(title: str, argv: list[str], wav: bytes) -> None:
    done = subprocess.run(argv, input=wav, capture_output=True, timeout=600, check=False)
    print(f"--- {title}: exit {done.returncode}, {len(done.stdout)} bytes on standard output")
    print(done.stdout.decode("utf-8", "replace").strip()[:2000] or "(nothing)")
    print("    standard error, last lines:")
    for line in done.stderr.decode("utf-8", "replace").strip().splitlines()[-12:]:
        print("    " + line)


def main(argv: list[str]) -> int:
    path, index = Path(argv[1]), int(argv[2]) if len(argv) > 2 else 0
    ffmpeg = shutil.which("ffmpeg")
    audio = subprocess.run(speech.audio_command(ffmpeg, path, index, 0, None), capture_output=True, timeout=600, check=False)
    print(f"audio: exit {audio.returncode}, {len(audio.stdout)} bytes, {speech.wav_samples(audio.stdout) / speech.SAMPLE_RATE:.1f} s")
    command = speech.speech_command(2)
    show("the reader's command", command, audio.stdout)
    vad = command.index("--vad")
    show("the same without the voice filter", command[:vad] + command[vad + 3:], audio.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
