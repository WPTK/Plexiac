"""Security headers, the same-origin guard for state-changing requests, and proxy header handling.

One ASGI middleware. The decisions are plain functions so they can be table-tested.
"""
from __future__ import annotations

import ipaddress
import json
import re
import secrets
from collections.abc import Iterable
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Message, Receive, Scope, Send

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
# Names an outside party's public DNS cannot point at this app: single labels and the reserved private suffixes.
PRIVATE_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal")
HOST_REFUSAL = ("This address is not on the allowed list, so Plexiac refused it. "
                "Add the name to PLEXIAC_ALLOWED_HOSTS and restart.")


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
    def __init__(self, app: ASGIApp, *, trusted_proxies: Iterable[str] = ("127.0.0.1", "::1"), root_path: str = "",
                 allowed_hosts: Iterable[str] = ()):
        self.app = app
        self.allowed_hosts = tuple(allowed_hosts)
        self.networks = parse_networks(trusted_proxies)
        self.root_path = root_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        client = scope.get("client")
        if is_trusted(client[0] if client else None, self.networks):
            self._apply_proxy(scope, headers)
        nonce = secrets.token_urlsafe(18)
        scope.setdefault("state", {})["csp_nonce"] = nonce
        if not host_allowed(self._host(scope), self.allowed_hosts):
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

    def _apply_proxy(self, scope: Scope, headers: dict[str, str]) -> None:
        proto = clean_forwarded_proto(headers.get("x-forwarded-proto"))
        if proto:
            scope["scheme"] = proto if scope["type"] == "http" else {"http": "ws", "https": "wss"}[proto]
        host = clean_forwarded_host(headers.get("x-forwarded-host"))
        if host:
            scope["headers"] = [(k, v) for k, v in scope["headers"] if k.lower() != b"host"] + [(b"host", host.encode())]
        if self.root_path:
            scope["root_path"] = self.root_path

    @staticmethod
    def _host(scope: Scope) -> str | None:
        for k, v in scope["headers"]:
            if k.lower() == b"host":
                return v.decode("latin-1")
        return None

    @staticmethod
    async def _refuse(scope: Scope, receive: Receive, send: Send, reason: str, nonce: str) -> None:
        body = json.dumps({"error": reason}).encode()
        await send({"type": "http.response.start", "status": 403, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
            (b"content-security-policy", csp(nonce).encode()), (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"), (b"cross-origin-resource-policy", b"same-origin")]})
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _refuse_host(scope: Scope, send: Send, nonce: str) -> None:
        """421 with a page (or JSON under /api/) that names the host seen and the setting that allows it."""
        seen = SecurityMiddleware._host(scope) or ""
        seen = "".join(c for c in seen[:80] if c.isprintable()) or "(none)"
        setting = f"PLEXIAC_ALLOWED_HOSTS={host_name(seen) or seen}"
        path = scope.get("path", "")
        if "/api/" in path[:len(scope.get("root_path", "")) + 5]:
            body = json.dumps({"error": f"{HOST_REFUSAL} Host seen: {seen}. Setting: {setting}", "field": "host"}).encode()
            ctype = b"application/json"
        else:
            from plexiac.web.render import env
            body = env.get_template("host_refused.html").render(seen=seen, setting=setting, message=HOST_REFUSAL).encode()
            ctype = b"text/html; charset=utf-8"
        await send({"type": "http.response.start", "status": 421, "headers": [
            (b"content-type", ctype), (b"content-length", str(len(body)).encode()),
            (b"content-security-policy", csp(nonce).encode()), (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"), (b"cross-origin-resource-policy", b"same-origin")]})
        await send({"type": "http.response.body", "body": body})
