"""plex.tv sign-in with a PIN, using Plexiac's own client identifier.

Only the user's account token goes to plex.tv; a server's own token is never sent here.
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

import httpx

from plexiac.plex.client import PRODUCT, TIMEOUT_S, base_headers, request_json

PINS_URL = "https://plex.tv/api/v2/pins"
RESOURCES_URL = "https://plex.tv/api/v2/resources"
AUTH_URL = "https://app.plex.tv/auth#"


@dataclass(frozen=True)
class PinRequest:
    id: int
    code: str
    url: str        # the page the user opens to approve the sign-in


def _http(client_id: str, token: str | None, transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    return httpx.AsyncClient(headers=base_headers(client_id, token), transport=transport, timeout=TIMEOUT_S)


async def start_pin(client_id: str, transport: httpx.AsyncBaseTransport | None = None) -> PinRequest:
    async with _http(client_id, None, transport) as http:
        data = await request_json(http, "POST", PINS_URL, data={"strong": "true"})
    url = (f"{AUTH_URL}?clientID={quote(client_id, safe='')}&code={quote(data['code'], safe='')}"
           f"&context[device][product]={PRODUCT}")
    return PinRequest(id=data["id"], code=data["code"], url=url)


async def poll_pin(client_id: str, pin_id: int, transport: httpx.AsyncBaseTransport | None = None) -> str | None:
    """The account token once the user has approved the PIN, otherwise None."""
    async with _http(client_id, None, transport) as http:
        data = await request_json(http, "GET", f"{PINS_URL}/{pin_id}")
    return data.get("authToken") or None


async def servers(client_id: str, token: str, transport: httpx.AsyncBaseTransport | None = None) -> list[dict]:
    """The account's Plex servers with every address they can be reached at."""
    async with _http(client_id, token, transport) as http:
        data = await request_json(http, "GET", RESOURCES_URL, params={"includeHttps": 1})
    return [{"name": r.get("name", ""), "machine_id": r.get("clientIdentifier"), "owned": bool(r.get("owned")),
             "access_token": r.get("accessToken"),
             "connections": [{"uri": c["uri"], "local": bool(c.get("local")), "relay": bool(c.get("relay"))}
                             for c in r.get("connections") or []]}
            for r in data if "server" in (r.get("provides") or "")]
