"""HTML pages: Settings, Status and first-run Setup.

Every page works as a plain document: each action is a link or a POST form that answers with a redirect or a page.
htmx and the small scripts only enhance them. The handlers call the same in-process functions the
JSON API routes use (`web/api.py`, `web/api_plex.py`); nothing here goes over HTTP.
"""
from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import json
import re
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse

from plexiac import settings
from plexiac.crawler.coverage import EXPORT_HEADER, EXPORT_STATES, bucket_items, export_chunk, language_counts
from plexiac.crawler.readers import readers_available
from plexiac.crawler.sync_all import sync_libraries
from plexiac.crawler.worker import WAITING
from plexiac.models import READER_SETTING
from plexiac.plex import connection
from plexiac.subtitles.langs import NAMES
from plexiac.web import api, api_plex
from plexiac.web.api import ApiError
from plexiac.web.params import Whole
from plexiac.web.render import render, url

router = APIRouter()

PAGE_SIZE = 50


# ---- shared helpers -----------------------------------------------------------------------------------------------

def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def _redirect(request: Request, path: str) -> RedirectResponse:
    return RedirectResponse(url(request, path), status_code=303)


def _as_json(request: Request, body: dict[str, Any]) -> Request:
    """A copy of the request whose JSON body is `body`, so a form can call the handler a JSON client calls.
    shortcut: relies on Starlette caching the parsed body in `_json`; replace when the API handlers take plain
    arguments."""
    clone = Request(request.scope, request.receive)
    clone._json = body
    return clone


def _basename(path: str | None) -> str:
    """Only the file name of a path, whichever kind of separator it uses."""
    return re.split(r"[\\/]", path.rstrip("\\/"))[-1] if path else ""


def _size(n: float) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1000
    return ""


def _number(n: int) -> str:
    return f"{n:,}"


async def _read_form(request: Request) -> dict[str, str]:
    form = await request.form()
    return {k: v for k, v in form.items() if isinstance(v, str)}


async def _noop_sync(con: Any, client: Any, library_id: int) -> None:
    """Lets `sync_libraries` refresh the library list without reading any items."""
    return None


# ==== Setup ===========================================================================================================

STEPS = ("Connect", "Server", "Libraries", "Files", "Start")
BACK = ("/", "/setup/connect", "/setup/server?pick=1", "/setup/libraries", "/setup/files")      # where the arrow goes, per step; ?pick keeps the one-server skip from sending the arrow forward again


def _setup(request: Request, template: str, step: int, status_code: int = 200, **ctx: Any) -> HTMLResponse:
    return render(request, template, status_code=status_code, title=f"Set up {step} of {len(STEPS)}", nav="status",
                  step=step, steps=STEPS, back=url(request, BACK[step - 1]), **ctx)


async def _current_setup_path(request: Request) -> str:
    step = (await api.setup_step(request))["step"]
    if step == "connect":
        return "/setup/server" if api_plex._pending(request)["token"] else "/setup/connect"
    return {"libraries": "/setup/libraries", "files": "/setup/files", "done": "/setup/start"}[step]


@router.get("/setup")
async def setup_index(request: Request) -> Response:
    return _redirect(request, await _current_setup_path(request))


def _configured(request: Request) -> bool:
    return connection.resolve(request.app.state.cfg, request.app.state.con) is not None


# -- 1. connect --

def _connect_page(request: Request, status_code: int = 200, **ctx: Any) -> HTMLResponse:
    base = {"pin": None, "errors": {}, "address": "", "manual_open": False, "notice": None}
    base.update(ctx)
    return _setup(request, "setup_connect.html", 1, status_code, **base)


def _digits(raw: str) -> bool:
    """A short run of plain digits: safe to hand to int()."""
    return raw.isascii() and raw.isdigit() and len(raw) <= 12


def _pin_from_query(request: Request) -> dict[str, Any] | None:
    pin, code = request.query_params.get("pin", ""), request.query_params.get("code", "")
    if _digits(pin) and re.fullmatch(r"[A-Za-z0-9]{3,12}", code):
        return {"id": int(pin), "code": code.upper()}
    return None


@router.get("/setup/connect", response_class=HTMLResponse)
async def setup_connect(request: Request) -> HTMLResponse:
    return _connect_page(request, pin=_pin_from_query(request))


@router.post("/setup/connect/pin")
async def setup_connect_pin(request: Request) -> Response:
    try:
        pin = await api_plex.start_pin(request)
    except ApiError as e:
        return _connect_page(request, 502, errors={"pin": e.message})
    return _redirect(request, f"/setup/connect?pin={pin['id']}&code={pin['code']}")


@router.post("/setup/connect/check")
async def setup_connect_check(request: Request) -> Response:
    form = await _read_form(request)
    code = form.get("code", "")
    pin_id = form.get("pin", "")
    pin = {"id": int(pin_id), "code": code.upper()} if _digits(pin_id) and re.fullmatch(r"[A-Za-z0-9]{3,12}", code) else None
    if pin is None:
        return _redirect(request, "/setup/connect")
    try:
        result = await api_plex.poll_pin(request, pin["id"])
    except ApiError as e:
        return _connect_page(request, 200 if e.status == 404 else 502, errors={"pin": e.message}, pin=None if e.status == 404 else pin)
    if result.get("done"):
        return _redirect(request, "/setup/server")
    return _connect_page(request, pin=pin, notice="Not yet. Enter the code on plex.tv/link, then check again.")


