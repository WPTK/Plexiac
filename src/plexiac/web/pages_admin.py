"""HTML pages: Saved, Status, Settings and Setup, plus the component kit used while developing the UI.

Setup, Status and Settings work as plain documents: every action is a link or a POST form that answers with a
redirect or a page. htmx and the small scripts only enhance them. The handlers call the same in-process functions the
JSON API routes use (`web/api.py`, `web/api_plex.py`); nothing here goes over HTTP.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from plexiac import settings
from plexiac.crawler.coverage import bucket_items
from plexiac.crawler.sync_all import sync_libraries
from plexiac.plex import connection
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


def _setup(request: Request, template: str, step: int, status_code: int = 200, **ctx: Any) -> HTMLResponse:
    return render(request, template, status_code=status_code, title=f"Set up: {STEPS[step - 1]}", nav="status",
                  step=step, steps=STEPS, **ctx)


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


def _pin_from_query(request: Request) -> dict[str, Any] | None:
    pin, code = request.query_params.get("pin", ""), request.query_params.get("code", "")
    if pin.isdigit() and re.fullmatch(r"[A-Za-z0-9]{3,12}", code):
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
    pin = {"id": int(pin_id), "code": code.upper()} if pin_id.isdigit() and re.fullmatch(r"[A-Za-z0-9]{3,12}", code) else None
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


@router.get("/setup/server", response_class=HTMLResponse)
async def setup_server(request: Request) -> Response:
    return await _server_page(request)


@router.post("/setup/server")
async def setup_server_save(request: Request) -> Response:
    form = await _read_form(request)
    uri = form.get("uri", "")
    try:
        await api_plex.choose_server(_as_json(request, {"uri": uri}))
    except ApiError as e:
        return await _server_page(request, 200, {e.field or "uri": e.message}, uri)
    failed = await _refresh_libraries(request)          # the next step shows the list this fetches
    if failed:
        return await _libraries_page(request, 200, refresh_error=failed)
    return _redirect(request, "/setup/libraries")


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
        return "Plexiac could not get the list of libraries from your Plex server. Check that it is running, then try again."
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
    request.app.state.crawler.resume()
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
STATE_LABELS = {
    "indexed": "Indexed", "pending": "Waiting to be read", "none": "No subtitles",
    "bitmap": "Picture subtitles only", "captions": "Closed captions only", "foreign": "Other language only",
    "failed": "Could not be read",
}
STATE_HELP = {
    "indexed": "Searchable now.", "pending": "In the queue; the indexer has not reached these yet.",
    "none": "No subtitle track was found.", "bitmap": "The subtitles are pictures, which cannot be searched.",
    "captions": "Only closed captions inside the video were found.", "foreign": "Only subtitles in another language.",
    "failed": "Something went wrong reading these.",
}
DONE_TEXT = {"started": "Indexing has started.", "paused": "Indexing is paused.", "resumed": "Indexing is running again.",
             "synced": "Plexiac is checking Plex for new and changed titles.", "cleared": "The picture cache is empty.",
             "busy": "A check of Plex is already running."}


def describe_indexer(crawler: dict[str, Any]) -> dict[str, str]:
    """Plain words for what the indexer is doing: a short title, and the reason when there is one."""
    state, reason = crawler.get("state", "unknown"), crawler.get("reason") or ""
    low = reason.lower()
    tone = "ok"
    if state == "running":
        title = "Reading subtitles"
    elif state == "slowed":
        tone = "warn"
        title = ("Slowed down: cannot see Plex playback" if ("could not" in low or "cannot" in low)
                 else "Slowed down: someone is watching")
    elif state == "paused":
        tone = "warn"
        if "transcod" in low:
            title = "Paused for a transcode"
        elif low.startswith("quiet hours"):
            m = re.search(r"\(\d{2}:\d{2}-(\d{2}:\d{2})\)", reason)
            title = f"Quiet hours until {m.group(1)}" if m else "Quiet hours"
        elif "playing" in low:
            title = "Paused: someone is watching"
        elif "turned off" in low:
            title = "Switched off"
        elif "from the status page" in low:
            title = "Paused by you"
        else:
            title = "Paused"
    elif state == "idle":
        title, tone = "Idle", "info"
    elif state in ("stopped", "unknown"):
        title, tone = "Not running", "danger"
    else:
        title, tone = "Starting", "info"
    return {"title": title, "reason": reason, "tone": tone, "paused": state == "paused" and "status page" in low,
            "state": state}


def _read_status_data(request: Request) -> dict[str, Any]:
    """Runs in the threadpool, on that thread's read connection."""
    cov = api.coverage_report(request)["libraries"]
    con = api._read(request)
    failed = []
    for lib in cov:
        if lib["states"].get("failed"):
            for it in bucket_items(con, lib["library_id"], "failed", limit=5):
                failed.append({**it, "library": lib["title"]})
    return {"coverage": cov, "failed": failed[:8]}


