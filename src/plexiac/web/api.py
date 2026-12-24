"""The JSON API. Handlers that write are async and use the one shared connection on the event loop thread. The read
endpoints that can be slow (search, items, coverage) are plain functions: FastAPI runs them in its threadpool and
they use the calling thread's own read connection, so a search never blocks the loop or another search."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import sqlite3
import time
from typing import Any

from fastapi import APIRouter, Request, Response

from plexiac import models, settings, version
from plexiac.crawler.coverage import bucket_items, coverage
from plexiac.crawler.sync_all import sync_libraries
from plexiac.db import transaction
from plexiac.index import timing
from plexiac.index.engine import Stop
from plexiac.plex.sync import MostlyGone
from plexiac.web import errors
from plexiac.web.params import Whole

router = APIRouter()
log = logging.getLogger(__name__)


class ApiError(Exception):
    """`field` names the input the message is about, so a form can put it next to that input."""

    def __init__(self, status: int, message: str, field: str | None = None, *, code: str | None = None):
        self.status, self.message, self.field = status, message, field
        self.body = errors.body(status, message, field, code=code)     # a code outside the closed set fails here


def _con(request: Request) -> sqlite3.Connection:
    """The shared connection. Only for handlers that run on the event loop thread."""
    return request.app.state.con


def _read(request: Request) -> sqlite3.Connection:
    """This thread's own read connection. Only for plain (threadpool) handlers."""
    return request.app.state.readers.get()


def parse_filters(request: Request) -> dict[str, list[str]]:
    """`f.show=A&f.show=B&f.genre=Comedy` -> {"show": ["A", "B"], "genre": ["Comedy"]}."""
    filters: dict[str, list[str]] = {}
    for key, value in request.query_params.multi_items():
        if not key.startswith("f."):
            continue
        facet = key[2:]
        if facet not in models.FACETS:
            raise ApiError(400, f"'{facet}' is not something results can be filtered by.")
        if value:
            filters.setdefault(facet, []).append(value)
    return filters


def _item_summaries(con: sqlite3.Connection, ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = con.execute(f"SELECT id, kind, title, show_title, season, episode, year FROM item WHERE id IN ({marks})", ids)  # noqa: S608 - only '?' marks are built into the text; values are bound
    return {r["id"]: dict(r) for r in rows}


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "version": version()}


@router.get("/api/search")
def search(request: Request, q: str = "", prefix: bool = False, page: Whole = 1, page_size: Whole = 20,
           exact: bool = False) -> dict:
    if page < 1 or not 1 <= page_size <= 100:
        raise ApiError(400, "page must be 1 or more and page_size between 1 and 100.")
    result = request.app.state.searcher.search(q, parse_filters(request), prefix=prefix, page=page,
                                               page_size=page_size, exact=exact, stop=Stop.submitted())
    payload = dataclasses.asdict(result)
    items = _item_summaries(_read(request), [h["item_id"] for h in payload["hits"]])
    for hit in payload["hits"]:
        hit["item"] = items.get(hit["item_id"])
    return payload


def _item_row(con: sqlite3.Connection, item_id: int) -> sqlite3.Row:
    row = con.execute("SELECT * FROM item WHERE id = ? AND gone = 0", (item_id,)).fetchone()
    if row is None:
        raise ApiError(404, "That title is gone. Search again.", code="title_gone")
    return row


@router.get("/api/items/{item_id}")
def item(request: Request, item_id: Whole) -> dict:
    r = _item_row(_read(request), item_id)
    out = {k: r[k] for k in ("id", "kind", "title", "show_title", "season", "episode", "year", "air_date",
                             "duration_ms", "resolution", "hdr", "watched", "sub_state", "sub_source",
                             "sub_offset_ms", "n_cues", "n_tokens", "indexed_at", "library_id")}
    out["watched"] = bool(out["watched"])
    out["facets"] = json.loads(r["facets"])
    out["sub_detail"] = json.loads(r["sub_detail"]) if r["sub_detail"] else None
    return out


