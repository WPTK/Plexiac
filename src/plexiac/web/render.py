"""Server-side HTML: the Jinja2 environment and the helpers every page uses.

Pages call `render(request, "name.html", **context)`. Templates receive `url(path)` (respects a proxy root path),
`static(path)` (versioned by query string), `csp_nonce`, the saved default theme and layout, and the nav state.
"""
from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

from plexiac import settings, version
from plexiac.web.themes import LAYOUT_IDS, LAYOUTS, THEME_IDS, THEMES

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES = WEB_DIR / "templates"
STATIC = WEB_DIR / "static"

env = Environment(
    loader=FileSystemLoader(TEMPLATES),
    autoescape=select_autoescape(["html", "svg", "xml"], default=True),
    trim_blocks=True,
    lstrip_blocks=True,
)


class VersionedStatic(StaticFiles):
    """Static files; a request that carries the version query string is cached for a year."""

    async def get_response(self, path: str, scope: Any):
        response = await super().get_response(path, scope)
        if response.status_code == 200 and b"v=" in scope.get("query_string", b""):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def static_app() -> VersionedStatic:
    return VersionedStatic(directory=STATIC)


def url(request: Request, path: str = "/") -> str:
    """A link to `path` on this app. A proxy that mounts the app under a sub-path sets the root path."""
    root = (request.scope.get("root_path") or "").rstrip("/")
    return f"{root}/{path.lstrip('/')}" if path else (root or "/")


def static_url(request: Request, path: str) -> str:
    return f"{url(request, '/static/' + path.lstrip('/'))}?v={version()}"


def csp_nonce(request: Request) -> str:
    """One nonce per request. A middleware that sets the Content-Security-Policy header reads the same value from
    `request.state.csp_nonce`; when none ran first, it is made here."""
    nonce = getattr(request.state, "csp_nonce", None)
    if not nonce:
        nonce = secrets.token_urlsafe(16)
        request.state.csp_nonce = nonce
    return nonce


def _default(request: Request, name: str, allowed: frozenset[str]) -> str:
    """The saved default for all devices; falls back to the shipped default when it is unset, unknown or the
    database is not available."""
    fallback = settings.DEFAULTS[name]
    con = getattr(request.app.state, "con", None)
    if con is None:
        return fallback
    try:
        value = settings.get(con, name)
    except Exception:  # shortcut: any database trouble falls back to the shipped default; revisit if it hides a bug
        return fallback
    return value if isinstance(value, str) and value in allowed else fallback


def render(request: Request, template: str, status_code: int = 200, **ctx: Any) -> HTMLResponse:
    base = {
        "request": request,
        "url": lambda path="/": url(request, path),
        "static": lambda path: static_url(request, path),
        "csp_nonce": csp_nonce(request),
        "default_theme": _default(request, "default_theme", THEME_IDS),
        "default_layout": _default(request, "default_layout", LAYOUT_IDS),
        "themes": THEMES,
        "layouts": LAYOUTS,
        "app_version": version(),
        "nav": None,
    }
    base.update(ctx)
    html = env.get_template(template).render(**base)
    return HTMLResponse(html, status_code=status_code)


ERROR_HEADINGS = {404: "Page not found", 500: "Something went wrong"}


def wants_html(request: Request) -> bool:
    """A browser page request: it prefers HTML and is not an API path. API paths always answer in JSON."""
    path = request.url.path
    root = (request.scope.get("root_path") or "").rstrip("/")
    if root and path.startswith(root + "/"):
        path = path[len(root):]
    return "text/html" in request.headers.get("accept", "") and not path.startswith("/api/")


def error_page(request: Request, status: int, message: str) -> HTMLResponse:
    """The error shown in the page shell: one heading, a plain sentence and a way back to Search."""
    heading = ERROR_HEADINGS.get(status, "That did not work")
    return render(request, "error.html", status_code=status, title=heading, heading=heading, message=message)