def _title_line(it: dict[str, Any]) -> dict[str, str]:
    show = it.get("show_title")
    ep = f"S{it['season']:02d} E{it['episode']:02d}" if it.get("season") is not None and it.get("episode") is not None else ""
    return {"name": show or it["title"], "episode": ep, "sub": it["title"] if show else (str(it["year"]) if it.get("year") else "")}


async def _status_ctx(request: Request, flash: str | None = None, flash_tone: str = "ok") -> dict[str, Any]:
    app = request.app
    crawler = app.state.crawler.status()
    data = await run_in_threadpool(_read_status_data, request)
    libs = []
    for lib in data["coverage"]:
        total = lib["total"]
        rows = []
        for state in STATE_ORDER:
            n = lib["states"].get(state, {}).get("total", 0)
            if n == 0 and state not in ("indexed",):
                continue
            rows.append({"state": state, "label": STATE_LABELS[state], "help": STATE_HELP[state], "n": n,
                         "count": _number(n), "pct": f"{n * 100 / total:.1f}%" if total else "0%",
                         "href": url(request, f"/status/coverage?library={lib['library_id']}&state={state}") if n else None})
        indexed = lib["states"].get("indexed", {}).get("total", 0)
        libs.append({"id": lib["library_id"], "title": lib["title"], "enabled": lib["enabled"], "total": total,
                     "total_text": _number(total), "indexed": indexed, "rows": rows,
                     "path_ok": lib["path_ok"]})
    media = getattr(app.state, "media", None)
    cache = encoder = None
    if media is not None:
        usage = await run_in_threadpool(media.cache.usage)
        cap = usage["cap"] or 1
        cache = {"used": _size(usage["bytes"]), "cap": _size(usage["cap"]), "entries": _number(usage["entries"]),
                 "bytes": usage["bytes"], "cap_bytes": usage["cap"], "pct": min(100, round(usage["bytes"] * 100 / cap))}
        st = media.runner.stats()
        encoder = {"running": st.get("running", 0), "waiting": st.get("waiting", 0)}
    sync = dict(app.state.sync)
    stats = sync.get("stats") or {}
    return {"indexer": describe_indexer(crawler), "crawler": crawler, "libraries": libs, "sync": sync,
            "synced_libraries": len(stats), "search_ready": app.state.search_ready.is_set(),
            "media_ready": bool(getattr(app.state, "media_ready", False)),
            "cache": cache, "encoder": encoder, "failed": [{**f, **_title_line(f)} for f in data["failed"]],
            "error_count": int(crawler.get("errors") or 0),
            "rate": crawler.get("items_per_minute"), "current": (crawler.get("current") or {}).get("title"),
            "total_items": _number(sum(lib["total"] for lib in libs)), "flash": flash, "flash_tone": flash_tone}


@router.get("/status", response_class=HTMLResponse)
async def status_page(request: Request) -> HTMLResponse:
    ctx = await _status_ctx(request, flash=DONE_TEXT.get(request.query_params.get("done", "")))
    version = await api.version_info(request)
    return render(request, "status.html", title="Status", nav="status", version=version, **ctx)


@router.get("/status/live", response_class=HTMLResponse)
async def status_live(request: Request) -> HTMLResponse:
    return render(request, "_status_live.html", **await _status_ctx(request))


async def _status_answer(request: Request, done: str, tone: str = "ok") -> Response:
    if _is_htmx(request):
        return render(request, "_status_live.html", **await _status_ctx(request, flash=DONE_TEXT[done], flash_tone=tone))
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
            return render(request, "_status_live.html", **await _status_ctx(request, flash=e.message, flash_tone="danger"))
        raise HTTPException(e.status, e.message) from None
    return await _status_answer(request, "synced")