@router.put("/api/items/{item_id}/offset")
async def set_offset(request: Request, item_id: Whole) -> dict:
    """The timing nudge: every cue of this item is shown `sub_offset_ms` later (or earlier, when negative)."""
    con = _con(request)
    body = await _json_object(request)
    value = body.get("sub_offset_ms")
    if isinstance(value, bool) or not isinstance(value, int) or abs(value) > 600_000:
        raise ApiError(422, "Use a timing change within 10 minutes either way.",
                       "sub_offset_ms")
    _item_row(con, item_id)
    with transaction(con):
        con.execute("UPDATE item SET sub_offset_ms = ? WHERE id = ?", (value, item_id))
    return {"id": item_id, "sub_offset_ms": value}


@router.get("/api/items/{item_id}/cues")
def cues(request: Request, item_id: Whole, around: Whole = 0, radius: Whole = 5) -> dict:
    con = _read(request)
    r = _item_row(con, item_id)
    if not 0 <= radius <= 50:
        raise ApiError(400, "radius must be between 0 and 50.")
    off = r["sub_offset_ms"]
    rows = con.execute("SELECT seq, start_ms, end_ms, text FROM cue WHERE item_id = ? AND seq BETWEEN ? AND ? "
                       "ORDER BY seq", (item_id, around - radius, around + radius))
    return {"item_id": item_id, "around": around,
            "cues": [{"seq": c["seq"], "start_ms": timing.shown(c["start_ms"], off), "end_ms": timing.shown(c["end_ms"], off),
                      "text": c["text"]} for c in rows]}


@router.get("/api/status")
async def status(request: Request) -> dict:
    return {"crawler": request.app.state.crawler.status(), "sync": request.app.state.sync,
            "search_ready": request.app.state.search_ready.is_set(),
            "media_ready": bool(getattr(request.app.state, "media_ready", False))}


@router.post("/api/crawler/pause")
async def crawler_pause(request: Request) -> dict:
    request.app.state.crawler.pause()
    return request.app.state.crawler.status()


@router.post("/api/crawler/resume")
async def crawler_resume(request: Request) -> dict:
    with transaction(_con(request)):
        settings.mark_reading_started(_con(request))
    request.app.state.crawler.resume()
    return request.app.state.crawler.status()


@router.get("/api/coverage")
def coverage_report(request: Request, library: Whole | None = None, state: str | None = None,
                    source: str | None = None, limit: Whole = 100, offset: Whole = 0) -> dict:
    """Without `library` and `state`: the counts. With both: the items in that bucket."""
    con = _read(request)
    if library is None or state is None:
        return {"libraries": coverage(con)}
    if not 1 <= limit <= 1000 or offset < 0:
        raise ApiError(400, "limit must be between 1 and 1000 and offset 0 or more.")
    return {"items": bucket_items(con, library, state, source, limit=limit, offset=offset)}


@router.get("/api/settings")
async def get_settings(request: Request) -> dict:
    return settings.all(_con(request))


@router.put("/api/settings")
async def put_settings(request: Request) -> dict:
    """All or nothing: every value is checked first. A bad value answers 422 with the setting's name."""
    con = _con(request)
    body = await _json_object(request)
    for derived in [n for n in body if n.endswith("_set") and n[:-4] in settings.DEFAULTS]:
        body.pop(derived)               # read-only answers of GET (links_secret_set): a client may send back what it read
    body.pop("default_layout", None)   # shortcut: a setting removed in this release; old clients may still send it, drop in the next release
    for name in body:
        if name not in settings.DEFAULTS:
            raise ApiError(400, f"'{name}' is not a setting.", name)
    clean: dict[str, Any] = {}
    for name, value in body.items():
        try:
            clean[name] = settings.validate(name, value)
        except (TypeError, ValueError) as e:
            raise ApiError(422, str(e), name) from None
    with transaction(con):
        for name, value in clean.items():
            settings.set(con, name, value)
    if "subtitle_languages" in clean:
        request.app.state.language_changes += 1      # a sync or rebuild that is running is followed by a sync
    if clean.keys() & set(settings.NETWORK_KEYS):
        request.app.state.network.load(con)     # the host check and proxy rules follow the change at once
    return settings.all(con)