@router.post("/setup/connect/manual")
async def setup_connect_manual(request: Request) -> Response:
    form = await _read_form(request)
    address, token = form.get("url", ""), form.get("token", "")
    try:
        await api_plex.choose_server(_as_json(request, {"url": address, "token": token}))
    except ApiError as e:
        # The token is never put back in the page; the person types it again.
        return _connect_page(request, 200, errors={e.field or "url": e.message}, address=address.strip(), manual_open=True)
    return _redirect(request, "/setup/libraries")


# -- 2. server --

_LABELS = {"local": "On this network", "remote": "Remote", "relay": "Through the Plex relay (slower)"}


async def _server_ctx(request: Request) -> dict[str, Any]:
    found = await api_plex.list_servers(request)
    servers = []
    for s in found["servers"]:
        choices = [{"uri": c["uri"], "label": _LABELS["relay" if c["relay"] else "local" if c["local"] else "remote"]}
                   for c in s["connections"]]
        servers.append({"name": s["name"], "owned": s["owned"], "choices": choices})
    return {"servers": servers}


async def _server_page(request: Request, status_code: int = 200, errors: dict[str, str] | None = None,
                       chosen: str = "") -> Response:
    try:
        ctx = await _server_ctx(request)
    except ApiError as e:
        if e.status == 409:
            return _connect_page(request, notice=e.message)
        return _setup(request, "setup_server.html", 2, 502, servers=[], errors={"servers": e.message}, chosen="")
    first = next((c["uri"] for s in ctx["servers"] for c in s["choices"]), "")
    return _setup(request, "setup_server.html", 2, status_code, errors=errors or {}, chosen=chosen or first, **ctx)


async def _choose_server(request: Request, uri: str) -> Response:
    """Save the chosen address (the same validation for the form and for the one-server skip), then fetch the libraries."""
    try:
        await api_plex.choose_server(_as_json(request, {"uri": uri}))
    except ApiError as e:
        return await _server_page(request, 200, {e.field or "uri": e.message}, uri)
    failed = await _refresh_libraries(request)          # the next step shows the list this fetches
    if failed:
        return await _libraries_page(request, 200, refresh_error=failed)
    return _redirect(request, "/setup/libraries")


@router.get("/setup/server", response_class=HTMLResponse)
async def setup_server(request: Request) -> Response:
    if "pick" not in request.query_params:
        try:
            servers = (await _server_ctx(request))["servers"]
        except ApiError:
            servers = []                                # the page below shows the error
        if len(servers) == 1 and len(servers[0]["choices"]) == 1:
            return await _choose_server(request, servers[0]["choices"][0]["uri"])
    return await _server_page(request)


@router.post("/setup/server")
async def setup_server_save(request: Request) -> Response:
    form = await _read_form(request)
    return await _choose_server(request, form.get("uri", ""))


# -- 3. libraries --

async def _refresh_libraries(request: Request) -> str | None:
    """Ask Plex for the library list and store it. Only a POST calls this; a page load never reaches Plex. Returns a
    plain-words message when it failed."""
    app = request.app
    if app.state.sync["running"]:
        return None
    try:
        client = app.state.client_factory()
        try:
            await sync_libraries(app.state.con, client, _noop_sync)
        finally:
            if hasattr(client, "aclose"):
                await client.aclose()
    except Exception:   # any failure is reported in plain words without its text, which could carry an address
        return "Could not get the libraries from Plex. Check that it is running, then try again."
    return None


async def _libraries_page(request: Request, status_code: int = 200, error: str | None = None,
                          refresh_error: str | None = None, enabled: set[int] | None = None) -> Response:
    """Shows what is stored. Refreshing from Plex is its own POST."""
    if not _configured(request):
        return _redirect(request, "/setup/connect")
    app = request.app
    libs = (await api.list_libraries(request))["libraries"]
    for lib in libs:
        lib["on"] = (lib["id"] in enabled) if enabled is not None else lib["enabled"]
    sync = app.state.sync
    return _setup(request, "setup_libraries.html", 3, status_code, libraries=libs, error=error,
                  refresh_error=refresh_error, sync=sync, sync_failed=bool(sync.get("error")),
                  sync_done=bool(sync.get("stats")) and not sync["running"],
                  items_found=sum(lib["items"] for lib in libs),
                  server_name=connection.state(app.state.cfg, app.state.con)["server_name"])


@router.get("/setup/libraries", response_class=HTMLResponse)
async def setup_libraries(request: Request) -> Response:
    return await _libraries_page(request)


@router.post("/setup/libraries/refresh")
async def setup_libraries_refresh(request: Request) -> Response:
    await _read_form(request)
    if not _configured(request):
        return _redirect(request, "/setup/connect")
    failed = await _refresh_libraries(request)
    if failed:
        return await _libraries_page(request, 200, refresh_error=failed)
    return _redirect(request, "/setup/libraries")


@router.post("/setup/libraries")
async def setup_libraries_save(request: Request) -> Response:
    form = await _read_form(request)
    libs = (await api.list_libraries(request))["libraries"]
    on = {lib["id"] for lib in libs if f"lib_{lib['id']}" in form}
    if not on:
        return await _libraries_page(request, 200, error="Turn on at least one library to continue.", enabled=on)
    for lib in libs:
        await api.update_library(_as_json(request, {"enabled": lib["id"] in on}), lib["id"])
    needs_sync = any(lib["id"] in on and lib["synced_at"] is None for lib in libs)
    if not needs_sync:
        return _redirect(request, "/setup/files")
    try:
        await api.start_sync(request)
    except ApiError as e:
        if e.status != 409:      # already running is fine: the page shows its progress
            return await _libraries_page(request, 200, error=e.message, enabled=on)
    return _redirect(request, "/setup/libraries")