@router.post("/status/cache/clear")
async def status_cache_clear(request: Request) -> Response:
    media = getattr(request.app.state, "media", None)
    if media is not None:
        from plexiac.web.api_media import cache_clear
        await cache_clear(request)
    return await _status_answer(request, "cleared")


@router.get("/status/coverage", response_class=HTMLResponse)
async def coverage_page(request: Request, library: Whole | None = None, state: str | None = None,
                        page: Whole = 1) -> Response:
    if library is None or state is None:
        return _redirect(request, "/status")
    if state not in STATE_LABELS or page < 1:
        raise HTTPException(404)
    con = request.app.state.con
    lib = con.execute("SELECT id, title FROM library WHERE id = ?", (library,)).fetchone()
    if lib is None:
        raise HTTPException(404)

    def load() -> list[dict[str, Any]]:
        return bucket_items(api._read(request), library, state, limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE)
    items = await run_in_threadpool(load)
    more = len(items) > PAGE_SIZE
    rows = [{**it, **_title_line(it)} for it in items[:PAGE_SIZE]]
    base = f"/status/coverage?library={library}&state={state}"
    return render(request, "coverage_list.html", title=f"{STATE_LABELS[state]} in {lib['title']}", nav="status",
                  library=lib["title"], state_label=STATE_LABELS[state], state_help=STATE_HELP[state], rows=rows,
                  page=page, first=(page - 1) * PAGE_SIZE + 1,
                  prev_url=url(request, f"{base}&page={page - 1}") if page > 1 else None,
                  next_url=url(request, f"{base}&page={page + 1}") if more else None)


# ==== Settings ========================================================================================================

@dataclass(frozen=True)
class F:
    """One control. `name` is the form field, `setting` the stored setting it feeds, `scale` converts the stored
    number to what the person sees (milliseconds to seconds)."""
    name: str
    label: str
    help: str
    kind: str = "number"           # number | bool | select
    unit: str = ""
    scale: float = 1
    options: tuple[tuple[str, str], ...] = ()
    restart: bool = False
    setting: str = ""

    @property
    def key(self) -> str:
        return self.setting or self.name


@dataclass
class Section:
    id: str
    title: str
    intro: str
    fields: list[F] = field(default_factory=list)


def _theme_options() -> tuple[tuple[str, str], ...]:
    from plexiac.web.themes import THEMES
    return tuple((t.id, t.name) for t in THEMES)


def _layout_options() -> tuple[tuple[str, str], ...]:
    from plexiac.web.themes import LAYOUTS
    return tuple((layout.id, layout.name) for layout in LAYOUTS)


TONEMAPS = (("hable", "Hable: keeps highlights, a good default"), ("mobius", "Mobius: gentle, softer highlights"),
            ("reinhard", "Reinhard: simple and a little flat"))

SDH_OPTIONS = (("keep", "Leave them as they are"), ("prefer", "Prefer subtitle tracks that describe sounds"),
               ("strip", "Remove sound descriptions and speaker names"))


