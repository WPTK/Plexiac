"""Where the Plex address and token live: the data directory database, with environment variables winning.

The token is a secret. It is stored in the `meta` table (outside the `setting:` names, so the settings endpoints can
never list or change it) and is only ever handed to PlexClient. shortcut: stored unencrypted, protected by the
data directory's file permissions; encrypt if the data directory is ever shared.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from plexiac.config import Config
from plexiac.db import transaction

URL_KEY, TOKEN_KEY, SERVER_KEY, CLIENT_ID_KEY = "plex:url", "plex:token", "plex:server", "client_id"


class PlexNotConfigured(RuntimeError):
    pass


@dataclass(frozen=True)
class Connection:
    url: str
    token: str
    source: str     # "environment" or "saved"


def _get(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def client_id(con: sqlite3.Connection) -> str:
    """The stable X-Plex-Client-Identifier, generated once."""
    existing = _get(con, CLIENT_ID_KEY)
    if existing:
        return existing
    new = str(uuid.uuid4())
    with transaction(con):
        con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", (CLIENT_ID_KEY, new))
    return _get(con, CLIENT_ID_KEY) or new


def resolve(cfg: Config, con: sqlite3.Connection) -> Connection | None:
    """The environment wins when both variables are set; otherwise what onboarding saved."""
    if cfg.plex_url and cfg.plex_token:
        return Connection(cfg.plex_url, cfg.plex_token, "environment")
    url, token = _get(con, URL_KEY), _get(con, TOKEN_KEY)
    return Connection(url, token, "saved") if url and token else None


def server_info(con: sqlite3.Connection) -> dict[str, Any]:
    raw = _get(con, SERVER_KEY)
    return json.loads(raw) if raw else {}


def save(con: sqlite3.Connection, url: str, token: str, info: dict[str, Any]) -> None:
    with transaction(con):
        for key, value in ((URL_KEY, url), (TOKEN_KEY, token), (SERVER_KEY, json.dumps(info))):
            con.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, value))


def clear(con: sqlite3.Connection) -> None:
    with transaction(con):
        con.execute("DELETE FROM meta WHERE key IN (?, ?, ?)", (URL_KEY, TOKEN_KEY, SERVER_KEY))


def state(cfg: Config, con: sqlite3.Connection) -> dict[str, Any]:
    """What the pages may know. Never the token."""
    conn = resolve(cfg, con)
    info = server_info(con) if conn and conn.source == "saved" else {}
    return {"configured": conn is not None, "source": conn.source if conn else None,
            "url": conn.url if conn else None, "server_name": info.get("name"), "version": info.get("version"),
            "plex_token_set": conn is not None}


def check_url(url: Any) -> str:
    """The cleaned address, or a ValueError with a plain message."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Enter the address of your Plex server, like http://192.168.1.10:32400.")
    url = url.strip()
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise ValueError("That address is not valid. Use the form http://host:32400.") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("The address must start with http:// or https:// and name a host.")
    if parts.username or parts.password:
        raise ValueError("Leave the user name and password out of the address.")
    return url.rstrip("/")


def default_client_factory(cfg: Config, con_factory: Callable[[], sqlite3.Connection]) -> Callable[[], Any]:
    """Builds a PlexClient from the current connection each call, so a change in Settings applies at once."""
    def make() -> Any:
        from plexiac.plex.client import PlexClient
        con = con_factory()
        try:
            conn = resolve(cfg, con)
            if conn is None:
                raise PlexNotConfigured("Plex is not set up yet.")
            return PlexClient(conn.url, conn.token, client_id(con))
        finally:
            con.close()
    return make
