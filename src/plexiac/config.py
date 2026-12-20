"""Process settings. Everything a user can change at runtime lives in the database (see settings.py);
only what must be known before the database opens comes from the environment: the data and media folders and the
listen address (the image fixes them)."""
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

    @property
    def db_path(self) -> Path:
        return self.data_dir / "plexiac.db"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def saved_dir(self) -> Path:
        return self.data_dir / "saved"


MAX_PROXY_PREFIX = {4: 8, 6: 16}     # a range with a shorter prefix than this is wider than the app accepts


def parse_trusted_proxies(text: str | None, *, strict: bool = False) -> tuple[str, ...]:
    """Comma-separated addresses or CIDR ranges, as typed on the Web address page. Empty means none were chosen.
    `strict` (used when a person saves) also refuses a range wider than a /8 (IPv4) or a /16 (IPv6)."""
    items = tuple(x.strip() for x in (text or "").split(",") if x.strip())
    for item in items:
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise ValueError(f"'{item}' is not an address or a range like 10.0.0.0/8.") from None
        if strict and net.prefixlen < MAX_PROXY_PREFIX[net.version]:
            raise ValueError(f"'{item}' covers too many addresses. Use the range of your proxy, like 172.18.0.0/16.")
    return items


def parse_allowed_hosts(text: str | None, *, strict: bool = False) -> tuple[str, ...]:
    """Comma-separated exact names or `.suffix` entries (lower-cased, no port). `strict` (used when a person saves)
    refuses `*`, which would turn the check off."""
    items = tuple(x.strip().lower().rstrip(".") for x in (text or "").split(",") if x.strip())
    for item in items:
        if item != "*" and not re.fullmatch(r"\.?[a-z0-9]([a-z0-9.\-]*[a-z0-9])?", item):
            raise ValueError(f"'{item}' is not a name. Use a name like app.example, without a port.")
    if strict and "*" in items:
        raise ValueError("Use the names people type, like plexiac.example. A star would let any name through.")
    if "*" in items and len(items) > 1:
        raise ValueError("Use * on its own, not with other names.")
    return items


def normalise_root_path(text: str | None) -> str:
    """A sub-path like /plexiac, or "" for none. Raises ValueError when it holds anything but path characters."""
    path = (text or "").strip().strip("/")
    if not path:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9._~\-]+(/[A-Za-z0-9._~\-]+)*", path) or any(part in (".", "..") for part in path.split("/")):
        raise ValueError("Use letters, numbers, dots and dashes, like /plexiac.")
    return f"/{path}"


def load() -> Config:
    """Only what the image fixes for itself, and what tests and the dev server need. Every setting a person can
    change lives in the app (settings.py); nothing else is read from the environment."""
    env = os.environ.get
    return Config(
        data_dir=Path(env("PLEXIAC_DATA_DIR", "/data")),
        media_root=Path(env("PLEXIAC_MEDIA_ROOT", "/media")),
        host=env("PLEXIAC_HOST", "0.0.0.0"),  # a LAN service inside a container
        port=int(env("PLEXIAC_PORT", "7539")),
    )