# -- 4. files --

def _mapping_rows(form: dict[str, str] | None, saved: list[list[str]]) -> list[dict[str, Any]]:
    """Rows for the editor: the typed rows when a form came back, else the saved ones, plus one blank row."""
    if form is None:
        rows = [{"plex": a, "local": b, "remove": False} for a, b in saved]
    else:
        rows = []
        for i in sorted({int(m.group(1)) for k in form if (m := re.fullmatch(r"map_plex_(\d{1,3})", k))}):
            rows.append({"plex": form.get(f"map_plex_{i}", ""), "local": form.get(f"map_local_{i}", ""),
                         "remove": f"map_remove_{i}" in form})
        rows = [r for r in rows if r["plex"] or r["local"] or r["remove"]]
    return rows


def _parse_mappings(form: dict[str, str]) -> tuple[list[list[str]], dict[int, dict[str, str]]]:
    """The pairs to save and, per row index, the messages for the fields that are missing."""
    pairs: list[list[str]] = []
    errors: dict[int, dict[str, str]] = {}
    indexes = sorted({int(m.group(1)) for k in form if (m := re.fullmatch(r"map_plex_(\d{1,3})", k))})
    row = 0
    for i in indexes:
        a, b = form.get(f"map_plex_{i}", "").strip(), form.get(f"map_local_{i}", "").strip()
        if f"map_remove_{i}" in form or not (a or b):
            continue
        if not a:
            errors[row] = {"plex": "Enter the folder Plex reports for these files."}
        if not b:
            errors[row] = {**errors.get(row, {}), "local": "Enter the folder where those files are on this machine."}
        pairs.append([a, b])
        row += 1
    return pairs, errors


async def _files_ctx(request: Request, form: dict[str, str] | None = None,
                     errors: dict[int, dict[str, str]] | None = None, test: bool = False,
                     stored: bool = False) -> dict[str, Any]:
    """`test` opens a sample file per library now (a POST only). `stored` lists what the last test left, with no
    outside work; with neither, no results are listed."""
    con = request.app.state.con
    saved = settings.get(con, "path_mappings")
    results = []
    last = getattr(request.app.state, "path_report", None) or {}
    if stored and not test:
        for lib in con.execute("SELECT id, title, locations, path_ok FROM library WHERE enabled = 1 AND path_ok IS NOT NULL "
                               "ORDER BY title"):
            folders = json.loads(lib["locations"])
            results.append(last.get(lib["id"]) or {"title": lib["title"], "file": "", "readable": bool(lib["path_ok"]),
                                                    "folder": folders[0] if folders else ""})
    if test:
        report = (await run_in_threadpool(api.check_library_paths, request))["libraries"]
        libs = {r["id"]: r for r in con.execute("SELECT id, enabled, locations FROM library")}
        request.app.state.path_report = last = {}
        for r in report:
            lib = libs.get(r["library_id"])
            if lib is None or not lib["enabled"]:
                continue
            plex_path = r["plex_path"] or ""
            folders = json.loads(lib["locations"])
            folder = next((f for f in folders if plex_path.startswith(f)), None) or (folders[0] if folders else "")
            results.append({"title": r["title"], "file": _basename(plex_path), "readable": r["readable"], "folder": folder})
            last[r["library_id"]] = results[-1]
    rows = _mapping_rows(form, saved)
    first_bad = next((r["folder"] for r in results if not r["readable"]), "")
    has_libraries = con.execute("SELECT 1 FROM library WHERE enabled = 1 LIMIT 1").fetchone() is not None
    return {"results": results, "has_libraries": has_libraries, "rows": rows, "row_errors": errors or {}, "all_ok": bool(results) and all(r["readable"] for r in results),
            "suggest": first_bad if not any(not r["remove"] for r in rows) else ""}


@router.get("/setup/files", response_class=HTMLResponse)
async def setup_files(request: Request) -> Response:
    if not _configured(request):
        return _redirect(request, "/setup/connect")
    return _setup(request, "setup_files.html", 4, **await _files_ctx(request, stored=True))


@router.post("/setup/files/test")
async def setup_files_test(request: Request) -> Response:
    await _read_form(request)
    if not _configured(request):
        return _redirect(request, "/setup/connect")
    await _files_ctx(request, test=True)
    return _redirect(request, "/setup/files")


@router.post("/setup/files")
async def setup_files_save(request: Request) -> Response:
    form = await _read_form(request)
    pairs, errors = _parse_mappings(form)
    if errors:
        return _setup(request, "setup_files.html", 4, 200, **await _files_ctx(request, form, errors, stored=True))
    try:
        await api.put_settings(_as_json(request, {"path_mappings": pairs}))
    except ApiError as e:
        return _setup(request, "setup_files.html", 4, 200, **await _files_ctx(request, form, {0: {"plex": e.message}},
                                                                              stored=True))
    await _files_ctx(request, test=True)                # "Save and test again": the new mapping is tried now
    return _redirect(request, "/setup/files")


# -- 5. start --

