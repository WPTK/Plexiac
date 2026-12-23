"""Hardware decoding (VA-API): used only when a render device passed its probe, and any failure decodes on the CPU."""
from __future__ import annotations

import shutil
from dataclasses import replace
from types import SimpleNamespace

import pytest

from plexiac.media import admission, chains, clip, frames, selftest
from plexiac.media.context import HwDecode
from plexiac.media.runner import Cancelled, FFmpegError, Runner
from plexiac.models import MediaFacts
from plexiac.web import media_wiring
from test_media_frames import H264, make_ctx, make_source

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
NODE = "/dev/dri/renderD128"
HW = ["-hwaccel", "vaapi", "-hwaccel_device", NODE]
SHAPE = clip.Shape(480, 270, 15, 256)


def facts(codec: str = "h264", **over) -> MediaFacts:
    return MediaFacts(**{"path": "/media/film.mkv", "fingerprint": "x", "duration_ms": 60_000, "width": 1920,
                         "height": 1080, "sar": 1.0, "fps": 24.0, "codec": codec, "container": "matroska",
                         "interlaced": False, "hdr": "SDR", "origin_s": 0.0, **over})


def builders(f: MediaFacts, **kw) -> list[list[str]]:
    common = dict(shape=SHAPE, crop=None, **kw)
    return [chains.still_cmd(f, 5000, "o.jpg", height=720, crop=None, **kw),
            clip.mp4_cmd(f, 3000, 4000, "o.mp4", **common),
            clip.webp_cmd(f, 3000, 4000, "o.webp", **common),
            clip.gif_palette_cmd(f, 3000, 4000, "p.png", **common),
            clip.gif_render_cmd(f, 3000, 4000, "p.png", "o.gif", **common)]


@pytest.mark.parametrize("codec", ["h264", "hevc", "vp9"])
def test_hardware_options_go_after_the_threads_and_before_the_media_input(codec) -> None:
    for args in builders(facts(codec), hw=NODE):
        first = args.index("-i")
        assert args[first - 4:first] == HW, args
        assert args.index("-threads") < first - 4
        assert args.count("-hwaccel") == 1                       # the palette and the captions are not decoded by it


@pytest.mark.parametrize("f", [facts("mpeg2video"), facts("vc1"), facts("mpeg4"), facts(interlaced=True),
                               facts("hevc", hdr="DV5"), facts("av1")],
                         ids=["mpeg2", "vc1", "mpeg4", "interlaced", "dv5", "av1"])
def test_files_the_processor_keeps(f) -> None:
    assert builders(f, hw=NODE) == builders(f)


def test_without_a_device_the_commands_are_unchanged() -> None:
    assert builders(facts(), hw=None) == builders(facts())
    assert not any("-hwaccel" in args for args in builders(facts()))


class Attempts:
    """A render that fails when told to; records the device of every attempt."""

    def __init__(self, hw_error: Exception | None = None, cpu_error: Exception | None = None):
        self.hw_error, self.cpu_error, self.seen = hw_error, cpu_error, []

    async def __call__(self, device):
        self.seen.append(device)
        error = self.hw_error if device else self.cpu_error
        if error:
            raise error
        return device or "cpu"


@pytest.mark.parametrize("error", [FFmpegError(1, "hwaccel initialisation returned error", []),
                                   FFmpegError(-1, "timed out", [])])
async def test_a_hardware_failure_is_retried_on_the_processor(error) -> None:
    hw, run = HwDecode(NODE), Attempts(hw_error=error)
    assert await hw.run(facts(), run) == "cpu"
    assert run.seen == [NODE, None]


async def test_three_failures_in_a_row_switch_the_device_off() -> None:
    hw, run = HwDecode(NODE), Attempts(hw_error=FFmpegError(1, "broken driver", []))
    for _ in range(4):
        await hw.run(facts(), run)
    assert run.seen == [NODE, None] * 3 + [None]
    assert hw.device is None and hw.failed


async def test_one_hardware_timeout_the_processor_can_do_switches_the_device_off() -> None:
    hw, run = HwDecode(NODE), Attempts(hw_error=FFmpegError(-1, "timed out after 20 s", []))
    await hw.run(facts(), run)
    await hw.run(facts(), run)
    assert run.seen == [NODE, None, None] and hw.device is None and hw.failed


async def test_a_timeout_on_both_is_the_file_and_the_device_stays() -> None:
    error = FFmpegError(-1, "timed out after 20 s", [])
    hw = HwDecode(NODE)
    with pytest.raises(FFmpegError):
        await hw.run(facts(), Attempts(hw_error=error, cpu_error=error))
    assert hw.device == NODE


async def test_a_success_starts_the_count_again_and_a_broken_file_does_not_count() -> None:
    hw = HwDecode(NODE)
    broken = Attempts(hw_error=FFmpegError(1, "bad", []), cpu_error=FFmpegError(1, "bad", []))
    failing = Attempts(hw_error=FFmpegError(1, "bad", []))
    for _ in range(3):
        with pytest.raises(FFmpegError):
            await hw.run(facts(), broken)                  # the processor fails too: the file, not the device
    await hw.run(facts(), failing)
    await hw.run(facts(), failing)
    await hw.run(facts(), Attempts())
    await hw.run(facts(), failing)
    assert hw.device == NODE


