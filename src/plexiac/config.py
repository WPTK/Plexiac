"""Process settings. Everything a user can change at runtime lives in the database (see settings.py);
only what must be known before the database opens comes from the environment."""
from __future__ import annotations

import ipaddress
import os
import re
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
    trusted_proxies: tuple[str, ...] = ("127.0.0.1", "::1")   # peers whose X-Forwarded-* headers are believed
    root_path: str = ""     # a sub-path the app is served under behind a proxy, like "/plexiac"
    allowed_hosts: tuple[str, ...] = ()   # names besides the built-in private ones; "*" turns the host check off

    @property
    def db_path(self) -> Path:
        return self.data_dir / "plexiac.db"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def saved_dir(self) -> Path:
        return self.data_dir / "saved"


def parse_trusted_proxies(text: str | None) -> tuple[str, ...]:
    """Comma-separated addresses or CIDR ranges. An empty value means the default, loopback only."""
    items = tuple(x.strip() for x in (text or "").split(",") if x.strip())
    for item in items:
        try:
            ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise ValueError(f"PLEXIAC_TRUSTED_PROXIES: '{item}' is not an address or a range like 10.0.0.0/8.") from None
    return items or ("127.0.0.1", "::1")


def parse_allowed_hosts(text: str | None) -> tuple[str, ...]:
    """Comma-separated exact names or `.suffix` entries (lower-cased, no port); a single `*` turns the check off."""
    items = tuple(x.strip().lower().rstrip(".") for x in (text or "").split(",") if x.strip())
    for item in items:
        if item != "*" and not re.fullmatch(r"\.?[a-z0-9]([a-z0-9.\-]*[a-z0-9])?", item):
            raise ValueError(f"PLEXIAC_ALLOWED_HOSTS: '{item}' is not a host name (use app.example or .example, no port).")
    if "*" in items and len(items) > 1:
        raise ValueError("PLEXIAC_ALLOWED_HOSTS: '*' must stand alone.")
    return items


def normalise_root_path(text: str | None) -> str:
    path = (text or "").strip().strip("/")
    return f"/{path}" if path else ""


def load() -> Config:
    env = os.environ.get
    return Config(
        data_dir=Path(env("PLEXIAC_DATA_DIR", "/data")),
        media_root=Path(env("PLEXIAC_MEDIA_ROOT", "/media")),
        host=env("PLEXIAC_HOST", "0.0.0.0"),  # a LAN service inside a container
        port=int(env("PLEXIAC_PORT", "7539")),
        plex_url=env("PLEXIAC_PLEX_URL") or None,
        plex_token=env("PLEXIAC_PLEX_TOKEN") or None,
        trusted_proxies=parse_trusted_proxies(env("PLEXIAC_TRUSTED_PROXIES")),
        root_path=normalise_root_path(env("PLEXIAC_ROOT_PATH")),
        allowed_hosts=parse_allowed_hosts(env("PLEXIAC_ALLOWED_HOSTS")),
    )
