"""Startup self-tests for FFmpeg features that only some machines have."""
from __future__ import annotations

from plexiac.media import admission, chains
from plexiac.media.runner import Cancelled, FFmpegError, Runner

PLACEBO_TEST_TIMEOUT_S = 20


async def dv5_placebo_usable(runner: Runner) -> bool:
    """True when one frame of a generated source goes through the libplacebo chain, which needs a Vulkan device.

    Any failure (missing filter, no device, timeout) means False; the answer is read once at startup.
    """
    args = ["-f", "lavfi", "-i", "testsrc2=size=128x72:rate=1", "-frames:v", "1",
            "-vf", f"format=yuv420p10le,{chains.PLACEBO}", "-f", "null", "-"]
    try:
        await runner.run(args, weight_mb=admission.SELFTEST_MB, timeout_s=PLACEBO_TEST_TIMEOUT_S, low_priority=False)
    except (FFmpegError, Cancelled, OSError):
        return False
    return True
