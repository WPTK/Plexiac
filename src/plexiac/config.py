"""Process settings. Everything a user can change at runtime lives in the database (see settings.py);
only what must be known before the database opens comes from the environment."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    data_dir: Path          # the one persistent directory: database, cache, saved history
    media_root: Path        # where the media is mounted, read-only
    host: str
    port: int
    plex_url: str | None    # optional overrides, mainly for development; onboarding normally sets these
    plex_token: str | None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "plexiac.db"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def saved_dir(self) -> Path:
        return self.data_dir / "saved"


def load() -> Config:
    env = os.environ.get
    return Config(
        data_dir=Path(env("PLEXIAC_DATA_DIR", "/data")),
        media_root=Path(env("PLEXIAC_MEDIA_ROOT", "/media")),
        host=env("PLEXIAC_HOST", "0.0.0.0"),  # a LAN service inside a container
        port=int(env("PLEXIAC_PORT", "7539")),
        plex_url=env("PLEXIAC_PLEX_URL") or None,
        plex_token=env("PLEXIAC_PLEX_TOKEN") or None,
    )
