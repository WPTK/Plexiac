"""Startup self-tests for FFmpeg features that only some machines have."""
from __future__ import annotations

from pathlib import Path

from plexiac.media import admission, chains
from plexiac.media.runner import Cancelled, FFmpegError, Runner

PLACEBO_TEST_TIMEOUT_S = 20
HWACCEL_TEST_TIMEOUT_S = 20


async def dv5_placebo_usable(runner: Runner) -> bool:
    """True when one frame of a generated source goes through the libplacebo chain, which needs a Vulkan device.

    The command makes the Vulkan device itself, as every real render does: the filter alone refuses a software
    device. Any failure (missing filter, no device, timeout) means False; the answer is read once at startup.
    """
    args = [*chains.input_threads(1), *chains.VULKAN_DEVICE, "-f", "lavfi", "-i", "testsrc2=size=128x72:rate=1", "-frames:v", "1",
            "-vf", f"format=yuv420p10le,{chains.PLACEBO}", *chains.output_threads(1), "-f", "null", "-"]
    try:
        await runner.run(args, weight_mb=admission.SELFTEST_MB, timeout_s=PLACEBO_TEST_TIMEOUT_S, low_priority=False)
    except (FFmpegError, Cancelled, OSError):
        return False
    return True


def render_nodes(directory: Path = Path("/dev/dri")) -> list[str]:
    """The render devices passed to this container, none on most machines."""
    return sorted(str(node) for node in directory.glob("renderD*"))


async def hwaccel_device(runner: Runner, nodes: list[str]) -> str | None:
    """The first of `nodes` that FFmpeg can open with VA-API and hand a frame to, or None. Any failure (no driver, no
    permission, timeout) means that node is not used; the answer is read once at startup."""
    for node in nodes:
        args = ["-init_hw_device", f"vaapi=hw:{node}", "-filter_hw_device", "hw", *chains.input_threads(1),
                "-f", "lavfi", "-i", "testsrc2=size=128x72:rate=1", "-frames:v", "1", "-vf", "format=nv12,hwupload",
                *chains.output_threads(1), "-f", "null", "-"]
        try:
            await runner.run(args, weight_mb=admission.SELFTEST_MB, timeout_s=HWACCEL_TEST_TIMEOUT_S, low_priority=False)
        except (FFmpegError, Cancelled, OSError):
            continue
        return node
    return None
