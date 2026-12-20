"""Start-up and shut-down of the media pipeline for the web app."""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from typing import Any

from plexiac import settings
from plexiac.config import Config
from plexiac.media import paths, selftest
from plexiac.media.cache import DiskCache
from plexiac.media.context import MediaContext
from plexiac.media.runner import Runner


async def _probe_vulkan(app: Any, runner: Runner) -> None:
    """The software Vulkan path is decided in the background; until it answers, Dolby Vision 5 takes the plain path."""
    if await selftest.dv5_placebo_usable(runner):
        app.state.media = dataclasses.replace(app.state.media, dv5_placebo=True)


async def start_media(app: Any, cfg: Config) -> None:
    """Build the runner, cache and context from the settings; needs `app.state.con_factory`."""
    connect = app.state.con_factory
    con = connect()
    try:
        workers = settings.get(con, "ffmpeg_workers")
        cap_bytes = int(settings.get(con, "cache_cap_mb")) * 1024 * 1024
    finally:
        con.close()
    runner = Runner(workers)
    cache = DiskCache(connect, cfg.cache_dir, cap_bytes)
    await asyncio.to_thread(cache.reconcile)
    app.state.media = MediaContext(cfg, connect, runner, cache, paths.resolver(cfg, connect))
    app.state.media_tasks = set()
    app.state.media_selftest = asyncio.create_task(_probe_vulkan(app, runner))


async def stop_media(app: Any) -> None:
    """Cancel running requests and the self-test, and wait until every FFmpeg process they started is gone."""
    tasks = [app.state.media_selftest, *app.state.media_tasks]
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
