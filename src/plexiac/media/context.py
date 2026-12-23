"""What the media modules need from the running app, bundled so handlers pass one object."""
from __future__ import annotations

import asyncio
import shutil
import sqlite3
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

from plexiac.config import Config
from plexiac.media import chains
from plexiac.media.background import BackgroundCrops
from plexiac.media.cache import DiskCache
from plexiac.media.flight import Flights
from plexiac.media.runner import Busy, FFmpegError, Runner
from plexiac.models import MediaFacts

HW_FAILURES = 3                   # this many in a row and the graphics device is left alone until the next start
T = TypeVar("T")


@dataclass
class HwDecode:
    """The graphics device that decodes video, when the start-up probe found one that works."""
    device: str | None = None
    present: bool = False         # a render device is in the container, whether or not it works
    failures: int = 0
    failed: bool = False          # switched off after `HW_FAILURES`, or one timeout

    async def run(self, f: MediaFacts, attempt: Callable[[str | None], Awaitable[T]]) -> T:
        """`attempt(device)` when the device may decode `f`, and `attempt(None)`, the processor, when it may not or the
        device's attempt failed. No start-up probe can tell which files a device refuses. A failure counts against the
        device only when the processor then succeeds: otherwise the file is the problem."""
        device = self.device
        if device is None or not chains.hw_applies(f):
            return await attempt(None)
        try:
            done = await attempt(device)
        except FFmpegError as e:
            done = await attempt(None)
            self.failures += 1
            # a timeout costs the whole time limit before the processor even starts: once is enough
            if self.failures >= HW_FAILURES or e.returncode == -1:
                self.device, self.failed = None, True
            return done
        self.failures = 0
        return done


class Gate:
    """At most `size` users at a time; one that waits longer than `wait_s` gets `Busy` (the API answers 429)."""

    def __init__(self, size: int, wait_s: float):
        self.size = size
        self.wait_s = wait_s
        self._semaphore = asyncio.Semaphore(size)
        self.inside = 0

    @asynccontextmanager
    async def enter(self) -> AsyncIterator[None]:
        try:
            await asyncio.wait_for(self._semaphore.acquire(), self.wait_s)
        except TimeoutError:
            raise Busy("too many requests of this kind are running") from None
        self.inside += 1
        try:
            yield
        finally:
            self.inside -= 1
            self._semaphore.release()


@dataclass
class Gates:
    """Limits on memory-heavy work: upload handling (2 at a time) and Pillow decode and compose work (3)."""
    upload: Gate = field(default_factory=lambda: Gate(2, 2.0))
    decode: Gate = field(default_factory=lambda: Gate(3, 2.0))


@dataclass(frozen=True)
class MediaContext:
    cfg: Config
    connect: Callable[[], sqlite3.Connection]                  # a new connection; the caller closes it
    runner: Runner
    cache: DiskCache
    resolve_path: Callable[[sqlite3.Row], Path | None]         # item row -> local media file, None when unmapped
    dv5_placebo: bool = False                                  # result of the startup self-test of the Vulkan path
    hw: HwDecode = field(default_factory=HwDecode)             # hardware decoding, set by the startup self-test
    flights: Flights = field(default_factory=Flights)          # one render per cache key at a time
    gates: Gates = field(default_factory=Gates)
    crops: BackgroundCrops = field(default_factory=BackgroundCrops)   # black-bar detection after a preview
    picture_changes: dict[int, int] = field(default_factory=dict)     # per title, how often its black-bar answer was set

    @property
    def tmp_dir(self) -> Path:
        """Scratch space for FFmpeg outputs; never next to the media."""
        return self.cfg.data_dir / "tmp"

    @contextmanager
    def scratch(self) -> Iterator[Path]:
        """A private scratch directory for one render, removed on the way out."""
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix="r-", dir=self.tmp_dir))
        try:
            yield path
        finally:
            shutil.rmtree(path, ignore_errors=True)
