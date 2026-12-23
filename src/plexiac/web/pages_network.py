"""Settings, Web address: the three values that decide how Plexiac is reached (extra names, proxy, sub-path).

They are ordinary settings (settings.py), stored with the others. Saving refreshes the rules the security middleware
holds in memory, so a change applies to the next request with no restart."""
from __future__ import annotations

import jinja2
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from plexiac import config, settings
from plexiac.db import transaction
from plexiac.media import links
from plexiac.web import render as web_render
from plexiac.web.render import render, url

router = APIRouter()

MAX_FIELD = 2000     # characters; the longest real value is a few names or ranges
LINK_FORM = {"links_endpoint": "endpoint", "links_bucket": "bucket", "links_key_id": "key_id",
             "links_secret": "secret", "links_public_url": "public_url"}     # setting name -> form field name


@jinja2.pass_context
def links_on(context: jinja2.runtime.Context) -> bool:
    """True when share links are set up. Every page can ask `{% if links_on() %}`; with nothing set it is false and
    the page shows nothing about links. Shortcut: a global of the template environment, because render.py belongs to
    the shell layer; it can become a value in render()'s context when that file is next open."""
    con = getattr(context["request"].app.state, "con", None)
    try:
        return con is not None and links.enabled(con)
    except Exception:  # shortcut: a database trouble hides the control; revisit if it masks a bug
        return False


web_render.env.globals["links_on"] = links_on


SECRET_FIELDS = {"links_secret"}


def _line(items: list[str]) -> str:
    return ", ".join(items)


def _page(request: Request, form: dict[str, str] | None = None, errors: dict[str, str] | None = None,
          saved: bool = False) -> HTMLResponse:
    stored = settings.all(request.app.state.con)
    values = form if form is not None else {"hosts": _line(stored["allowed_hosts"]),
                                            "proxies": _line(stored["trusted_proxies"]),
                                            "path": stored["root_path"]}
    for name, field in LINK_FORM.items():
        if name not in SECRET_FIELDS:
            values.setdefault(field, stored[name])
    return render(request, "settings_web.html", title="Web address", nav="status", values=values,
                  errors=errors or {}, saved=saved, secret_set=stored["links_secret_set"])


@router.get("/settings/web", response_class=HTMLResponse)
async def web_address_page(request: Request) -> HTMLResponse:
    return _page(request, saved=request.query_params.get("saved") == "1")


@router.post("/settings/web")
async def web_address_save(request: Request) -> Response:
    raw = await request.form()
    def text(key: str) -> str:                          # an uploaded file where words belong counts as nothing
        value = raw.get(key)
        return value if isinstance(value, str) else ""

    form = {key: text(key) for key in ("hosts", "proxies", "path")}
    checks = {"hosts": lambda v: list(config.parse_allowed_hosts(v, strict=True)),
              "proxies": lambda v: list(config.parse_trusted_proxies(v, strict=True)),
              "path": config.normalise_root_path}
    clean: dict[str, object] = {}
    errors: dict[str, str] = {}
    sent = {name: field for name, field in LINK_FORM.items() if field in raw}     # a form without these leaves them alone
    for field in sent.values():
        form[field] = text(field)
    forget = raw.get("forget_secret") is not None
    for key, check in checks.items():
        if len(form[key]) > MAX_FIELD:
            errors[key] = "This is too long."
            continue
        try:
            clean[key] = check(form[key])
        except ValueError as e:
            errors[key] = str(e)
    link_values: dict[str, str] = {}
    for name, field in sent.items():
        if len(form[field]) > MAX_FIELD:
            errors[field] = "This is too long."
        elif name in SECRET_FIELDS and not form[field].strip():
            continue                                    # an empty secret box leaves the stored one as it is
        else:
            try:
                link_values[name] = links.check_setting(name, form[field])
            except ValueError as e:
                errors[field] = str(e)
    for name in SECRET_FIELDS:
        form.pop(LINK_FORM[name], None)                 # a secret is never put back into the page
    if errors:
        return _page(request, form, errors)
    if forget:
        link_values["links_secret"] = ""
    con = request.app.state.con
    with transaction(con):
        settings.set(con, "allowed_hosts", clean["hosts"])
        settings.set(con, "trusted_proxies", clean["proxies"])
        settings.set(con, "root_path", clean["path"])
        for name, value in link_values.items():
            settings.set(con, name, value)
    request.app.state.network.load(con)
    return RedirectResponse(url(request, "/settings/web?saved=1"), status_code=303)
