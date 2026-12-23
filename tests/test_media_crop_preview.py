"""A preview never waits for black-bar detection; an accurate still does (and detection is cheap)."""
from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from plexiac.media import frames, probe
from plexiac.media.runner import Runner
from test_media_frames import make_ctx
from test_media_probe import H264, make_source

pytestmark = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]


@pytest.fixture(scope="module")
def letterbox(tmp_path_factory) -> Path:
    return make_source(tmp_path_factory.mktemp("lb") / "lb.mp4", "-vf", "scale=320:160,setsar=1,pad=320:240:0:40:black",
                       *H264, "-g", "25")


class Counting(Runner):
    """Counts the crop-detection samples that ran."""

    def __init__(self) -> None:
        super().__init__(workers=3)
        self.samples = 0

    async def run(self, args, **kwargs):
        if any("cropdetect" in a for a in args):
            self.samples += 1
        return await super().run(args, **kwargs)


@pytest.fixture
def gated(monkeypatch):
    """Detection waits until the test opens the gate, and counts how often it was started."""
    gate, calls = asyncio.Event(), []
    real = probe.detect_crop

    async def wait_then_detect(runner, f):
        calls.append(f.fingerprint)
        await gate.wait()
        return await real(runner, f)
    monkeypatch.setattr(probe, "detect_crop", wait_then_detect)
    return gate, calls


def stored(ctx) -> str | None:
    con = ctx.connect()
    try:
        row = con.execute("SELECT crop FROM probe WHERE item_id = 1").fetchone()
        return row["crop"] if row else None
    finally:
        con.close()


async def settle(ctx) -> None:
    task = ctx.crops._task
    if task is not None:
        await asyncio.wait({task})


async def test_a_preview_of_an_unprobed_item_returns_before_any_sample_runs(tmp_path, letterbox, gated) -> None:
    gate, _ = gated
    runner = Counting()
    ctx, item = make_ctx(tmp_path, letterbox, auto_crop=True, runner=runner)
    preview = await frames.still(ctx, item, 4000, height=100, accurate=False)    # detection is held at the gate
    assert (preview.width, preview.height) == (134, 100)                      # the full 4:3 frame: no crop yet
    assert runner.samples == 0 and stored(ctx) is None
    gate.set()
    await settle(ctx)                                                         # the background detection
    assert runner.samples == probe.CROP_SAMPLES and stored(ctx) == "320:160:0:40"
    accurate = await frames.still(ctx, item, 4000, height=100)
    assert (accurate.width, accurate.height) == (200, 100)                    # the later accurate still has the crop
    assert runner.samples == probe.CROP_SAMPLES                               # and did not detect again
    again = await frames.still(ctx, item, 4000, height=100, accurate=False)
    assert (again.width, again.height) == (200, 100) and again.path != preview.path   # a preview now uses the stored crop


async def test_a_still_that_asks_to_wait_waits_for_detection(tmp_path, letterbox) -> None:
    runner = Counting()
    ctx, item = make_ctx(tmp_path, letterbox, auto_crop=True, runner=runner)
    result = await frames.still(ctx, item, 4000, height=100, wait_for_crop=True)
    assert (result.width, result.height) == (200, 100) and runner.samples == probe.CROP_SAMPLES


async def test_a_strip_of_previews_starts_one_detection(tmp_path, letterbox, gated) -> None:
    gate, calls = gated
    runner = Counting()
    ctx, item = make_ctx(tmp_path, letterbox, auto_crop=True, runner=runner)
    await frames.strip(ctx, item, 5000, count=5, span_ms=2000)
    gate.set()
    await settle(ctx)
    assert len(calls) == 1 and runner.samples == probe.CROP_SAMPLES


async def test_detection_is_not_started_while_the_ffmpeg_queue_has_waiters(tmp_path, letterbox, monkeypatch) -> None:
    runner = Counting()
    ctx, item = make_ctx(tmp_path, letterbox, auto_crop=True, runner=runner)
    monkeypatch.setattr(runner, "stats", lambda: {"running": 3, "waiting": 2})
    await frames.still(ctx, item, 4000, height=100, accurate=False)
    await settle(ctx)
    assert runner.samples == 0 and stored(ctx) is None                         # dropped; a later preview asks again


async def test_one_detection_runs_at_a_time(tmp_path, letterbox) -> None:
    ctx, _ = make_ctx(tmp_path, letterbox, auto_crop=True)
    running, peak = 0, 0
    real = probe.detect_crop

    async def watched(runner, f):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            return await real(runner, f)
        finally:
            running -= 1
    probe.detect_crop = watched
    try:
        for other in (2, 3, 4):
            con = ctx.connect()
            con.execute("INSERT INTO item(id, rating_key, library_id, kind, title, media) "
                        "SELECT ?, ?, library_id, kind, title, media FROM item WHERE id = 1", (other, str(other)))
            con.close()
        for n in (1, 2, 3, 4):
            ctx.crops.request(ctx, n, probe.crop)
            ctx.crops.request(ctx, n, probe.crop)                              # asking twice changes nothing
        await settle(ctx)
    finally:
        probe.detect_crop = real
    assert peak == 1


async def test_shutdown_cancels_a_running_detection(tmp_path, letterbox) -> None:
    ctx, item = make_ctx(tmp_path, letterbox, auto_crop=True)
    started = asyncio.Event()

    async def slow(c, i):
        started.set()
        await asyncio.Event().wait()
    ctx.crops.request(ctx, item, slow)
    await started.wait()
    await ctx.crops.close()
    assert ctx.crops._task.done() and ctx.flights.active() == 0


async def test_a_late_detection_does_not_overwrite_never(tmp_path, letterbox, gated) -> None:
    """A detection already running when the person says "never crop" must not replace that answer."""
    gate, calls = gated
    ctx, item = make_ctx(tmp_path, letterbox, auto_crop=True)
    running = asyncio.ensure_future(probe.crop(ctx, item))
    while not calls:
        await asyncio.sleep(0.01)
    state = await probe.set_crop(ctx, item, "never")
    assert state["state"] == "uncropped"
    gate.set()
    await running
    assert stored(ctx) == probe.NO_CROP
    assert (await probe.crop_state(ctx, item))["state"] == "uncropped"


async def test_detect_again_starts_eight_samples_and_no_more(tmp_path, letterbox) -> None:
    runner = Counting()
    ctx, item = make_ctx(tmp_path, letterbox, auto_crop=True, runner=runner)
    await probe.set_crop(ctx, item, "never")
    assert runner.samples == 0
    state = await probe.set_crop(ctx, item, "detect")
    assert state["state"] == "cropped" and runner.samples == probe.CROP_SAMPLES
