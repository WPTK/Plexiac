"""Settings, Web address: the three values that decide how Plexiac is reached (extra names, proxy, sub-path).

They are ordinary settings (settings.py), stored with the others. Saving refreshes the rules the security middleware
holds in memory, so a change applies to the next request with no restart."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from plexiac import config, settings
from plexiac.db import transaction
from plexiac.web.render import render, url

router = APIRouter()

MAX_FIELD = 2000     # characters; the longest real value is a few names or ranges


def _line(items: list[str]) -> str:
    return ", ".join(items)


def _page(request: Request, form: dict[str, str] | None = None, errors: dict[str, str] | None = None,
          saved: bool = False) -> HTMLResponse:
    stored = settings.all(request.app.state.con)
    values = form if form is not None else {"hosts": _line(stored["allowed_hosts"]),
                                            "proxies": _line(stored["trusted_proxies"]),
                                            "path": stored["root_path"]}
    return render(request, "settings_web.html", title="Web address", nav="status", values=values,
                  errors=errors or {}, saved=saved)


@router.get("/settings/web", response_class=HTMLResponse)
async def web_address_page(request: Request) -> HTMLResponse:
    return _page(request, saved=request.query_params.get("saved") == "1")


@router.post("/settings/web")
async def web_address_save(request: Request) -> Response:
    raw = await request.form()
    form = {key: (raw.get(key) if isinstance(raw.get(key), str) else "") for key in ("hosts", "proxies", "path")}
    checks = {"hosts": lambda v: list(config.parse_allowed_hosts(v, strict=True)),
              "proxies": lambda v: list(config.parse_trusted_proxies(v, strict=True)),
              "path": config.normalise_root_path}
    clean: dict[str, object] = {}
    errors: dict[str, str] = {}
    for key, check in checks.items():
        if len(form[key]) > MAX_FIELD:
            errors[key] = "This is too long."
            continue
        try:
            clean[key] = check(form[key])
        except ValueError as e:
            errors[key] = str(e)
    if errors:
        return _page(request, form, errors)
    con = request.app.state.con
    with transaction(con):
        settings.set(con, "allowed_hosts", clean["hosts"])
        settings.set(con, "trusted_proxies", clean["proxies"])
        settings.set(con, "root_path", clean["path"])
    request.app.state.network.load(con)
    return RedirectResponse(url(request, "/settings/web?saved=1"), status_code=303)