def _sections() -> list[Section]:
    return [
        Section("appearance", "Appearance", "How Plexiac looks. Each device can choose its own; this is what a device starts with.", [
            F("default_theme", "Colour theme for new devices", "A device that has chosen its own theme keeps it.", "select",
              options=_theme_options()),
            F("default_layout", "Results layout for new devices", "Rows fit the most on a screen; cards are larger.", "select",
              options=_layout_options())]),
        Section("plex", "Plex", "The Plex server Plexiac reads from."),
        Section("libraries", "Libraries", "Choose which libraries are searchable."),
        Section("files", "Files", "Where Plexiac finds the video files. Media is only ever read, never changed."),
        Section("indexing", "Indexing", "How and when subtitles are read. Reading is slowed or paused while people watch.", [
            F("crawler_enabled", "Index in the background", "Turn off to stop all reading until you turn it on again.", "bool"),
            F("embedded_lane_enabled", "Read subtitles inside video files",
              "Some subtitles live inside the video file. Reading them takes more effort from your server.", "bool"),
            F("slow_at_streams", "Slow down when this many people are watching",
              "Use 1 to slow down as soon as anyone is watching.", unit="people"),
            F("pause_at_streams", "Pause when this many people are watching", "Reading stops completely at this number.", unit="people"),
            F("pause_on_transcode", "Pause while Plex is transcoding", "A transcode is Plex converting a video for a device that cannot play it as it is.", "bool"),
            F("slow_readrate", "Reading speed while slowed", "How much faster than playback speed files are read. Lower is gentler on your server.", unit="times playback speed"),
            F("idle_workers", "Files read at once when nobody is watching", "More is faster but busier.", unit="files")]),
        Section("search", "Search", "How lines are matched.", [
            F("scene_gap_ms", "Pause that ends a scene", "A silence this long splits a scene, so a phrase cannot match across it. Applies to files read from now on.",
              unit="seconds", scale=1000),
            F("near_distance", "How close words must be", "When nothing matches exactly, results with all the words this close together are shown.", unit="words apart"),
            F("max_cue_span", "Subtitle lines a phrase may run across", "A phrase can continue onto the next lines of a subtitle.", unit="lines"),
            F("sdh_mode", "Descriptions for the hard of hearing", "Things like [door slams] and speaker names. Applies to files read from now on.",
              "select", options=SDH_OPTIONS)]),
        Section("media", "Media", "Pictures, strips and clips.", [
            F("cache_cap_mb", "Picture cache size", "Stillframes and renders are kept up to this size. Saved items are not counted. Applies after Plexiac restarts.",
              unit="MB", restart=True),
            F("ffmpeg_workers", "Pictures and clips made at once", "Applies after Plexiac restarts.", unit="at a time", restart=True),
            F("ffmpeg_threads", "Processor threads for each", "More is faster but uses more of the processor.", unit="threads"),
            F("still_height", "Height of still pictures", "Taller is sharper and larger.", unit="pixels"),
            F("tonemap", "Colour handling for HDR video", "How bright HDR video is mapped to a normal picture.", "select", options=TONEMAPS),
            F("auto_crop", "Crop black bars", "Removes bars above and below the picture when Plexiac is sure of them.", "bool"),
            F("clip_gif", "Longest GIF", "", unit="seconds", setting="clip_max_s"),
            F("clip_webp", "Longest WebP clip", "", unit="seconds", setting="clip_max_s"),
            F("clip_mp4", "Longest MP4 clip", "", unit="seconds", setting="clip_max_s")]),
    ]


SECTION_IDS = [s.id for s in _sections()]
SAVED_TEXT = {"appearance": "Appearance settings saved.", "plex": "Plex connection changed.", "libraries": "Libraries saved.",
              "files": "File settings saved.", "indexing": "Indexing settings saved.", "search": "Search settings saved.",
              "media": "Media settings saved."}
PAIRS = {"files", }
QUIET = {"indexing"}


def _display(f: F, stored: dict[str, Any]) -> str | bool:
    if f.name == "sdh_mode":
        return "strip" if stored["strip_sdh"] else "prefer" if stored["prefer_sdh"] else "keep"
    if f.name.startswith("clip_"):
        return f"{stored['clip_max_s'][f.name[5:]]:g}"
    v = stored[f.key]
    if f.kind == "bool":
        return bool(v)
    if f.kind == "number":
        return f"{v / f.scale:g}"
    return str(v)


def _bounds_text(f: F) -> tuple[float, float, str]:
    if f.name.startswith("clip_"):
        lo, hi = settings.CLIP_MAX_S
        return lo, hi, "seconds"
    lo, hi = settings.BOUNDS[f.key]
    return lo / f.scale, hi / f.scale, f.unit


