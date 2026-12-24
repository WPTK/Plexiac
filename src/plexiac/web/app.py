"""The FastAPI app. The lifespan opens the database, starts the crawler task and stops both on shutdown."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from plexiac import db, settings, sysinfo
from plexiac.config import Config
from plexiac.crawler.worker import WAITING_FOR_START, Crawler, Deps, default_client_factory, open_connection
from plexiac.web import errors, pages_admin, pages_make, pages_network, pages_saved, pages_search
from plexiac.web.api import ApiError, keep_synced, router
from plexiac.web.api_media import router as media_router
from plexiac.web.api_plex import router as plex_router
from plexiac.web.media_wiring import start_media, stop_media
from plexiac.web.render import csp_nonce, error_page, static_app, wants_html
from plexiac.web.security import NetworkRules, SecurityMiddleware, csp
from plexiac.web.threads import ThreadConnections

log = logging.getLogger(__name__)

COMMON_WARM_WORDS = 20      # words whose matches are computed ahead of the first search (see Searcher)


def _default_searcher(con: sqlite3.Connection, readers: ThreadConnections) -> Any:
    """Searches run on whichever threadpool thread calls, each on its own read connection."""
    from plexiac.index.search import Searcher
    from plexiac.index.sqlite_engine import SqliteTextIndex
    return Searcher(con, SqliteTextIndex(con), connections=readers.get, engine_factory=SqliteTextIndex,
                    warm_common=COMMON_WARM_WORDS)


async def _default_sync_library(con: sqlite3.Connection, client: Any, library_id: int, **options: Any) -> Any:
    from plexiac.plex.sync import sync_library
    return await sync_library(con, client, library_id, **options)


def create_app(cfg: Config, *, crawler: Any = None, searcher_factory: Callable[[sqlite3.Connection], Any] | None = None,
               client_factory: Callable[[], Any] | None = None, sync_library: Callable | None = None,
               plextv_transport: Any = None, plex_transport: Any = None,
               clock: Callable[[], float] = time.monotonic) -> FastAPI:
    """Every collaborator can be passed in; the defaults build the real ones on first use (tests pass fakes).
    The two transports (httpx) stand in for plex.tv and for the Plex server in tests."""
    network = NetworkRules()
    con_factory = lambda: open_connection(cfg)  # noqa: E731
    client_factory = client_factory or default_client_factory(cfg, con_factory)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """One order. Start: database, security and proxy settings, Plex connection state, searcher with its
        warm-up, media pipeline, crawler. Stop: the reverse, so nothing is left running."""
        # 1. the database
        app.state.cfg = cfg
        app.state.con = db.open_database(cfg.db_path)
        app.state.con_factory = con_factory
        # 2. security and proxy configuration: stored settings, held in memory by the middleware's rules
        app.state.network = network
        network.load(app.state.con)
        # 3. Plex connection state
        app.state.client_factory = client_factory
        app.state.plextv_transport, app.state.plex_transport, app.state.clock = plextv_transport, plex_transport, clock
        app.state.plex_pending = {"pins": {}, "token": None, "servers": {}, "expires": 0.0}
        app.state.ffmpeg = sysinfo.ffmpeg_info()
        app.state.sync_library = sync_library or _default_sync_library
        app.state.sync = {"running": False, "error": None, "stats": None}
        app.state.sync_task = None
        app.state.sync_tried = 0.0
        app.state.language_changes = 0
        app.state.rebuild = {"running": False, "done": 0, "total": 0, "error": None, "stop": False}
        app.state.rebuild_task = None
        # 4. the searcher: per-thread read connections, warmed up in the background
        app.state.readers = readers = ThreadConnections(lambda: db.connect(cfg.db_path, readonly=True))
        app.state.searcher = (searcher_factory(app.state.con) if searcher_factory
                              else _default_searcher(app.state.con, readers))
        app.state.search_ready = ready = threading.Event()

        def warm() -> None:
            try:
                if hasattr(app.state.searcher, "warm"):
                    app.state.searcher.warm()
            except Exception:
                log.exception("Search warm-up failed; the first search will be slow")
            finally:
                ready.set()
        warm_thread = threading.Thread(target=warm, name="search-warmup", daemon=True)
        warm_thread.start()
        crawler_task = regular_sync = None
        media_started = False
        stopping = threading.Event()

        def renormalise() -> None:      # once after an update that changed how words are stored
            from plexiac.index import maintenance
            try:
                con = con_factory()
                try:
                    maintenance.renormalise(con, stop=stopping.is_set)
                finally:
                    con.close()
            except Exception:
                log.exception("Could not update the stored words; Status, Read all again does it too")
        app.state.renorm_task = asyncio.create_task(asyncio.to_thread(renormalise))
        try:
            # 5. the media pipeline
            app.state.media_ready = False
            await start_media(app, cfg)
            media_started = True
            app.state.media_ready = True
            # 6. the crawler
            app.state.crawler = crawler or Crawler(cfg, con_factory, client_factory, deps=Deps.default(),
                                                    room=app.state.media.runner.admission)
            if not settings.reading_started(app.state.con):       # a fresh install reads only once the person says so
                app.state.crawler.pause(WAITING_FOR_START)
            crawler_task = asyncio.create_task(app.state.crawler.run())
            regular_sync = asyncio.create_task(keep_synced(app))
            yield
        finally:
            app.state.media_ready = False
            app.state.rebuild["stop"] = True          # the rebuild stops at its next chunk; running it again finishes it
            stopping.set()                            # likewise: the next start carries on
            for task in (regular_sync, crawler_task, app.state.sync_task, app.state.rebuild_task):
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            if media_started:
                await stop_media(app)
            await app.state.renorm_task               # last: nothing above may wait for it
            warm_thread.join(timeout=30)
            if hasattr(app.state.searcher, "close"):
                app.state.searcher.close()
            readers.close_all()
            app.state.con.close()

    app = FastAPI(title="Plexiac", lifespan=lifespan)
    app.add_middleware(SecurityMiddleware, rules=network)
    app.include_router(router)
    app.include_router(media_router)
    app.mount("/static", static_app(), name="static")
    # pages_network first: its /settings/web must win over pages_admin's /settings/{section}
    for page_router in (pages_search.router, pages_make.router, pages_saved.router, pages_network.router,
                        pages_admin.router):
        app.include_router(page_router)
    app.include_router(plex_router)

    @app.exception_handler(ApiError)
    async def api_error(_: Request, e: ApiError) -> JSONResponse:
        return JSONResponse(e.body, status_code=e.status)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, e: StarletteHTTPException) -> Response:
        message = "There is nothing at this address." if e.status_code == 404 else str(e.detail)
        if wants_html(request):
            return error_page(request, e.status_code, message)
        return JSONResponse(errors.body(e.status_code, message), status_code=e.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, e: RequestValidationError) -> Response:
        where = ".".join(str(p) for p in e.errors()[0]["loc"][1:])
        message = f"The value for '{where}' is not valid."
        if wants_html(request):
            return error_page(request, 422, message)
        return JSONResponse(errors.body(422, message), status_code=422)

    @app.exception_handler(Exception)
    async def crashed(request: Request, e: Exception) -> Response:
        """Unexpected errors: logged, then a plain page (HTML) or the usual JSON shape (API). Nothing internal is
        shown. This runs outside the security middleware, so the headers are added here."""
        log.error("unhandled error on %s %s", request.method, request.url.path, exc_info=e)
        message = "Plexiac hit a problem it could not recover from. Try again; if it keeps happening, check its log."
        if wants_html(request):
            response: Response = error_page(request, 500, message)
        else:
            response = JSONResponse(errors.body(500, message), status_code=500)
        response.headers["content-security-policy"] = csp(csp_nonce(request))
        response.headers["x-content-type-options"] = "nosniff"
        response.headers["referrer-policy"] = "no-referrer"
        response.headers["cross-origin-resource-policy"] = "same-origin"
        return response

    @app.exception_handler(sqlite3.OperationalError)
    async def database_error(request: Request, e: sqlite3.OperationalError) -> Response:
        """A full data folder is the owner's to fix and Plexiac keeps running, so say so plainly (507). Any other
        database error is an unexpected one and goes on to `crashed`. Runs inside the security middleware, which adds
        the headers."""
        if e.sqlite_errorcode != sqlite3.SQLITE_FULL:
            raise e
        log.error("the data folder is full (%s %s)", request.method, request.url.path)
        message = "The data folder is full. Free some space and try again; Plexiac keeps running."
        if wants_html(request):
            return error_page(request, 507, message)
        return JSONResponse(errors.body(507, message), status_code=507)

    return app