@router.get("/setup/start", response_class=HTMLResponse)
async def setup_start(request: Request) -> Response:
    if not _configured(request):
        return _redirect(request, "/setup/connect")
    con = request.app.state.con
    libs = [lib for lib in (await api.list_libraries(request))["libraries"] if lib["enabled"]]
    return _setup(request, "setup_start.html", 5, libraries=libs, items=sum(lib["items"] for lib in libs),
                  unreadable=sum(1 for lib in libs if lib["path_ok"] is not True),
                  server_name=connection.state(request.app.state.cfg, con)["server_name"], error=None)


@router.post("/setup/start")
async def setup_start_go(request: Request) -> Response:
    await api.crawler_resume(request)
    try:
        await api.start_sync(request)
    except ApiError as e:
        if e.status != 409:
            libs = [lib for lib in (await api.list_libraries(request))["libraries"] if lib["enabled"]]
            return _setup(request, "setup_start.html", 5, 200, libraries=libs, items=sum(lib["items"] for lib in libs),
                          unreadable=0, server_name=None, error=e.message)
    return _redirect(request, "/status?done=started")


# ==== Status ==========================================================================================================

STATE_ORDER = ("indexed", "pending", "none", "bitmap", "captions", "foreign", "failed")
# What a title's state is called when one title is shown (Find a title, the coverage list heading).
STATE_LABELS = {
    "indexed": "Searchable", "pending": "Not read yet", "none": "No subtitles",
    "bitmap": "Picture subtitles only", "captions": "Closed captions only", "foreign": "Other language only",
    "failed": "Could not be read",
}
# The same states as a count: one line each, a link to the list. {n} is the number with thousands separators.
STATE_COUNT = {
    "pending": ("{n} title not read yet", "{n} titles not read yet"),
    "none": ("{n} title has no subtitles", "{n} titles have no subtitles"),
    "bitmap": ("{n} title has picture subtitles only", "{n} titles have picture subtitles only"),
    "captions": ("{n} title has closed captions only", "{n} titles have closed captions only"),
    "foreign": ("{n} title has subtitles in another language only", "{n} titles have subtitles in another language only"),
    "failed": ("{n} title could not be read", "{n} titles could not be read"),
}
DONE_TEXT = {"started": "Reading started.", "paused": "Paused.", "resumed": "Reading again.",
             "synced": "Syncing with Plex.", "cleared": "Cache cleared.", "busy": "Already syncing.",
             "rebuilding": "Reading all titles again.", "retried": "Trying the failed titles again.", "rebuild_busy": "Already busy."}
FIND_LIMIT = 8


def describe_indexer(crawler: dict[str, Any]) -> dict[str, Any]:
    """Plain words for what the indexer is doing: a short title, and the reason when there is one."""
    state, reason = crawler.get("state", "unknown"), crawler.get("reason") or ""
    low = reason.lower()
    tone, slow = "ok", ""
    if state == "running":
        title = "Reading subtitles"
    elif state == "slowed":
        tone = "warn"
        slow = reason                      # a plain sentence from the crawler, e.g. "Reading slowly while Plex is playing."
        title, reason = reason.rstrip("."), ""
    elif state == "paused":
        tone = "warn"
        if "turned off" in low:
            title = "Switched off"
        elif "from the status page" in low:
            title, reason = "Paused by you", ""
        else:
            title = "Paused"
    elif state == "idle":
        title, tone = "Idle", "info"
    elif state in ("stopped", "unknown"):
        title, tone = "Not running", "danger"
    else:
        title, tone = "Starting", "info"
    return {"title": title, "reason": reason, "tone": tone, "paused": state == "paused" and "status page" in low,
            "state": state, "slow": slow}


def _counts(con: Any) -> dict[str, int]:
    """Titles per state across the libraries that are turned on."""
    rows = con.execute("SELECT i.sub_state, COUNT(*) FROM item i JOIN library l ON l.id = i.library_id "
                       "WHERE i.gone = 0 AND l.enabled = 1 GROUP BY i.sub_state")
    return {state: n for state, n in rows}


def _read_status_data(request: Request) -> dict[str, Any]:
    """Runs in the threadpool, on that thread's read connection."""
    con = api._read(request)
    failed = con.execute(
        "SELECT i.id, i.kind, i.title, i.show_title, i.season, i.episode, i.year, i.sub_detail, l.title AS library "
        "FROM item i JOIN library l ON l.id = i.library_id "
        "WHERE i.gone = 0 AND l.enabled = 1 AND i.sub_state = 'failed' ORDER BY i.id DESC LIMIT 8").fetchall()
    items = []
    for r in failed:
        detail = json.loads(r["sub_detail"]) if r["sub_detail"] else {}
        items.append({**dict(r), "reason": detail.get("reason")})
    return {"counts": _counts(con), "failed": items}


def _title_line(it: dict[str, Any]) -> dict[str, str]:
    show = it.get("show_title")
    ep = f"S{it['season']:02d} E{it['episode']:02d}" if it.get("season") is not None and it.get("episode") is not None else ""
    return {"name": show or it["title"], "episode": ep, "sub": it["title"] if show else (str(it["year"]) if it.get("year") else "")}


