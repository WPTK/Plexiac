"""Memory-weighted admission: one budget in megabytes decides how many FFmpeg processes run together.

A job states its estimated peak (`estimate_mb`, the one place that knows how big a process gets) before it starts.
It is admitted when the estimate fits in what is free and fewer than `max_jobs` run. The rules:

1. First come, first served: the job at the head of the line is admitted as soon as it fits.
2. A later job may start ahead of the head only when it fits now and the head has been passed fewer than `MAX_PASSES`
   times. After that nothing passes until the head runs, so a large job cannot starve: only completions happen, so the
   free memory only grows, and it fits at the latest when nothing else is running.
3. A small job (an estimate of `SMALL_JOB_MB` or less: a probe, a thumbnail of 1080p H.264 or smaller) may also use a reserve of
   that size above the budget, so it never waits behind large renders for memory they could not have used. Large
   jobs see exactly the budget; a small job takes nothing from them. The reserve is off while a job holds the whole
   budget, so nothing ever runs beside it.
4. A job larger than the whole budget is clamped to the budget: it waits until nothing else runs and then runs alone: nothing, small jobs included, starts beside it.
   It is never rejected for its size.
"""
from __future__ import annotations

import asyncio
import math
from collections import deque
from dataclasses import dataclass, field

from plexiac.media import chains
from plexiac.models import MediaFacts

MAX_PASSES = 3
DEFAULT_BUDGET_MB = 1100          # sum of the estimates of large jobs; they run about 1.3x the measured memory
SMALL_JOB_MB = 200                # a job this small may use this much more than the budget: a 1080p H.264 still or
                                  # clip (estimates 170, 200; an MP4 only up to
                                  # 480 x 270 out), 480p, a probe. Measured, not estimated: the gate caps the
                                  # FFmpeg processes at 1024 MiB together. Two 2160p SDR GIF passes at 2 threads (the
                                  # largest measured case, 416 MB each) take 832; an estimate of 200 is 1.2x (SAFETY) a
                                  # measured peak of at most 167, so the sum is at most 999, under 1024. 1080p HEVC and
                                  # HDR (estimates about 230 to 300) are over 200 and get no reserve

# --- the estimate ------------------------------------------------------------------------------------------------

BASE_MB = 90                      # a process with nothing decoded yet: libraries, filter graph, encoder state
POOL_FRAMES = 7.6                 # decoded frames held whatever the thread count (reference pictures, output queue)
FRAMES_PER_THREAD = 2.4           # frame threading keeps about this many more decoded frames per thread
TONEMAP_MB = 30                   # float buffers of the tone-map chain (it runs after the scale-down)
PLACEBO_MB_PER_MPIXEL = 61.5      # the libplacebo chain on the software Vulkan device replaces TONEMAP_MB. Measured
                                  # with start-up and without a decoder: one 2160p frame (8.3 Mpixel) peaked near 598
                                  # MB, one 1080p frame 196; less the 90 of BASE_MB that is 508 and 106, about 61 and 51
                                  # per Mpixel (shortcut: clips of several frames are not measured, they use the one-frame
                                  # figure; measure a 3-frame 2160p pass and add a per-frame term if it grows)
CAPTION_LAYER_MB_PER_MPIXEL = 11  # one timed caption layer, per megapixel of output: the decoded RGBA picture and what its
                                  # overlay holds. Measured with 12 layers: 7.4 to 9.6 MB each at 720 x 1280, 2.6 to 3.2 MB
                                  # at 720 x 406. The one static caption is already inside CLIP_MB
CLIP_MB = 25                      # an encode: encoder lookahead, overlay and frame-rate buffers
X264_MB_PER_MPIXEL = 210          # MP4 only: x264 holds its lookahead and thread frames at output size, which CLIP_MB
X264_COVERED_PIXELS = 480 * 270   # covers up to here. Measured, 1080p portrait to 720 x 1280: 349 MB at 2 threads and
                                  # 388 at 4; GIF and WebP of the same clip stay under 170
