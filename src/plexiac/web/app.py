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
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from plexiac import db, sysinfo
from plexiac.config import Config
from plexiac.crawler.worker import Crawler, Deps, default_client_factory, open_connection
from plexiac.web import pages_admin, pages_make, pages_search
from plexiac.web.api import ApiError, router
from plexiac.web.api_media import router as media_router
from plexiac.web.api_plex import router as plex_router
from plexiac.web.media_wiring import start_media, stop_media
from plexiac.web.render import static_app
from plexiac.web.security import SecurityMiddleware
from plexiac.web.threads import ThreadConnections

log = logging.getLogger(__name__)


def _default_searcher(con: sqlite3.Connection, readers: ThreadConnections) -> Any:
    """Searches run on whichever threadpool thread calls, each on its own read connection."""
    from plexiac.index.search import Searcher
    from plexiac.index.sqlite_engine import SqliteTextIndex
    return Searcher(con, SqliteTextIndex(con), connections=readers.get, engine_factory=SqliteTextIndex)


async def _default_sync_library(con: sqlite3.Connection, client: Any, library_id: int) -> Any:
    from plexiac.plex.sync import sync_library
    return await sync_library(con, client, library_id)


def create_app(cfg: Config, *, crawler: Any = None, searcher_factory: Callable[[sqlite3.Connection], Any] | None = None,
               client_factory: Callable[[], Any] | None = None, sync_library: Callable | None = None,
               plextv_transport: Any = None, plex_transport: Any = None,
               clock: Callable[[], float] = time.monotonic) -> FastAPI:
    """Every collaborator can be passed in; the defaults build the real ones on first use (tests pass fakes).
    The two transports (httpx) stand in for plex.tv and for the Plex server in tests."""
    con_factory = lambda: open_connection(cfg)  # noqa: E731
    client_factory = client_factory or default_client_factory(cfg, con_factory)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.cfg = cfg
        app.state.con = db.open_database(cfg.db_path)
        app.state.con_factory = con_factory
        app.state.readers = readers = ThreadConnections(lambda: db.connect(cfg.db_path, readonly=True))
        app.state.client_factory = client_factory
        app.state.plextv_transport, app.state.plex_transport, app.state.clock = plextv_transport, plex_transport, clock
        app.state.plex_pending = {"pins": {}, "token": None, "servers": {}, "expires": 0.0}
        app.state.ffmpeg = sysinfo.ffmpeg_info()
        app.state.sync_library = sync_library or _default_sync_library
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
        app.state.crawler = crawler or Crawler(cfg, con_factory, client_factory, deps=Deps.default())
        app.state.sync = {"running": False, "error": None, "stats": None}
        app.state.sync_task = None
        crawler_task = asyncio.create_task(app.state.crawler.run())
        await start_media(app, cfg)
        try:
            yield
        finally:
            await stop_media(app)
            for task in (crawler_task, app.state.sync_task):
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
            warm_thread.join(timeout=30)
            readers.close_all()
            app.state.con.close()

    app = FastAPI(title="Plexiac", lifespan=lifespan)
    app.add_middleware(SecurityMiddleware, trusted_proxies=cfg.trusted_proxies, root_path=cfg.root_path)
    app.include_router(router)
    app.include_router(media_router)
    app.mount("/static", static_app(), name="static")
    for page_router in (pages_search.router, pages_make.router, pages_admin.router):
        app.include_router(page_router)
    app.include_router(plex_router)

    @app.exception_handler(ApiError)
    async def api_error(_: Request, e: ApiError) -> JSONResponse:
        body = {"error": e.message, **({"field": e.field} if e.field else {})}
        return JSONResponse(body, status_code=e.status)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, e: StarletteHTTPException) -> JSONResponse:
        message = "There is nothing at this address." if e.status_code == 404 else str(e.detail)
        return JSONResponse({"error": message}, status_code=e.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, e: RequestValidationError) -> JSONResponse:
        where = ".".join(str(p) for p in e.errors()[0]["loc"][1:])
        return JSONResponse({"error": f"The value for '{where}' is not valid."}, status_code=422)

    return app