async def test_a_cancelled_render_is_not_retried() -> None:
    hw, run = HwDecode(NODE), Attempts(hw_error=Cancelled())
    with pytest.raises(Cancelled):
        await hw.run(facts(), run)
    assert run.seen == [NODE]


async def test_a_file_the_processor_keeps_is_tried_once() -> None:
    run = Attempts(cpu_error=FFmpegError(1, "bad", []))
    with pytest.raises(FFmpegError):
        await HwDecode(NODE).run(facts("mpeg2video"), run)
    assert run.seen == [None]


class Scripted:
    def __init__(self, *bad: str):
        self.bad, self.calls = bad, []

    async def run(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if any(f"vaapi=hw:{node}" in args for node in self.bad):
            raise FFmpegError(1, "Failed to initialise VAAPI connection", [])
        return b""


async def test_no_render_node_means_no_probe() -> None:
    runner = Scripted()
    assert await selftest.hwaccel_device(runner, []) is None
    assert not runner.calls


async def test_the_first_render_node_that_passes_is_used() -> None:
    runner = Scripted("/dev/dri/renderD128")
    nodes = ["/dev/dri/renderD128", "/dev/dri/renderD129"]
    assert await selftest.hwaccel_device(runner, nodes) == "/dev/dri/renderD129"
    args, kwargs = runner.calls[0]
    assert "lavfi" in args and any("hwupload" in a for a in args) and kwargs["timeout_s"] <= 30


async def test_a_failing_probe_gives_no_device() -> None:
    assert await selftest.hwaccel_device(Scripted(NODE), [NODE]) is None


def test_the_estimate_counts_the_driver() -> None:
    f = facts()
    for kind in ("still", "clip"):
        plain = admission.estimate_mb(f, kind=kind, threads=4)
        assert admission.estimate_mb(f, kind=kind, threads=4, hw=True) > plain
    assert admission.estimate_mb(f, kind="still", threads=4, hw=True) <= admission.SMALL_JOB_MB   # still a small job


class NoPicture(Runner):
    """A decoder that exits 0 and writes nothing: the device's attempts only, or every attempt."""

    def __init__(self, every: bool = False):
        super().__init__(workers=2)
        self.every, self.seen = every, []

    async def run(self, args, **kwargs):
        self.seen.append("-hwaccel" in args)
        if "-hwaccel" in args or self.every:
            return b""
        return await super().run(args, **kwargs)


@needs_ffmpeg
async def test_a_hardware_still_with_no_picture_is_cut_again_on_the_processor(tmp_path) -> None:
    source = make_source(tmp_path / "a.mp4", *H264, seconds=3)
    runner = NoPicture()
    ctx, item = make_ctx(tmp_path, source, runner=runner)
    ctx = replace(ctx, hw=HwDecode(NODE))
    still = await frames.still(ctx, item, 1000)
    assert still.path.is_file() and runner.seen[-2:] == [True, False] and ctx.hw.failures == 1


@needs_ffmpeg
async def test_no_picture_from_either_is_the_file_and_is_not_counted(tmp_path) -> None:
    source = make_source(tmp_path / "a.mp4", *H264, seconds=3)
    ctx, item = make_ctx(tmp_path, source, runner=NoPicture(every=True))
    ctx = replace(ctx, hw=HwDecode(NODE))
    with pytest.raises(FFmpegError, match="no picture"):
        await frames.still(ctx, item, 1000)
    assert ctx.hw.failures == 0 and ctx.hw.device == NODE


async def test_nothing_is_said_about_the_device_while_its_probe_runs(monkeypatch) -> None:
    app = SimpleNamespace(state=SimpleNamespace(media=SimpleNamespace(hw=HwDecode())))
    during = []

    async def probe(runner, nodes):
        during.append((app.state.media.hw.present, app.state.media.hw.device))
        return None

    monkeypatch.setattr(selftest, "render_nodes", lambda: [NODE])
    monkeypatch.setattr(selftest, "hwaccel_device", probe)
    await media_wiring._probe_hwaccel(app, None)
    assert during == [(False, None)] and app.state.media.hw.present


async def test_the_probe_answers_the_context_it_was_started_for(monkeypatch) -> None:
    started = HwDecode()
    app = SimpleNamespace(state=SimpleNamespace(media=SimpleNamespace(hw=started)))
    other = SimpleNamespace(hw=HwDecode())

    async def probe(runner, nodes):
        app.state.media = other                       # replaced while the probe runs
        return NODE

    monkeypatch.setattr(selftest, "render_nodes", lambda: [NODE])
    monkeypatch.setattr(selftest, "hwaccel_device", probe)
    await media_wiring._probe_hwaccel(app, None)
    assert other.hw == HwDecode() and started.device == NODE
