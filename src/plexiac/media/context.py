"""What the media modules need from the running app, bundled so handlers pass one object."""
from __future__ import annotations

import asyncio
import shutil
import sqlite3
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from plexiac.config import Config
from plexiac.media.background import BackgroundCrops
from plexiac.media.cache import DiskCache
from plexiac.media.flight import Flights
from plexiac.media.runner import Busy, Runner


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
