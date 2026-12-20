"""What the media modules need from the running app, bundled so handlers pass one object."""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from plexiac.config import Config
from plexiac.media.cache import DiskCache
from plexiac.media.flight import Flights
from plexiac.media.runner import Runner


@dataclass(frozen=True)
class MediaContext:
    cfg: Config
    connect: Callable[[], sqlite3.Connection]                  # a new connection; the caller closes it
    runner: Runner
    cache: DiskCache
    resolve_path: Callable[[sqlite3.Row], Path | None]         # item row -> local media file, None when unmapped
    dv5_placebo: bool = False                                  # result of the startup self-test of the Vulkan path
    flights: Flights = field(default_factory=Flights)          # one render per cache key at a time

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
