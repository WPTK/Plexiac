"""`communicate_tail` keeps `communicate()`'s contract for the child's input."""
import asyncio
import sys

from plexiac.media.runner import communicate_tail


async def test_a_piped_stdin_is_closed_when_there_is_nothing_to_send() -> None:
    """A child that reads to the end of its input would otherwise wait for ever."""
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", "import sys; print(len(sys.stdin.read()))",
                                                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        out, _ = await asyncio.wait_for(communicate_tail(proc), 30)
    finally:
        if proc.returncode is None:
            proc.kill()
    assert out.strip() == b"0"