def _lead(counts: dict[str, int], indexer: dict[str, Any]) -> str:
    total, done, waiting = sum(counts.values()), counts.get("indexed", 0), counts.get("pending", 0)
    if not total:
        return "No titles yet."
    if done == total:
        return "Everything is searchable."
    ratio = f"{_number(done)} of {_number(total)} titles are searchable."
    if not waiting:
        return ratio[0].upper() + ratio[1:]
    if indexer["slow"]:
        return f"{indexer['slow']} {ratio}"
    return f"{'Paused' if indexer['paused'] else 'Still reading subtitles'}. {ratio}"


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _find_titles(con: Any, q: str) -> list[dict[str, Any]]:
    """Up to FIND_LIMIT titles whose name contains `q`, each with its state. Reads the item table only."""
    q = q.strip()[:100]
    if not q:
        return []
    like = _like(q)
    rows = con.execute(
        "SELECT i.id, i.kind, i.title, i.show_title, i.season, i.episode, i.year, i.sub_state FROM item i "
        "JOIN library l ON l.id = i.library_id "
        "WHERE i.gone = 0 AND l.enabled = 1 AND (i.title LIKE ?1 ESCAPE '\\' OR i.show_title LIKE ?1 ESCAPE '\\') "
        "ORDER BY (COALESCE(i.show_title, i.title) LIKE ?2 ESCAPE '\\') DESC, COALESCE(i.show_title, i.title), "
        "i.season, i.episode, i.title LIMIT ?3", (like, like[1:], FIND_LIMIT)).fetchall()
    return [{**_title_line(dict(r)), "state": r["sub_state"], "label": STATE_LABELS[r["sub_state"]],
             "ok": r["sub_state"] == "indexed"} for r in rows]


async def _status_counts_ctx(request: Request, flash: str | None = None, flash_tone: str = "ok") -> dict[str, Any]:
    """What the sentence, the bar, Pause and the reasons need: counts and the indexer, nothing else."""
    app = request.app
    crawler = app.state.crawler.status()
    data = await run_in_threadpool(_read_status_data, request)
    counts, indexer = data["counts"], describe_indexer(crawler)
    total = sum(counts.values())
    reasons = []
    for state in STATE_ORDER[1:]:
        n = counts.get(state, 0)
        if n:
            one, many = STATE_COUNT[state]
            reasons.append({"state": state, "text": (one if n == 1 else many).format(n=_number(n)),
                            "href": url(request, f"/status/coverage?state={state}")})
    done = counts.get("indexed", 0)
    return {"indexer": indexer, "crawler": crawler, "lead": _lead(counts, indexer), "total": total,
            "waiting": counts.get("pending", 0), "done": done, "pct": f"{done * 100 // total}%" if total else "0%",
            "reasons": reasons, "failed_rows": data["failed"], "flash": flash, "flash_tone": flash_tone}


async def _status_ctx(request: Request, flash: str | None = None, flash_tone: str = "ok") -> dict[str, Any]:
    """The whole page: the counts, plus the cache, saved store, workers, sync and failures inside Details."""
    ctx = await _status_counts_ctx(request, flash, flash_tone)
    app, crawler = request.app, ctx["crawler"]
    media = getattr(app.state, "media", None)
    cache = encoder = dv5 = decoding = None
    if media is not None:
        decoding = _decoding_line(media.hw)
        dv5 = "Vulkan tone mapping" if getattr(media, "dv5_placebo", False) else "Basic conversion, colours may be off"
        usage = await run_in_threadpool(media.cache.usage)
        cache = {"used": _size(usage["bytes"]), "cap": _size(usage["cap"]), "entries": _number(usage["entries"])}
        st = media.runner.stats()
        encoder = {"running": st.get("running", 0), "waiting": st.get("waiting", 0)}
    saved = None
    if hasattr(app.state, "con"):
        from plexiac.media import history
        used = await run_in_threadpool(lambda: history.usage(api._read(request)))
        saved = {"used": _size(used["bytes"]), "cap": _size(used["cap"]), "entries": _number(used["entries"])}
    sync = dict(app.state.sync)
    failed = ctx.pop("failed_rows")
    return {**ctx, "sync": sync, "rebuild": dict(app.state.rebuild), "last_sync": await run_in_threadpool(lambda: _last_sync(api._read(request))),
            "search_ready": app.state.search_ready.is_set(),
            "media_ready": bool(getattr(app.state, "media_ready", False)),
            "cache": cache, "saved": saved, "encoder": encoder, "dv5": dv5, "decoding": decoding,
            "failed": [{**f, **_title_line(f)} for f in failed],
            "error_count": int(crawler.get("errors") or 0),
            "rate": crawler.get("items_per_minute"), "current": _current_line(crawler)}