X264_MAX_THREADS = 4              # the MP4 encoder's own limit, whatever the setting. Uncapped, frame threads at output size
                                  # outran the estimate: 458 MB against 433 at 8 threads, 616 against 502 at 16. Capped:
                                  # 418 and 477 (the decoder and filters still use the set count, which the estimate has)
HW_MB_PER_MPIXEL = 10             # the VA-API driver and its surfaces, which the container is charged for. Measured on an
                                  # Intel chip, peak of the whole container against the processor path: +72 to +75 MB at
                                  # 2160p (8.3 Mpixel), +5 to +14 at 1080p. On top of the processor's figure, which stays,
                                  # because FFmpeg decodes in software when the chip refuses the format
DEINTERLACE_FRAMES = 3            # bwdif keeps the previous, current and next frame
SAFETY = 1.2                      # the model is fitted to measurements; estimates must not fall below them
BIG_FRAME_PIXELS = 2_500_000      # above this (more than 1440p) decoder threads are capped
BIG_FRAME_THREADS = 2             # 2160p: about 30% less memory than 4 threads for about 30% more time
TEN_BIT_LIKELY = frozenset({"hevc", "av1", "vp9"})
PROBE_MB = 40                     # ffprobe
SELFTEST_MB = 300                 # the start-up self-test: a software Vulkan device is its own heavy library


UNKNOWN_SIZE = (3840, 2160)       # a probe that reports no frame size is assumed to be the largest class


def frame_size(f: MediaFacts) -> tuple[int, int]:
    """The frame size to plan with: what the probe says, or 2160p when it says 0 (or nothing usable)."""
    return UNKNOWN_SIZE if _unknown_size(f) else (f.width, f.height)


def _unknown_size(f: MediaFacts) -> bool:
    return f.width <= 0 or f.height <= 0


def decoder_threads(f: MediaFacts, requested: int) -> int:
    """Decoder threads to use for `f`: frame threading holds one more decoded frame per thread, which at 2160p is
    the largest part of the process. Output is the same whatever the count."""
    width, height = frame_size(f)
    if width * height > BIG_FRAME_PIXELS:
        return min(requested, BIG_FRAME_THREADS)
    return requested


def frame_mb(width: int, height: int, ten_bit: bool) -> float:
    """One decoded 4:2:0 frame."""
    return width * height * 1.5 * (2 if ten_bit else 1) / 2**20


def estimate_mb(f: MediaFacts, *, kind: str, threads: int, placebo: bool = False, layers: int = 0,
                layer_pixels: int = 0, mp4_pixels: int = 0, hw: bool = False) -> int:
    """Peak resident megabytes of one FFmpeg process for `f`, over-estimated on purpose. The one place that knows.

    `kind` is "still" (one frame), "crop" (one keyframe) or "clip" (an encode, either GIF pass). Bit depth is not
    in `MediaFacts`: every HDR and Dolby Vision class is 10-bit, and so are HEVC, AV1 and VP9 files that say SDR
    (most 2160p SDR remuxes are; a real 2160p SDR file peaked 30% above the 8-bit estimate).

    `layers` is the number of timed caption layers of a clip (one per followed subtitle line); the single static
    caption is not counted, it is part of CLIP_MB. `layer_pixels` is one layer's size, the clip's output size. For 12
    layers of 720 x 1280 the term is 122 MB before the safety factor.

    `mp4_pixels` is the output size of an MP4 (x264) encode, 0 for everything else.

    `hw` is true when the command asks for hardware decoding.

    `placebo` is true when the libplacebo filter is in the chain: it replaces the tone-map term. For a 2160p
    10-bit file at 2 threads: (90 + 23.7 * (7.6 + 2.4 * 2) + 510) * 1.2 = 1074; real peak about 600 + 294 decoded.
    A placebo job on a frame over BIG_FRAME_PIXELS is raised to the whole budget, so it runs alone: beside the
    small-job reserve its real peak (892 + 167) would pass the 1024 MiB the container gate allows FFmpeg in total.
    """
    ten_bit = f.hdr != "SDR" or f.codec in TEN_BIT_LIKELY or _unknown_size(f)   # unknown: the largest class
    frame = frame_mb(*frame_size(f), ten_bit)
    total = BASE_MB + frame * (POOL_FRAMES + FRAMES_PER_THREAD * threads)
    if f.interlaced:
        total += DEINTERLACE_FRAMES * frame
    in_chain = (f.hdr in chains.TONEMAPPED or f.hdr == "DV5") and kind != "crop"
    if in_chain:
        total += PLACEBO_MB_PER_MPIXEL * math.prod(frame_size(f)) / 1e6 if placebo else TONEMAP_MB
    if kind == "clip":
        total += CLIP_MB + CAPTION_LAYER_MB_PER_MPIXEL * layers * layer_pixels / 1e6
        total += X264_MB_PER_MPIXEL * max(0, mp4_pixels - X264_COVERED_PIXELS) / 1e6
    if hw:
        total += HW_MB_PER_MPIXEL * math.prod(frame_size(f)) / 1e6
    got = math.ceil(total * SAFETY)
    if placebo and in_chain and math.prod(frame_size(f)) > BIG_FRAME_PIXELS:
        got = max(got, DEFAULT_BUDGET_MB)
    return got


