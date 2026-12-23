"""Read a picture subtitle track (Blu-ray PGS, DVD) as text: FFmpeg draws each subtitle picture, Tesseract reads it.

FFmpeg's own subtitle-to-video path gives one canvas-size frame where a subtitle appears and one blank frame where it
goes away, for every picture format, so there is no format parser here. The frames come through a pipe (raw gray, dark
text on white) with a `showinfo` line on stderr for each, which says when it was and how big it is. Each frame with ink
is cropped, and the crops are read 40 at a time by one Tesseract process (a list file, English data only). The result is
SRT bytes, so the parse, the write and the index are the ones every other reader uses.

Nothing is written beside the media: the crops and the list file of one batch live in a private temporary folder that
is removed when the batch is done. Every child process starts at low priority.
"""
from __future__ import annotations

import asyncio
import contextlib
import re
import shutil
import tempfile
import time
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from plexiac.media.admission import OCR_LARGE_MB, OCR_MB
from plexiac.media.chains import input_threads, output_threads
from plexiac.media.runner import ffmpeg_argv, spawn_low_priority
from plexiac.subtitles.extract import ExtractError
from plexiac.subtitles.select import is_english_code

BATCH = 40                       # crops per Tesseract process
BATCH_BYTES = 32 * 2**20         # and no more crop pixels than this held at once (40 full 4K crops would be 330 MB)
MAX_PIXELS = 4096 * 2304         # a subtitle canvas is as large as its video; anything bigger is not read
ORDINARY_PIXELS = 1920 * 1080    # a canvas up to this is read on the ordinary share of memory (`OCR_MB`)
PAD = 12                         # white margin around a crop, pixels
INK = 245                        # a pixel darker than this is part of a picture (the canvas is white after the graph)
SMALL_FRAME = 720                # a canvas shorter than this (DVD) is enlarged 2x before reading
NO_END_US = 4_000_000 * 1_000_000   # FFmpeg ends the last PGS event at 4294967295000 us: that means "no end"
FIXED_US = 4_000_000             # the length given to a cue with no end
GRAPH = ("format=yuva444p,extractplanes=y+a[y][a];[y][a]blend=all_expr=A*B/255,negate,format=gray,showinfo")
# `pts:` is in the filter's time base, which `showinfo` states once before the first frame ("config in time_base: 1/1000"):
# FFmpeg 7.1 builds give 1/1000000, others 1/1000. `pts_time:` is rounded text ("4.29497e+06") and cannot give microseconds
# back, so the time is the integer `pts:` scaled by the stated base.
_SHOWINFO_FRAME = re.compile(r"\bn:\s*\d+\s+pts:\s*(-?\d+)\b.*?\bs:(\d+)x(\d+)")
_SHOWINFO_BASE = re.compile(r"\bconfig in time_base:\s*(\d+)/(\d+)")
# A lone pipe where a capital I belongs ("| gotta go", "| can't"): three of the three mistakes measured on a DVD sample.
_LONE_PIPE = re.compile(r"(?<!\S)\|(?=$|\s|['’])")


class _LargeCanvas(Exception):
    """The track's canvas needs the large share of memory: the read starts again holding it."""


@dataclass(frozen=True)
class Frame:
    pts_us: int
    width: int
    height: int
    gray: bytes


# Seams: tests give fakes for both. `render(argv)` yields the frames of the track; `recognise(argv, threads)` returns
# the text Tesseract wrote to stdout.
Render = Callable[[list[str]], AsyncGenerator[Frame, None]]
Recognise = Callable[[list[str], int], Awaitable[str]]


def render_command(ffmpeg: str, path: Path, stream_index: int, readrate: float | None, threads: int) -> list[str]:
    """The FFmpeg command line (never a shell string). The media is only an input; the pictures go to stdout."""
    rate = ["-readrate", str(readrate)] if readrate is not None else []
    return ffmpeg_argv(ffmpeg, ["-loglevel", "info", "-nostats", *rate, *input_threads(threads), "-i", str(path),
                                "-filter_complex", f"[0:{stream_index}]{GRAPH}[v]", "-map", "[v]", "-an",
                                *output_threads(threads), "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray",
                                "pipe:1"])


def recognise_command(tesseract: str, list_file: Path) -> list[str]:
    return [tesseract, str(list_file), "stdout", "--psm", "6", "-l", "eng"]