def _ago(seconds: float) -> str:
    """How long ago, in the largest whole unit."""
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if (n := int(seconds // size)) > 0:
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "Just now"


def _last_sync(con: Any) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (api.SYNCED_KEY,)).fetchone()
    return _ago(max(0.0, time.time() - float(row[0]))) if row else None


def _decoding_line(hw: Any) -> str:
    """Which part of the machine decodes video, and why not the graphics card when one is there."""
    if hw.device:
        return "Graphics card, with the processor for files it cannot read"
    if hw.failed:
        return "Processor, because the graphics card failed and was switched off"
    return "Processor, because the graphics card did not work" if hw.present else "Processor"


def _current_line(crawler: dict) -> str | None:
    """What is being read now. A plain job and a slow reader job can run together: both are named, so the line is true."""
    title = (crawler.get("current") or {}).get("title")
    also = crawler.get("also_reading")
    return f"{title} and {also}" if title and also else title


@router.get("/status", response_class=HTMLResponse)
async def status_page(request: Request, q: str = "") -> HTMLResponse:
    ctx = await _status_ctx(request, flash=DONE_TEXT.get(request.query_params.get("done", "")))
    version = await api.version_info(request)
    found = await run_in_threadpool(lambda: _find_titles(api._read(request), q)) if q.strip() else None
    return render(request, "status.html", title="Status", nav="status", version=version, q=q.strip()[:100],
                  found=found, **ctx)


@router.get("/status/live", response_class=HTMLResponse)
async def status_live(request: Request) -> HTMLResponse:
    return render(request, "_status_live.html", oob=True, **await _status_counts_ctx(request))


@router.get("/status/details", response_class=HTMLResponse)
async def status_details(request: Request) -> HTMLResponse:
    return render(request, "_status_details.html", version=await api.version_info(request),
                  **await _status_ctx(request))


@router.get("/status/title", response_class=HTMLResponse)
async def status_title(request: Request, q: str = "") -> HTMLResponse:
    """The answer to "Find a title": a fragment. It reads the item table only."""
    found = await run_in_threadpool(lambda: _find_titles(api._read(request), q))
    return render(request, "_status_title.html", q=q.strip()[:100], found=found if q.strip() else None)


async def _status_answer(request: Request, done: str, tone: str = "ok") -> Response:
    if _is_htmx(request):
        return render(request, "_status_live.html", oob=True, **await _status_counts_ctx(request, flash=DONE_TEXT[done], flash_tone=tone))
    return _redirect(request, f"/status?done={done}")


@router.post("/status/pause")
async def status_pause(request: Request) -> Response:
    await api.crawler_pause(request)
    return await _status_answer(request, "paused")


@router.post("/status/resume")
async def status_resume(request: Request) -> Response:
    await api.crawler_resume(request)
    return await _status_answer(request, "resumed")


@router.post("/status/sync")
async def status_sync(request: Request) -> Response:
    try:
        await api.start_sync(request)
    except ApiError as e:
        if e.status == 409:
            return await _status_answer(request, "busy", "warn")
        if _is_htmx(request):
            return render(request, "_status_live.html", oob=True, **await _status_counts_ctx(request, flash=e.message, flash_tone="danger"))
        raise HTTPException(e.status, e.message) from None
    return await _status_answer(request, "synced")


@router.post("/status/retry")
async def status_retry(request: Request) -> Response:
    """Queue every title that could not be read once more."""
    from plexiac.index.maintenance import retry_failed
    if request.app.state.rebuild["running"]:
        return await _status_answer(request, "rebuild_busy", "warn")

    def run() -> None:
        con = request.app.state.con_factory()
        try:
            retry_failed(con)
        finally:
            con.close()
    await run_in_threadpool(run)
    return await _status_answer(request, "retried")


@router.get("/status/rebuild", response_class=HTMLResponse)
async def status_rebuild_confirm(request: Request) -> HTMLResponse:
    """The question before a rebuild: what it does and what stays."""
    return render(request, "rebuild_confirm.html", title="Read all again", nav="status")


def _run_rebuild(app: Any) -> None:
    """On its own thread and connection. Stops at the next chunk when the app is shutting down."""
    from plexiac.index.maintenance import rebuild_index
    state = app.state.rebuild

    def progress(done: int, total: int) -> None:
        state["done"], state["total"] = done, total
        if state["stop"]:
            raise InterruptedError("stopped")

    con = app.state.con_factory()
    try:
        rebuild_index(con, progress=progress)
        state["error"] = None
    except InterruptedError:
        state["error"] = None       # the app is stopping; running it again finishes the job
    except Exception as e:
        state["error"] = f"Reading again failed: {e}"
    finally:
        con.close()
        state["running"] = False


async def _rebuild(app: Any) -> None:
    seen = app.state.language_changes
    await asyncio.to_thread(_run_rebuild, app)
    if seen != app.state.language_changes and not app.state.rebuild["stop"]:     # a sync was refused while it ran
        with contextlib.suppress(ApiError):
            api.begin_sync(app)


@router.post("/status/rebuild")
async def status_rebuild(request: Request) -> Response:
    app = request.app
    if app.state.rebuild["running"] or app.state.sync["running"]:
        return await _status_answer(request, "rebuild_busy", "warn")
    app.state.rebuild.update(running=True, done=0, total=0, error=None, stop=False)
    app.state.rebuild_task = asyncio.create_task(_rebuild(app))
    return await _status_answer(request, "rebuilding")


@router.post("/status/cache/clear")
async def status_cache_clear(request: Request) -> Response:
    media = getattr(request.app.state, "media", None)
    if media is not None:
        from plexiac.web.api_media import cache_clear
        await cache_clear(request)
    return await _status_answer(request, "cleared")


def _bucket_all(con: Any, state: str, limit: int, offset: int) -> list[dict[str, Any]]:
    """The titles in one state across the libraries that are turned on (`bucket_items` takes one library)."""
    rows = con.execute(
        "SELECT i.id, i.kind, i.title, i.show_title, i.season, i.episode, i.year, i.sub_detail FROM item i "
        "JOIN library l ON l.id = i.library_id WHERE i.gone = 0 AND l.enabled = 1 AND i.sub_state = ? "
        "ORDER BY COALESCE(i.show_title, i.title), i.season, i.episode, i.title LIMIT ? OFFSET ?",
        (state, limit, offset)).fetchall()
    return [{**dict(r), "reason": (json.loads(r["sub_detail"]) if r["sub_detail"] else {}).get("reason")} for r in rows]


@router.get("/status/coverage", response_class=HTMLResponse)
async def coverage_page(request: Request, library: Whole | None = None, state: str | None = None,
                        page: Whole = 1) -> Response:
    """The titles in one state: of one library, or of all the libraries that are turned on."""
    if state is None:
        return _redirect(request, "/status")
    if state not in STATE_LABELS or (state == "indexed" and library is None) or page < 1:
        raise HTTPException(404)
    con = request.app.state.con
    if library is not None and con.execute("SELECT 1 FROM library WHERE id = ?", (library,)).fetchone() is None:
        raise HTTPException(404)

    def load() -> list[dict[str, Any]]:
        read = api._read(request)
        if library is None:
            return _bucket_all(read, state, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)
        return bucket_items(read, library, state, limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE)
    items = await run_in_threadpool(load)
    more = len(items) > PAGE_SIZE
    rows = [{**it, **_title_line(it)} for it in items[:PAGE_SIZE]]
    base = f"/status/coverage?{f'library={library}&' if library is not None else ''}state={state}"
    save_url = url(request, f"/status/coverage.csv?{f'library={library}&' if library is not None else ''}state={state}")         if state in EXPORT_STATES else None
    return render(request, "coverage_list.html", title=STATE_LABELS[state], nav="status",
                  state_label=STATE_LABELS[state], rows=rows, page=page, save_url=save_url, first=(page - 1) * PAGE_SIZE + 1,
                  prev_url=url(request, f"{base}&page={page - 1}") if page > 1 else None,
                  next_url=url(request, f"{base}&page={page + 1}") if more else None)


@router.get("/status/coverage.csv")
async def coverage_csv(request: Request, state: str, library: Whole | None = None) -> Response:
    """The titles in one state as a spreadsheet file, for a separate tool that writes subtitle files. It is the owner's
    own list: it sits on the same host and origin checks as every page and is linked from no page a share link opens."""
    if state not in EXPORT_STATES:
        raise HTTPException(404)
    con = request.app.state.con
    if library is not None and con.execute("SELECT 1 FROM library WHERE id = ?", (library,)).fetchone() is None:
        raise HTTPException(404)
    cfg = request.app.state.cfg

    def chunk(after: int) -> tuple[list[tuple[Any, ...]], int, bool]:
        return export_chunk(api._read(request), cfg, state, library, after)

    def encode(rows: list[Any]) -> bytes:
        out = io.StringIO()
        csv.writer(out, lineterminator="\r\n").writerows(rows)
        return out.getvalue().encode("utf-8")

    async def body():
        yield b"\xef\xbb\xbf" + encode([EXPORT_HEADER])      # a byte order mark, so a spreadsheet reads UTF-8
        after, more = 0, True
        while more:
            rows, after, more = await run_in_threadpool(chunk, after)
            yield encode(rows)
    return StreamingResponse(body(), media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="no-subtitles-{state}.csv"', "Cache-Control": "no-store"})


# ==== Settings ========================================================================================================
# Five sections. Each is a small form that saves when it is changed: htmx posts it and swaps the section, a plain
# POST answers with a redirect. Every other stored setting keeps its value and leaves this page; the API still takes
# all of them.

PACES = (("gentle", "Gentle"), ("normal", "Normal"), ("fast", "Fast"))   # the numbers are in crawler/throttle.py
STORAGE_MB = (5000, 10000, 20000)      # 5, 10 and 20 GB for the saved store
SECTIONS = ("plex", "libraries", "reading", "languages", "readers", "storage", "look")
SAVED_TEXT = {"libraries": "Libraries saved.", "reading": "Reading pace saved.", "languages": "Languages saved.",
              "readers": "Choices saved.",
              "storage": "Storage saved.", "look": "Look saved."}
# The optional readers, in the order the page lists them: label, and one sentence that names the cost and the mistakes.
READERS_TEXT = {
    "ocr": ("Picture subtitles", "Reads subtitles that are drawn, not typed. Slow, uses the processor, and some words will be wrong."),
    "captions": ("Closed captions", "Reads recorded captions. Slow, and uses the processor. Words lag speech, are often upper case, and caption channels get mixed."),
    "speech": ("Speech", "For titles with no subtitles. Slow, and uses the processor. Music hides speech; some words are wrong."),
}
READER_UNAVAILABLE = "Not in this version yet."
BAD_CHOICE = "Choose one of the buttons."


def _gb(mb: int) -> str:
    return f"{mb / 1000:g} GB" if mb >= 1000 else f"{mb} MB"


async def _section_ctx(request: Request, sid: str, *, saved: str | None = None, error: str | None = None,
                       form: dict[str, str] | None = None) -> dict[str, Any]:
    app = request.app
    con = app.state.con
    stored = settings.all(con)
    ctx: dict[str, Any] = {"id": sid, "saved": saved, "error": error}
    if sid == "plex":
        ctx["plex"] = connection.state(app.state.cfg, con)
    elif sid == "libraries":
        libs = (await api.list_libraries(request))["libraries"]
        if form is not None:
            for lib in libs:
                lib["enabled"] = f"lib_{lib['id']}" in form
        ctx["libraries"] = libs
    elif sid == "reading":
        counts = await run_in_threadpool(lambda: _counts(api._read(request)))
        ctx["pace"] = stored["reading_pace"]
        ctx["paces"] = [{"id": i, "label": label} for i, label in PACES]
        ctx["count"] = f"{_number(counts.get('indexed', 0))} of {_number(sum(counts.values()))} titles searchable"
    elif sid == "languages":
        have = await run_in_threadpool(lambda: language_counts(api._read(request)))
        chosen = stored["subtitle_languages"]
        ctx["chosen"] = ", ".join(NAMES[c] for c in chosen)
        ctx["languages"] = [{"code": c, "name": name, "on": c in chosen,
                             "count": "" if not have.get(c) else "1 title" if have[c] == 1 else f"{_number(have[c])} titles"}
                            for c, name in NAMES.items()]
    elif sid == "readers":
        waiting = await run_in_threadpool(lambda: dict(api._read(request).execute(
            "SELECT j.lane, COUNT(*) " + WAITING + "GROUP BY j.lane").fetchall()))
        have = readers_available()
        ctx["readers"] = [{"id": lane, "label": label, "text": text, "on": bool(stored[READER_SETTING[lane]]),
                           "available": lane in have,
                           "waiting": (f"{_number(waiting[lane])} title waiting" if waiting[lane] == 1
                                       else f"{_number(waiting[lane])} titles waiting") if waiting.get(lane) else ""}
                          for lane, (label, text) in READERS_TEXT.items()]
        ctx["unavailable"] = READER_UNAVAILABLE
    elif sid == "storage":
        cap = stored["saved_cap_mb"]
        ctx["sizes"] = [{"mb": mb, "label": _gb(mb)} for mb in STORAGE_MB]
        ctx["other"] = _gb(cap) if cap not in STORAGE_MB else ""
        ctx["cap"] = cap
    elif sid == "look":
        ctx["themes"] = render_themes()
        ctx["current"] = stored["default_theme"]
    return ctx


def render_themes() -> list[dict[str, str]]:
    from plexiac.web.themes import THEMES
    return [{"id": t.id, "name": t.name} for t in THEMES]


async def _settings_page(request: Request, replace: dict[str, dict[str, Any]] | None = None,
                         saved: str | None = None) -> HTMLResponse:
    sections = []
    for sid in SECTIONS:
        sections.append(replace[sid] if replace and sid in replace
                        else await _section_ctx(request, sid, saved=SAVED_TEXT.get(sid) if saved == sid else None))
    return render(request, "settings.html", title="Settings", nav="status", sections=sections)


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request) -> HTMLResponse:
    saved = request.query_params.get("saved")
    return await _settings_page(request, saved=saved if saved in SAVED_TEXT else None)


@router.post("/settings/plex/disconnect")
async def settings_plex_disconnect(request: Request) -> Response:
    await _read_form(request)
    await api_plex.disconnect(request)
    return _redirect(request, "/setup/connect")


async def _done(request: Request, sid: str, error: str | None = None, form: dict[str, str] | None = None) -> Response:
    """Answer a save: the section for htmx, a redirect or the page for a plain POST."""
    if error is None and not _is_htmx(request):
        return _redirect(request, f"/settings?saved={sid}#sec-{sid}")
    ctx = await _section_ctx(request, sid, saved=SAVED_TEXT[sid] if error is None else None, error=error, form=form)
    if _is_htmx(request):
        return render(request, "_settings_one.html", s=ctx)
    return await _settings_page(request, {sid: ctx})     # shortcut: a refused plain POST answers 200, like the rest


async def _put(request: Request, body: dict[str, Any]) -> str | None:
    try:
        await api.put_settings(_as_json(request, body))
    except ApiError as e:
        return e.message
    return None


@router.post("/settings/{section}")
async def settings_save(request: Request, section: str) -> Response:
    if section not in SECTIONS or section == "plex":
        raise HTTPException(404)
    form = await _read_form(request)
    if section == "libraries":
        libs = (await api.list_libraries(request))["libraries"]
        for lib in libs:
            await api.update_library(_as_json(request, {"enabled": f"lib_{lib['id']}" in form}), lib["id"])
        return await _done(request, section)
    if section == "reading":
        pace = form.get("pace", "")
        if pace not in {i for i, _ in PACES}:
            return await _done(request, section, BAD_CHOICE)
        return await _done(request, section, await _put(request, {"reading_pace": pace}))
    if section == "languages":
        chosen = [c for c in NAMES if f"lang_{c}" in form]
        error = await _put(request, {"subtitle_languages": chosen})
        if error is None:
            with contextlib.suppress(ApiError):      # already syncing, or Plex not set up: the next sync uses them
                await api.start_sync(request)
        return await _done(request, section, error)
    if section == "readers":      # an unchecked or disabled switch is absent from the form, and means off
        return await _done(request, section, await _put(request, {key: lane in form for lane, key in READER_SETTING.items()}))
    if section == "storage":
        raw = form.get("size", "")
        if raw == "other":
            return await _done(request, section)
        if not _digits(raw) or int(raw) not in STORAGE_MB:
            return await _done(request, section, BAD_CHOICE)
        return await _done(request, section, await _put(request, {"saved_cap_mb": int(raw)}))
    theme = form.get("theme", "")                              # look
    if theme not in {t["id"] for t in render_themes()}:
        return await _done(request, section, BAD_CHOICE)
    return await _done(request, section, await _put(request, {"default_theme": theme}))
