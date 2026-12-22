"""Security headers, the same-origin guard for state-changing requests, and proxy header handling.

One ASGI middleware. The decisions are plain functions so they can be table-tested.
"""
from __future__ import annotations

import html
import ipaddress
import json
import logging
import re
import secrets
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from plexiac import config, settings
from plexiac.web import errors

log = logging.getLogger(__name__)

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_HOST_OK = re.compile(r"^[A-Za-z0-9.\-]+(:\d{1,5})?$|^\[[0-9A-Fa-f:.]+\](:\d{1,5})?$")
CROSS_SITE_REFUSAL = ("This request came from another website, so it was refused. "
                      "Open Plexiac directly and try again.")


def csp(nonce: str) -> str:
    return (f"default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; "
            f"script-src 'self' 'nonce-{nonce}'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
            f"form-action 'self'")


Networks = list[ipaddress.IPv4Network | ipaddress.IPv6Network]


def parse_networks(items: Iterable[str]) -> Networks:
    return [ipaddress.ip_network(x.strip(), strict=False) for x in items if x.strip()]


def is_trusted(peer: str | None, networks: Networks) -> bool:
    """Whether the connecting address is one of the configured proxies. Anything unparseable is not."""
    if not peer:
        return False
    try:
        address = ipaddress.ip_address(peer.split("%")[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return any(address in net for net in networks if net.version == address.version)


def clean_forwarded_host(value: str | None) -> str | None:
    first = (value or "").split(",")[0].strip().lower()
    return first if first and _HOST_OK.match(first) else None


def clean_forwarded_proto(value: str | None) -> str | None:
    first = (value or "").split(",")[0].strip().lower()
    return first if first in ("http", "https") else None


def _default_port_free(netloc: str, scheme: str) -> str:
    netloc = netloc.lower()
    for s, port in (("http", ":80"), ("https", ":443")):
        if scheme == s and netloc.endswith(port):
            return netloc[: -len(port)]
    return netloc


MAX_HOST_LENGTH = 255
# Names an outside party's public DNS cannot point at this app: single labels, the reserved private suffixes, and
# .ts.net (a name there is issued for one tailnet machine and resolves only to that machine's tailnet address).
PRIVATE_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal", ".ts.net")
HOST_REFUSAL = ("Plexiac does not answer to this address. Open it by its number or its local name, "
                "then add the name under Settings, Web address.")
DEFAULT_PROXIES = ("127.0.0.1", "::1")


@dataclass(frozen=True)
class NetworkSnapshot:
    allowed_hosts: tuple[str, ...] = ()
    networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    root_path: str = ""

    @classmethod
    def build(cls, allowed_hosts: Iterable[str], trusted_proxies: Iterable[str], root_path: str) -> NetworkSnapshot:
        proxies = tuple(trusted_proxies) or DEFAULT_PROXIES
        return cls(tuple(allowed_hosts), tuple(parse_networks(proxies)), root_path)


class NetworkRules:
    """The three settings that decide who may reach the app, held in memory so no request reads the database.
    `load` takes them from the settings table; call it after a change and the next request sees the new values.
    A stored value that does not parse is ignored (its default is used), so a bad row can never lock anyone out;
    numeric addresses and the private names are answered whatever is stored (see host_allowed)."""

    def __init__(self) -> None:
        self.snapshot = NetworkSnapshot.build((), (), "")

    def load(self, con: sqlite3.Connection) -> None:
        try:
            stored = settings.all(con)
        except ValueError:
            log.warning("A stored setting cannot be read; the default web address rules are used.")
            self.snapshot = NetworkSnapshot.build((), (), "")
            return
        try:
            hosts = config.parse_allowed_hosts(",".join(x for x in stored["allowed_hosts"] if isinstance(x, str)))
        except (ValueError, TypeError):
            log.warning("The stored extra names cannot be read; none are used.")
            hosts = ()
        try:
            proxies = config.parse_trusted_proxies(",".join(x for x in stored["trusted_proxies"] if isinstance(x, str)))
        except (ValueError, TypeError):
            log.warning("The stored proxy address cannot be read; only this machine is trusted.")
            proxies = ()
        try:
            root = config.normalise_root_path(stored["root_path"]) if isinstance(stored["root_path"], str) else ""
        except ValueError:
            log.warning("The stored path cannot be read; none is used.")
            root = ""
        self.snapshot = NetworkSnapshot.build(hosts, proxies, root)


def host_name(value: str | None) -> str | None:
    """The host part of a Host header: no port, lower-case, no brackets or trailing dot. None when it is missing,
    too long or not a plausible host."""
    text = (value or "").strip().lower()
    if not text or len(text) > MAX_HOST_LENGTH or not _HOST_OK.match(text):
        return None
    if text.startswith("["):
        return text[1:text.index("]")]
    return text.split(":")[0].rstrip(".") or None


def host_allowed(value: str | None, allowed: Iterable[str] = ()) -> bool:
    """Whether a Host header names this app. Built in: IP literals, `localhost`, single-label names and the private
    suffixes. Configured: exact names and `.suffix` entries; a lone `*` allows anything (unsafe)."""
    allowed = tuple(allowed)
    if allowed == ("*",):
        return True
    name = host_name(value)
    if name is None:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    if name == "localhost" or "." not in name or name.endswith(PRIVATE_SUFFIXES):
        return True
    return any(name == a or (a.startswith(".") and name.endswith(a)) for a in allowed)


def cross_site_reason(method: str, origin: str | None, fetch_site: str | None, host: str | None) -> str | None:
    """None when the request may go ahead; otherwise why it was refused. A browser sends Origin on every
    state-changing request; when it is absent, Sec-Fetch-Site says the same thing. A request with neither (curl,
    scripts) is not a browser on another site, and there is no login to protect, so it is allowed."""
    if method.upper() not in UNSAFE_METHODS:
        return None
    if (fetch_site or "").lower() == "cross-site":
        return CROSS_SITE_REFUSAL
    if origin is not None:
        if origin == "null":
            # Chromium sends Origin: null for a plain form POST under Referrer-Policy: no-referrer. That is
            # fine when the browser itself says the request is same-origin.
            return None if (fetch_site or "").lower() == "same-origin" else CROSS_SITE_REFUSAL
        parts = urlsplit(origin)
        if not parts.netloc or not host:
            return CROSS_SITE_REFUSAL
        if _default_port_free(parts.netloc, parts.scheme) != _default_port_free(host, parts.scheme):
            return CROSS_SITE_REFUSAL
        return None
    if fetch_site is not None and fetch_site.lower() not in ("same-origin", "none"):
        return CROSS_SITE_REFUSAL
    return None


class SecurityMiddleware:
    def __init__(self, app: ASGIApp, *, rules: NetworkRules | None = None):
        self.app = app
        self.rules = rules or NetworkRules()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        client = scope.get("client")
        rules = self.rules.snapshot      # one read: a change in Settings never splits a request
        nonce = secrets.token_urlsafe(18)
        scope.setdefault("state", {})["csp_nonce"] = nonce
        # The raw Host is checked first, as the client sent it. A trusted range can cover ordinary browsers (a
        # container gateway range), and then a forged X-Forwarded-Host must not stand in for a foreign Host.
        allowed = host_allowed(self._host(scope), rules.allowed_hosts)
        if allowed and is_trusted(client[0] if client else None, list(rules.networks)):
            self._apply_proxy(scope, headers, rules.root_path)
            allowed = host_allowed(self._host(scope), rules.allowed_hosts)
        if not allowed:
            if scope["type"] == "http":
                await self._refuse_host(scope, send, nonce)
            else:
                await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] == "http":
            reason = cross_site_reason(scope["method"], headers.get("origin"), headers.get("sec-fetch-site"),
                                       self._host(scope))
            if reason:
                await self._refuse(scope, receive, send, reason, nonce)
                return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = list(message.get("headers", []))
                out += [(b"content-security-policy", csp(nonce).encode()),
                        (b"x-content-type-options", b"nosniff"),
                        (b"referrer-policy", b"no-referrer"),
                        (b"cross-origin-resource-policy", b"same-origin")]
                message = {**message, "headers": out}
            await send(message)

        await self.app(scope, receive, send_with_headers)

    @staticmethod
    def _apply_proxy(scope: Scope, headers: dict[str, str], root_path: str) -> None:
        proto = clean_forwarded_proto(headers.get("x-forwarded-proto"))
        if proto:
            scope["scheme"] = proto if scope["type"] == "http" else {"http": "ws", "https": "wss"}[proto]
        host = clean_forwarded_host(headers.get("x-forwarded-host"))
        if host:
            scope["headers"] = [(k, v) for k, v in scope["headers"] if k.lower() != b"host"] + [(b"host", host.encode())]
        if root_path:
            scope["root_path"] = root_path

    @staticmethod
    def _host(scope: Scope) -> str | None:
        for k, v in scope["headers"]:
            if k.lower() == b"host":
                return v.decode("latin-1")
        return None

    @staticmethod
    async def _refuse(scope: Scope, receive: Receive, send: Send, reason: str, nonce: str) -> None:
        body = json.dumps(errors.body(403, reason)).encode()
        await send({"type": "http.response.start", "status": 403, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
            (b"content-security-policy", csp(nonce).encode()), (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"), (b"cross-origin-resource-policy", b"same-origin")]})
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _refuse_host(scope: Scope, send: Send, nonce: str) -> None:
        """421 with a page (or JSON under /api/) that names the host seen and where to allow it."""
        seen = SecurityMiddleware._host(scope) or ""
        seen = "".join(c for c in seen[:80] if c.isprintable()) or "(none)"
        path = scope.get("path", "")
        if "/api/" in path[:len(scope.get("root_path", "")) + 5]:
            body = json.dumps(errors.body(421, f"{HOST_REFUSAL} Host seen: {seen}.", "host")).encode()
            ctype = b"application/json"
        else:
            body = REFUSED_PAGE.format(message=html.escape(HOST_REFUSAL), seen=html.escape(seen)).encode()
            ctype = b"text/html; charset=utf-8"
        await send({"type": "http.response.start", "status": 421, "headers": [
            (b"content-type", ctype), (b"content-length", str(len(body)).encode()),
            (b"content-security-policy", csp(nonce).encode()), (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"), (b"cross-origin-resource-policy", b"same-origin")]})
        await send({"type": "http.response.body", "body": body})


# Built here, not from a template: this page answers before the app (or its database) is trusted with the request.
REFUSED_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark"><link rel="icon" href="data:,"><title>Address not allowed - Plexiac</title></head>
<body><main><h1>Address not allowed</h1><p>{message}</p><p>Plexiac saw <code>{seen}</code></p></main></body></html>
"""