def _parse_fields(fields: list[F], form: dict[str, str]) -> tuple[dict[str, Any], dict[str, str], dict[str, str | bool]]:
    """Per field: the value to store (by field name), the messages (by field name) and what to show again."""
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    shown: dict[str, str | bool] = {}
    for f in fields:
        raw = form.get(f.name, "")
        if f.kind == "bool":
            values[f.name] = shown[f.name] = f.name in form
            continue
        shown[f.name] = raw
        if f.kind == "select":
            if raw not in {k for k, _ in f.options}:
                errors[f.name] = f"Choose one of the options for {f.label.lower()}."
            else:
                values[f.name] = raw
            continue
        lo, hi, unit = _bounds_text(f)
        try:
            num = float(raw.strip())
            if not math.isfinite(num):
                raise ValueError(raw)
        except ValueError:
            errors[f.name] = "Enter a number."
            continue
        whole = f.scale == 1
        if whole and num != int(num):
            errors[f.name] = "Enter a whole number."
            continue
        if not lo <= num <= hi:
            errors[f.name] = f"{f.label} must be between {lo:g} and {hi:g}{' ' + unit if unit and unit != 'times playback speed' else ''}."
            continue
        values[f.name] = round(num * f.scale)
    return values, errors, shown


def _assemble(fields: list[F], values: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in fields:
        if f.name not in values:
            continue
        v = values[f.name]
        if f.name == "sdh_mode":
            out["prefer_sdh"], out["strip_sdh"] = v == "prefer", v == "strip"
        elif f.name.startswith("clip_"):
            out.setdefault("clip_max_s", {})[f.name[5:]] = v
        else:
            out[f.key] = v
    return out


def _parse_quiet(form: dict[str, str]) -> tuple[list[str], list[dict[str, Any]], str | None]:
    """The ranges to store, the rows to show again and a message for the list."""
    rows, ranges, error = [], [], None
    for i in sorted({int(m.group(1)) for k in form if (m := re.fullmatch(r"qh_from_(\d{1,3})", k))}):
        a, b = form.get(f"qh_from_{i}", "").strip(), form.get(f"qh_to_{i}", "").strip()
        remove = f"qh_remove_{i}" in form
        if remove or not (a or b):
            continue
        rows.append({"from": a, "to": b})
        if not (a and b):
            error = "Fill in both times for each quiet period, or remove the row."
        else:
            ranges.append(f"{a}-{b}")
    return ranges, rows, error


def _quiet_rows(ranges: list[str]) -> list[dict[str, str]]:
    return [{"from": r.split("-")[0], "to": r.split("-")[-1]} for r in ranges]


async def _section_ctx(request: Request, sid: str, *, form: dict[str, str] | None = None,
                       errors: dict[str, Any] | None = None, saved: str | None = None, results: bool = False,
                       shown: dict[str, Any] | None = None) -> dict[str, Any]:
    app = request.app
    con = app.state.con
    stored = settings.all(con)
    sec = next(s for s in _sections() if s.id == sid)
    ctx: dict[str, Any] = {"id": sid, "title": sec.title, "intro": sec.intro, "errors": errors or {}, "saved": saved,
                           "fields": [], "restart": any(f.restart for f in sec.fields)}
    for f in sec.fields:
        value = shown[f.name] if shown is not None and f.name in shown else _display(f, stored)
        lo = hi = None
        if f.kind == "number":
            lo, hi, _ = _bounds_text(f)
        ctx["fields"].append({"name": f.name, "label": f.label, "help": f.help, "kind": f.kind, "unit": f.unit,
                              "options": f.options, "value": value, "min": lo, "max": hi, "restart": f.restart,
                              "step": "any" if f.scale != 1 else "1", "error": (errors or {}).get(f.name)})
    if sid == "indexing":
        ctx["quiet"] = (_quiet_rows(stored["quiet_hours"]) if form is None else (shown or {}).get("_quiet", []))
    if sid == "files":
        ctx.update(await _files_ctx(request, form, (errors or {}).get("_rows"), test=results))
        ctx["tested"] = results
    if sid == "plex":
        ctx["plex"] = connection.state(app.state.cfg, con)
    if sid == "libraries":
        ctx["libraries"] = (await api.list_libraries(request))["libraries"]
        if form is not None:
            for lib in ctx["libraries"]:
                lib["enabled"] = f"lib_{lib['id']}" in form
    return ctx


async def _all_sections(request: Request, replace: dict[str, dict[str, Any]] | None = None,
                        saved: str | None = None) -> list[dict[str, Any]]:
    out = []
    for sid in SECTION_IDS:
        if replace and sid in replace:
            out.append(replace[sid])
        else:
            out.append(await _section_ctx(request, sid, saved=SAVED_TEXT[sid] if saved == sid else None))
    return out


async def _settings_page(request: Request, replace: dict[str, dict[str, Any]] | None = None,
                         status_code: int = 200, saved: str | None = None) -> HTMLResponse:
    return render(request, "settings.html", status_code=status_code, title="Settings", nav="status",
                  sections=await _all_sections(request, replace, saved))


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request) -> HTMLResponse:
    saved = request.query_params.get("saved")
    return await _settings_page(request, saved=saved if saved in SECTION_IDS else None)