async def _json_object(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        raise ApiError(400, "The request body must be JSON.") from None
    if not isinstance(body, dict):
        raise ApiError(400, "The request body must be a JSON object.")
    return body


def _preset(r: sqlite3.Row) -> dict[str, Any]:
    return {"id": r["id"], "name": r["name"], "query": r["query"], "filters": json.loads(r["filters"]),
            "created_at": r["created_at"]}


@router.get("/api/presets")
async def list_presets(request: Request) -> list[dict]:
    return [_preset(r) for r in _con(request).execute("SELECT * FROM preset ORDER BY name")]


@router.post("/api/presets", status_code=201)
async def create_preset(request: Request) -> dict:
    con = _con(request)
    body = await _json_object(request)
    name, query, filters = body.get("name"), body.get("query", ""), body.get("filters", {})
    if not isinstance(name, str) or not name.strip():
        raise ApiError(400, "A preset needs a name.")
    if not isinstance(query, str) or not isinstance(filters, dict):
        raise ApiError(400, "query must be text and filters an object.")
    try:
        with transaction(con):
            cur = con.execute("INSERT INTO preset(name, query, filters, created_at) VALUES (?, ?, ?, ?)",
                              (name.strip(), query, json.dumps(filters), int(time.time())))
    except sqlite3.IntegrityError:
        raise ApiError(409, "A preset with that name already exists.") from None
    return _preset(con.execute("SELECT * FROM preset WHERE id = ?", (cur.lastrowid,)).fetchone())


@router.delete("/api/presets/{preset_id}", status_code=204)
async def delete_preset(request: Request, preset_id: Whole) -> Response:
    con = _con(request)
    with transaction(con):
        n = con.execute("DELETE FROM preset WHERE id = ?", (preset_id,)).rowcount
    if not n:
        raise ApiError(404, "There is no such preset.")
    return Response(status_code=204)


@router.post("/api/sync", status_code=202)
async def start_sync(request: Request) -> dict:
    return begin_sync(request.app)


SYNC_EVERY_S = 6 * 3600        # a sync of a library that has not changed writes nothing
SYNC_RETRY_S = 1800            # after one that failed (Plex was restarting, say)
SYNC_LOOK_S = 60
FAILED_AGAIN_S = 7 * 86400     # a title that could not be read is tried again this long after its last attempt
SYNCED_KEY = "synced_at"       # a meta row: when a sync last finished, so a restart does not start one


def sync_due(app: Any, now: float) -> bool:
    con = app.state.con
    if app.state.sync["running"] or app.state.rebuild["running"] or not settings.reading_started(con):
        return False
    row = con.execute("SELECT value FROM meta WHERE key = ?", (SYNCED_KEY,)).fetchone()
    # a time in the future (the clock was set back) does not count
    fresh = row is not None and 0 <= now - float(row[0]) < SYNC_EVERY_S
    return not fresh and not 0 <= now - app.state.sync_tried < SYNC_RETRY_S


async def keep_synced(app: Any) -> None:
    """Ask Plex for new, changed and removed titles every few hours, for as long as the app runs."""
    while True:
        await asyncio.sleep(SYNC_LOOK_S)
        try:
            if sync_due(app, time.time()):
                begin_sync(app, unattended=True)
        except ApiError as e:          # Plex is not connected, or something else got in first
            log.info("no sync now: %s", e.message)
        except Exception:
            log.exception("could not start the regular sync")


def begin_sync(app: Any, *, unattended: bool = False) -> dict:
    if app.state.sync["running"]:
        raise ApiError(409, "A sync is already running.")
    if app.state.rebuild["running"]:
        raise ApiError(409, "Plexiac is reading every title again.")
    app.state.sync_tried = time.time()
    try:
        client = app.state.client_factory()
    except Exception as e:
        raise ApiError(400, str(e) or "Plex is not set up yet.") from None
    app.state.sync = {"running": True, "error": None, "stats": None}
    app.state.sync_task = asyncio.create_task(_run_sync(app, client, unattended))
    return app.state.sync


def _after_sync(app: Any) -> None:
    from plexiac.index.maintenance import retry_failed
    con = app.state.con_factory()
    try:
        with transaction(con):
            con.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (SYNCED_KEY, str(int(time.time()))))
        try:
            retry_failed(con, older_than_s=FAILED_AGAIN_S)
        except Exception:          # the sync itself is done and stays recorded
            log.exception("could not queue the failed titles again")
    finally:
        con.close()


