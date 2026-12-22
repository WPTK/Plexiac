"""Startup self-test of the libplacebo path, and the runner's on_start hook."""
from __future__ import annotations

import shutil

import pytest

from plexiac.media import selftest
from plexiac.media.runner import Cancelled, FFmpegError, Runner

needs_ffmpeg = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]


class Scripted:
    def __init__(self, outcome):
        self.outcome, self.calls = outcome, []

    async def run(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return b""


async def test_usable_when_the_render_succeeds() -> None:
    runner = Scripted(None)
    assert await selftest.dv5_placebo_usable(runner) is True
    args, kwargs = runner.calls[0]
    assert "lavfi" in args and "-frames:v" in args and any("libplacebo" in a for a in args)
    assert kwargs["timeout_s"] <= 30                      # a short timeout: this runs at startup
    at = args.index("-init_hw_device")
    assert args[at:at + 4] == ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"]
    assert args.index("vulkan=vk") < args.index("-i")     # the filter finds a software device only if the command made it


@pytest.mark.parametrize("error", [FFmpegError(1, "no Vulkan device", []), FFmpegError(-1, "timed out", []),
                                   Cancelled(), FileNotFoundError("ffmpeg")])
async def test_any_failure_means_not_usable(error) -> None:
    assert await selftest.dv5_placebo_usable(Scripted(error)) is False


class TestWithFFmpeg:
    pytestmark = needs_ffmpeg

    async def test_real_answer_is_a_bool_and_leaves_nothing_running(self) -> None:
        runner = Runner(workers=1)
        assert isinstance(await selftest.dv5_placebo_usable(runner), bool)
        assert runner.stats()["running"] == 0

    async def test_on_start_receives_the_process_id(self) -> None:
        runner, seen = Runner(workers=1), []
        await runner.run(["-f", "lavfi", "-i", "color=c=black:s=16x16:d=0.1", "-f", "null", "-"], weight_mb=10, timeout_s=20,
                         on_start=seen.append)
        assert len(seen) == 1 and isinstance(seen[0], int) and seen[0] > 0

    async def test_a_failing_observer_does_not_fail_the_run(self) -> None:
        def boom(pid: int) -> None:
            raise RuntimeError("observer")

        await Runner(workers=1).run(["-f", "lavfi", "-i", "color=c=black:s=16x16:d=0.1", "-f", "null", "-"],
                                    weight_mb=10, timeout_s=20, on_start=boom)


async def test_the_answer_is_asked_once_and_kept(monkeypatch) -> None:
    """A machine with no Vulkan device pays for the self-test once, at start; every request after it takes the
    fallback path with no extra FFmpeg start."""
    import types

    from plexiac.web import media_wiring
    runner = Scripted(FFmpegError(1, "no Vulkan device", []))
    app = types.SimpleNamespace(state=types.SimpleNamespace(media=types.SimpleNamespace(dv5_placebo=False)))
    monkeypatch.setattr(media_wiring.dataclasses, "replace", lambda obj, **kw: types.SimpleNamespace(**{**vars(obj), **kw}))
    await media_wiring._probe_vulkan(app, runner)
    assert app.state.media.dv5_placebo is False and len(runner.calls) == 1


def _vulkan_device_present() -> bool:
    import subprocess
    if shutil.which("ffmpeg") is None:
        return False
    try:
        done = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-init_hw_device", "vulkan=vk",
                               "-f", "lavfi", "-i", "nullsrc=s=16x16", "-frames:v", "1", "-f", "null", "-"],
                              capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


@pytest.mark.skipif(not _vulkan_device_present(), reason="no Vulkan device here; the container job runs this one")
async def test_a_real_vulkan_device_says_usable() -> None:
    assert await selftest.dv5_placebo_usable(Runner(workers=1)) is True
