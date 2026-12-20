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