# --- the budget --------------------------------------------------------------------------------------------------

@dataclass
class _Waiter:
    weight: int
    granted: bool = False
    passed: int = 0
    wake: asyncio.Event = field(default_factory=asyncio.Event)


class Admission:
    """The budget. `acquire` returns once the job may start; `release` hands its share back."""

    def __init__(self, budget_mb: int, max_jobs: int):
        if budget_mb < 1 or max_jobs < 1:
            raise ValueError("budget and job limit must be at least 1")
        self.budget_mb = budget_mb
        self.max_jobs = max_jobs
        self.used_mb = 0
        self.running = 0
        self.whole_budget = 0              # running jobs holding the whole budget (every oversize job is clamped to it)
        self.peak_mb = 0
        self._line: deque[_Waiter] = deque()

    def waiting(self) -> int:
        return len(self._line)

    def _fits(self, w: _Waiter) -> bool:
        reserve = SMALL_JOB_MB if w.weight <= SMALL_JOB_MB and not self.whole_budget else 0
        return self.running < self.max_jobs and self.used_mb + w.weight <= self.budget_mb + reserve

    def _grant(self, w: _Waiter) -> None:
        w.granted = True
        self.used_mb += w.weight
        self.running += 1
        self.whole_budget += w.weight >= self.budget_mb
        self.peak_mb = max(self.peak_mb, self.used_mb)
        w.wake.set()

    def _pump(self) -> None:
        """Admit what can start now, in the order the rules give."""
        while self._line:
            head = self._line[0]
            if self._fits(head):
                self._line.popleft()
                self._grant(head)
                continue
            if head.passed >= MAX_PASSES:
                return
            for w in list(self._line)[1:]:
                if self._fits(w):
                    self._line.remove(w)
                    head.passed += 1
                    self._grant(w)
                    break
            else:
                return

    async def acquire(self, weight_mb: int, stop: asyncio.Event) -> int:
        """Wait for a share of the budget. Returns the weight held (clamped to the budget); the caller must `release`
        it. Raises `asyncio.CancelledError` or returns early with no share when `stop` fires first: then it returns 0
        and nothing is held."""
        w = _Waiter(max(1, min(int(weight_mb), self.budget_mb)))
        self._line.append(w)
        self._pump()
        stopped = asyncio.ensure_future(stop.wait())
        woke = asyncio.ensure_future(w.wake.wait())
        try:
            await asyncio.wait({woke, stopped}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            self._abandon(w)
            raise
        finally:
            stopped.cancel()
            woke.cancel()
        if w.granted and not stop.is_set():
            return w.weight
        self._abandon(w)
        return 0

    def _abandon(self, w: _Waiter) -> None:
        """Leave the line, handing back a share that was granted but will not be used."""
        if w.granted:
            self.release(w.weight)
        else:
            with_line = w in self._line
            if with_line:
                self._line.remove(w)
                self._pump()

    def release(self, weight_mb: int) -> None:
        self.used_mb -= weight_mb
        self.running -= 1
        self.whole_budget -= weight_mb >= self.budget_mb
        self._pump()
