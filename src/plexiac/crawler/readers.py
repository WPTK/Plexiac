"""The ways the crawler gets a title's text, in one table.

A reader takes a file on this machine and the track the sync recorded, and returns subtitle text as SRT bytes. Every way
of reading therefore ends in the same parse, the same write and the same index. `READERS` holds the readers this
version has; a lane (job kind) with no entry here has no way to run, so the crawler never claims its jobs and its
setting cannot be switched on. The three optional readers (pictures, captions, speech) are added to the table, one
each, by the steps that build them.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from plexiac.media.admission import DEFAULT_BUDGET_MB, Admission
from plexiac.models import READER_SETTING
from plexiac.subtitles.captions import read_captions
from plexiac.subtitles.ocr import read_pictures
from plexiac.subtitles.streams import index_in_file

# lane -> the setting that switches it on. The embedded lane keeps its older name; the others are in models.
LANE_SETTING: dict[str, str] = {"embedded": "embedded_lane_enabled", **READER_SETTING}
# These always take one job at a time, whatever the pace: each runs for minutes to hours on the processor.
HEAVY = frozenset(READER_SETTING)


@dataclass(frozen=True)
class ReadNow:
    readrate: float | None
    threads: int


class Dropped(Exception):
    """The job stopped being wanted before its next child process started."""


@dataclass(frozen=True)
class ReadOpts:
    """What a read may use. `readrate` slows reading of the file while someone watches (times real time, None: as fast
    as the disk allows). `threads` is how many the reader may use (one while reading is slowed). A reader starts its
    child processes at low priority (`media.runner.spawn_low_priority`), and runs each inside `beside`, which lends it
    memory from the renders' budget."""
    readrate: float | None
    timeout_s: float
    threads: int = 1
    live: Callable[[], ReadNow] | None = None
    room: Admission = field(default_factory=lambda: Admission(DEFAULT_BUDGET_MB, 1))     # the app passes the renders' own

    wanted: Callable[[], bool] = lambda: True      # False once the sync removed or replaced what is being read

    async def beside[T](self, weight_mb: int, work: Callable[[], Awaitable[T]]) -> T:
        """`room.beside`, asking `wanted` each time memory is lent, so nothing starts for a job that is gone."""
        async def checked() -> T:
            if not self.wanted():
                raise Dropped
            return await work()

        return await self.room.beside(weight_mb, checked)

    def now(self) -> ReadNow:
        """The pace allowed right now. A reader that runs for minutes or hours asks again between its steps, so a
        stream that starts meanwhile slows it at once; `readrate` and `threads` are only what it started with."""
        return self.live() if self.live else ReadNow(self.readrate, self.threads)


Reader = Callable[[Any, Path, dict, ReadOpts], Awaitable[bytes]]     # (deps, file, the recorded track, opts) -> SRT bytes


async def read_embedded(deps: Any, path: Path, track: dict, opts: ReadOpts) -> bytes:
    index = index_in_file(track, await deps.file_streams(path), track["languages"], track["prefer_sdh"])
    return await deps.extract_embedded(path, index, readrate=opts.readrate, timeout_s=opts.timeout_s)


from plexiac.subtitles.speech import read_speech  # noqa: E402  (that module only names ReadOpts for typing)

READERS: dict[str, Reader] = {"embedded": read_embedded, "ocr": read_pictures, "captions": read_captions,
                              "speech": read_speech}


def readers_available() -> frozenset[str]:
    """The optional readers (lane names) this version can run. Each step that builds a reader adds it to READERS, and it
    shows here at once: the Settings switch is enabled and the crawler may claim the lane's jobs."""
    return frozenset(lane for lane, reader in READERS.items() if lane in HEAVY and getattr(reader, "installed", lambda: True)())
