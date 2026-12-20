"""What the media modules need from the running app, bundled so handlers pass one object."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from plexiac.config import Config
from plexiac.media.cache import DiskCache
from plexiac.media.runner import Runner


@dataclass(frozen=True)
class MediaContext:
    cfg: Config
    connect: Callable[[], sqlite3.Connection]                  # a new connection; the caller closes it
    runner: Runner
    cache: DiskCache
    resolve_path: Callable[[sqlite3.Row], Path | None]         # item row -> local media file, None when unmapped
    dv5_placebo: bool = False                                  # result of the startup self-test of the Vulkan path

    @property
    def tmp_dir(self) -> Path:
        """Scratch space for FFmpeg outputs; never next to the media."""
        return self.cfg.data_dir / "tmp"