async def _run_sync(app: Any, client: Any, unattended: bool = False) -> None:
    kept: list[str] = []       # one library Plex emptied must not hold up the others

    async def careful(con: sqlite3.Connection, client: Any, library_id: int) -> Any:
        try:
            return await app.state.sync_library(con, client, library_id, unattended=True)
        except MostlyGone as e:
            kept.append(str(e))
            return {}
    sync_library = careful if unattended else app.state.sync_library
    con = app.state.con_factory()   # its own connection: the sync awaits the network between writes
    try:
        while True:      # again when the languages were saved meanwhile: libraries already done used the old ones
            seen = app.state.language_changes
            kept.clear()
            stats = await sync_libraries(con, client, sync_library)
            if seen == app.state.language_changes:
                break
        await asyncio.to_thread(_after_sync, app)
        app.state.sync = {"running": False, "error": " ".join(kept) or None, "stats": stats}
    except Exception as e:
        app.state.sync = {"running": False, "error": f"The sync failed: {e}", "stats": None}
    finally:
        con.close()
        if hasattr(client, "aclose"):
            await client.aclose()


# ---- libraries and file paths -------------------------------------------------------------------------------------

def _library(r: sqlite3.Row) -> dict[str, Any]:
    return {"id": r["id"], "title": r["title"], "kind": r["kind"], "enabled": bool(r["enabled"]),
            "items": r["items"], "indexed": r["indexed"],
            "path_ok": None if r["path_ok"] is None else bool(r["path_ok"]),
            "synced_at": r["synced_at"]}


_LIBRARY_SQL = (
    "SELECT l.id, l.title, l.kind, l.enabled, l.path_ok, l.synced_at, "
    "(SELECT COUNT(*) FROM item i WHERE i.library_id = l.id AND i.gone = 0) AS items, "
    "(SELECT COUNT(*) FROM item i WHERE i.library_id = l.id AND i.gone = 0 AND i.indexed_at IS NOT NULL) AS indexed "
    "FROM library l")


@router.get("/api/libraries")
async def list_libraries(request: Request) -> dict:
    """`path_ok` is null until the paths have been checked."""
    return {"libraries": [_library(r) for r in _con(request).execute(_LIBRARY_SQL + " ORDER BY l.title")]}


@router.put("/api/libraries/{library_id}")
async def update_library(request: Request, library_id: Whole) -> dict:
    con = _con(request)
    body = await _json_object(request)
    unknown = [k for k in body if k != "enabled"]
    if unknown:
        raise ApiError(400, f"'{unknown[0]}' cannot be changed here.", unknown[0])
    if not isinstance(body.get("enabled"), bool):
        raise ApiError(422, "enabled must be true or false.", "enabled")
    with transaction(con):
        n = con.execute("UPDATE library SET enabled = ? WHERE id = ?", (int(body["enabled"]), library_id)).rowcount
        if n:
            settings.bump_generation(con)     # the library facet and the counts follow the enabled flag
    if not n:
        raise ApiError(404, "There is no such library.")
    return _library(con.execute(_LIBRARY_SQL + " WHERE l.id = ?", (library_id,)).fetchone())


@router.post("/api/paths/check")
def check_library_paths(request: Request) -> dict:
    """One known sample file per library, opened read-only. Nothing the client sends is used as a path and no
    directory is ever listed. Runs in the threadpool on its own connection because it writes `path_ok`."""
    from plexiac.plex.pathreport import report
    con = request.app.state.con_factory()
    try:
        return {"libraries": report(con, request.app.state.cfg)}
    finally:
        con.close()


# ---- setup and version ---------------------------------------------------------------------------------------

@router.get("/api/setup")
async def setup_step(request: Request) -> dict:
    """The one place that says what the person has left to do: connect, libraries, files or done."""
    from plexiac.plex import connection
    con = _con(request)
    forced = getattr(request.app.state, "setup_step_override", None)     # set only by plexiac.demo.demo_app()
    if forced:
        return {"step": forced}
    if connection.resolve(request.app.state.cfg, con) is None:
        return {"step": "connect"}
    if con.execute("SELECT 1 FROM library WHERE synced_at IS NOT NULL LIMIT 1").fetchone() is None:
        return {"step": "libraries"}
    if con.execute("SELECT 1 FROM library WHERE enabled = 1 AND path_ok IS NOT 1 LIMIT 1").fetchone():
        return {"step": "files"}
    return {"step": "done"}


@router.get("/api/version")
async def version_info(request: Request) -> dict:
    from plexiac import sysinfo
    return {"app": version(), "python": sysinfo.python_version(), "sqlite": sysinfo.sqlite_version(),
            "ffmpeg": request.app.state.ffmpeg}