def _section_answer(request: Request, ctx: dict[str, Any], sid: str, status_code: int = 200) -> Any:
    if _is_htmx(request):
        return render(request, "_settings_one.html", status_code=status_code, s=ctx)
    return None


async def _respond(request: Request, sid: str, ctx: dict[str, Any], ok: bool) -> Response:
    if ok and not _is_htmx(request):
        return _redirect(request, f"/settings?saved={sid}#sec-{sid}")
    status = 200  # shortcut: validation failures answer 200 so browsers log no console error; use 422 if a client needs the status
    if _is_htmx(request):
        return render(request, "_settings_one.html", status_code=status, s=ctx)
    return await _settings_page(request, {sid: ctx}, status_code=status)


@router.post("/settings/plex/disconnect")
async def settings_plex_disconnect(request: Request) -> Response:
    await api_plex.disconnect(request)
    return _redirect(request, "/setup/connect")


@router.post("/settings/{section}")
async def settings_save(request: Request, section: str) -> Response:
    if section not in SECTION_IDS or section == "plex":
        raise HTTPException(404)
    form = await _read_form(request)
    if section == "libraries":
        libs = (await api.list_libraries(request))["libraries"]
        for lib in libs:
            await api.update_library(_as_json(request, {"enabled": f"lib_{lib['id']}" in form}), lib["id"])
        ctx = await _section_ctx(request, "libraries", saved=SAVED_TEXT["libraries"])
        return await _respond(request, section, ctx, True)
    sec = next(s for s in _sections() if s.id == section)
    if section == "files" and form.get("action") == "test":
        ctx = await _section_ctx(request, "files", results=True, saved="The file paths were checked again.")
        return await _respond(request, section, ctx, True)
    values, errors, shown = _parse_fields(sec.fields, form)
    body = _assemble(sec.fields, values)
    if section in QUIET:
        ranges, rows, qerr = _parse_quiet(form)
        shown["_quiet"] = rows
        if qerr:
            errors["quiet_hours"] = qerr
        body["quiet_hours"] = ranges
    pairs_errors: dict[int, dict[str, str]] = {}
    if section in PAIRS:
        pairs, pairs_errors = _parse_mappings(form)
        body["path_mappings"] = pairs
    if not errors and not pairs_errors:
        for key, value in body.items():       # the server's own checks, so every message names the right field
            try:
                settings.validate(key, value)
            except (TypeError, ValueError) as e:
                target = next((f.name for f in sec.fields if f.key == key), key)
                label = next((f.label for f in sec.fields if f.key == key), key)
                errors[target] = re.sub(r"^[a-z_]+", label, str(e), count=1)
    if errors or pairs_errors:
        if pairs_errors:
            errors["_rows"] = pairs_errors
        ctx = await _section_ctx(request, section, form=form, errors=errors, shown=shown, results=False)
        return await _respond(request, section, ctx, False)
    try:
        await api.put_settings(_as_json(request, body))
    except ApiError as e:
        target = e.field if e.field in {f.name for f in sec.fields} else (sec.fields[0].name if sec.fields else "quiet_hours")
        ctx = await _section_ctx(request, section, form=form, errors={target: e.message}, shown=shown)
        return await _respond(request, section, ctx, False)
    ctx = await _section_ctx(request, section, saved=SAVED_TEXT[section], results=section == "files")
    return await _respond(request, section, ctx, True)


@router.get("/_kit", response_class=HTMLResponse)
async def kit_page(request: Request) -> HTMLResponse:
    """Every shared component in every state. Only answers when PLEXIAC_DEV=1."""
    if os.environ.get("PLEXIAC_DEV") != "1":
        raise HTTPException(404)
    return render(request, "_kit.html", title="Component kit", nav="status")