async def render_frames(argv: list[str]) -> AsyncGenerator[Frame, None]:
    """Run FFmpeg and yield its frames in order. Frames and `showinfo` lines are one to one, so the n-th line describes
    the n-th frame. The process is stopped when the generator is closed, on an error or when the job is cancelled."""
    proc = await spawn_low_priority(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                    stderr=asyncio.subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None  # noqa: S101 - narrows an Optional for the type checker
    infos: asyncio.Queue[tuple[int, int, int] | None] = asyncio.Queue()
    tail: deque[str] = deque(maxlen=4)
    base = [1, 1_000_000]            # the time base as numerator, denominator; replaced by the line FFmpeg prints

    async def pump() -> None:
        try:
            async for raw in proc.stderr:  # pyright: ignore[reportOptionalIterable] - asserted above; not carried into the closure
                line = raw.decode(errors="replace")
                if "Parsed_showinfo" not in line:
                    tail.append(line.strip())
                elif found := _SHOWINFO_BASE.search(line):
                    if int(found[1]) and int(found[2]):
                        base[:] = [int(found[1]), int(found[2])]
                elif " n:" not in line:
                    continue         # the other lines showinfo prints (output config, colour description)
                elif found := _SHOWINFO_FRAME.search(line):
                    infos.put_nowait((int(found[1]) * 1_000_000 * base[0] // base[1], int(found[2]), int(found[3])))
                else:
                    raise ExtractError(f"could not read a showinfo line: {line.strip()[:120]}")
        finally:
            infos.put_nowait(None)   # the consumer always wakes, whatever ended the loop

    pumping = asyncio.create_task(pump())
    try:
        while (info := await infos.get()) is not None:
            pts, width, height = info
            if width * height > MAX_PIXELS:       # the size is the file's claim: check it before holding a frame that big
                raise ExtractError(f"a subtitle picture of {width}x{height} is larger than a 4K picture can be")
            try:
                gray = await proc.stdout.readexactly(width * height)
            except asyncio.IncompleteReadError as exc:
                raise ExtractError("ffmpeg stopped in the middle of a picture") from exc
            yield Frame(pts, width, height, gray)
        if pumping.done() and not pumping.cancelled() and (err := pumping.exception()):
            raise err
        if await proc.wait() != 0:
            raise ExtractError(f"ffmpeg exited with {proc.returncode}: {' '.join(tail)[-300:]}")
    finally:
        pumping.cancel()
        if proc.returncode is None:
            proc.kill()
        await asyncio.wait({pumping})
        await proc.communicate()      # read what is left: before 3.13 `wait()` hangs on a pipe nobody empties


async def run_tesseract(argv: list[str], threads: int) -> str:
    """Run Tesseract once and return what it printed. `OMP_THREAD_LIMIT` is how it is told how many threads to use;
    it is the whole environment of the child (the program is started by absolute path and nothing is read from ours)."""
    proc = await spawn_low_priority(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                    stderr=asyncio.subprocess.PIPE, env={"OMP_THREAD_LIMIT": str(threads)})
    try:
        out, err = await proc.communicate()
    except BaseException:
        proc.kill()
        await proc.communicate()
        raise
    if proc.returncode != 0:
        raise ExtractError(f"tesseract exited with {proc.returncode}: {err.decode(errors='replace').strip()[-300:]}")
    return out.decode("utf-8", errors="replace")


def crop_picture(frame: np.ndarray) -> np.ndarray | None:
    """The part of a frame (dark ink on white) that holds the subtitle, with a white margin, enlarged when the frame is
    small. None for a blank frame. Pure: a 2-D uint8 array in, a 2-D uint8 array out."""
    rows = np.flatnonzero((frame < INK).any(axis=1))
    if rows.size == 0:
        return None
    cols = np.flatnonzero((frame < INK).any(axis=0))
    box = frame[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]
    box = np.pad(box, PAD, constant_values=255)
    if frame.shape[0] < SMALL_FRAME:
        box = np.asarray(Image.fromarray(box).resize((box.shape[1] * 2, box.shape[0] * 2), Image.Resampling.LANCZOS))
    return box


def clean_text(page: str) -> str:
    """One page of Tesseract output as the cue's text: no blank lines, a lone pipe read for a capital I. Text with no
    letter or digit in it (a stray mark read from a note or a smudge) is no text."""
    lines = [_LONE_PIPE.sub("I", line.strip()) for line in page.splitlines()]
    text = "\n".join(line for line in lines if line)
    return text if re.search(r"[A-Za-z0-9]", text) else ""


def _stamp(us: int) -> str:
    ms = max(0, us) // 1000
    return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def write_srt(cues: list[tuple[int, int, str]]) -> bytes:
    """(start us, end us, text) as SRT, in the order given, numbered from 1; cues with no text are left out."""
    blocks = [f"{n}\n{_stamp(a)} --> {_stamp(b)}\n{text}\n" for n, (a, b, text) in
              enumerate(((a, b, t) for a, b, t in cues if t), 1)]
    return "\n".join(blocks).encode("utf-8")


@contextlib.contextmanager
def _scratch():
    """A private temporary folder for one batch, removed on the way out whatever happens."""
    folder = Path(tempfile.mkdtemp(prefix="ocr-"))
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


async def _recognise_batch(crops: list[np.ndarray], tesseract: str, recognise: Recognise, threads: int) -> list[str]:
    """One Tesseract process for the batch: the text of each crop, in order."""
    with _scratch() as folder:
        names = []
        for n, crop in enumerate(crops):
            name = folder / f"{n:03d}.png"
            Image.fromarray(crop).save(name)
            names.append(str(name))
        listing = folder / "list.txt"
        listing.write_text("\n".join(names) + "\n", encoding="utf-8")
        out = await recognise(recognise_command(tesseract, listing), threads)
    # Tesseract 5 prints a form feed between pages and none after the last; older releases printed one after every
    # page, which leaves one empty piece at the end.
    pages = out.split("\f")
    if len(pages) == len(crops) + 1 and not pages[-1].strip():
        pages.pop()
    if len(pages) != len(crops):
        raise ExtractError(f"tesseract read {len(pages)} pictures of {len(crops)}")
    return [clean_text(p) for p in pages]


async def read_track(path: Path, stream_index: int, opts: Any, *, ffmpeg: str, tesseract: str,
                     render: Render = render_frames, recognise: Recognise = run_tesseract,
                     sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, max_pixels: int = MAX_PIXELS,
                     clock: Callable[[], float] = time.monotonic) -> bytes:
    """The track as SRT bytes. Between batches it asks `opts.now()` what it may use: the threads for Tesseract follow
    the answer at once, and a slower read rate is kept by waiting, so the demuxer stalls on the pipe.
    shortcut: the wait is paced by subtitle time, not bytes read, so a track with few cues reads in bursts; upgrade
    to restarting FFmpeg at the last time with a new -readrate only if a real library shows it matters."""
    start = opts.now()
    argv = render_command(ffmpeg, path, stream_index, start.readrate, start.threads)
    cues: list[list] = []            # [start us, end us or None, text]
    batch: list[tuple[int, np.ndarray]] = []     # (index into cues, crop): frames are never keyed by their time
    open_cue: list | None = None
    marks = {"media": None, "wall": clock()}

    async def flush() -> None:
        if not batch:
            return
        now = opts.now()
        if now.readrate is not None and marks["media"] is not None:
            wait = (cues[batch[-1][0]][0] - marks["media"]) / 1e6 / now.readrate - (clock() - marks["wall"])
            if wait > 0:
                await sleep(wait)
        texts = await _recognise_batch([c for _, c in batch], tesseract, recognise, now.threads)
        for (i, _), text in zip(batch, texts, strict=True):
            cues[i][2] = text
        marks["media"], marks["wall"] = cues[batch[-1][0]][0], clock()
        batch.clear()

    last = b""
    async with contextlib.aclosing(render(argv)) as frames:     # closed here, so a cancelled read takes FFmpeg with it
        async for frame in frames:
            if frame.width * frame.height > max_pixels:
                raise _LargeCanvas
            if frame.gray == last:
                continue                 # FFmpeg repeats the picture on screen one tick before it changes: not a new cue
            last = frame.gray
            if open_cue is not None:
                open_cue[1] = frame.pts_us if frame.pts_us < NO_END_US else None
                open_cue = None
            if frame.pts_us >= NO_END_US or frame.pts_us < 0:
                continue
            crop = crop_picture(np.frombuffer(frame.gray, dtype=np.uint8).reshape(frame.height, frame.width))
            if crop is None:
                continue
            open_cue = [frame.pts_us, None, ""]
            cues.append(open_cue)
            batch.append((len(cues) - 1, crop))
            if len(batch) >= BATCH or sum(c.nbytes for _, c in batch) >= BATCH_BYTES:
                await flush()
    await flush()
    spans = [(a, b if b is not None and b > a else a + FIXED_US, text) for a, b, text in cues]
    return write_srt(spans)


async def read_pictures(deps: Any, path: Path, track: dict, opts: Any) -> bytes:
    """The reader the crawler runs for lane `ocr`. Only a track tagged English is ever read: the data installed is
    English, and reading another language with it would index nonsense."""
    if track.get("index") is None or not is_english_code(track.get("language")):
        raise ExtractError("The picture reader only reads a subtitle track tagged English.")
    ffmpeg, tesseract = shutil.which("ffmpeg"), shutil.which("tesseract")
    if ffmpeg is None:
        raise ExtractError("ffmpeg was not found on PATH")
    if tesseract is None:
        raise ExtractError("tesseract was not found on PATH")
    async def read(max_pixels: int) -> bytes:    # one share for the two programs: FFmpeg waits while Tesseract reads
        async with asyncio.timeout(opts.timeout_s):      # per run: waiting for memory is not counted
            return await read_track(path, int(track["index"]), opts, ffmpeg=ffmpeg, tesseract=tesseract,
                                    render=render_frames, recognise=run_tesseract,     # looked up now, for the tests
                                    max_pixels=max_pixels)

    # The canvas is known only from the first picture: a large one is dropped there and read again on the large share.
    try:
        return await opts.beside(OCR_MB, lambda: read(ORDINARY_PIXELS))
    except _LargeCanvas:
        return await opts.beside(OCR_LARGE_MB, lambda: read(MAX_PIXELS))
