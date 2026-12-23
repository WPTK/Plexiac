"""Start-up and shut-down of the media pipeline for the web app."""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import shutil
from pathlib import Path
from typing import Any

from plexiac.config import Config
from plexiac.media import knobs, links, paths, selftest, userfonts
from plexiac.media.cache import DiskCache
from plexiac.media.context import MediaContext
from plexiac.media.runner import Runner


async def _probe_vulkan(app: Any, runner: Runner) -> None:
    """The software Vulkan path is decided in the background; until it answers, Dolby Vision 5 takes the plain path."""
    if await selftest.dv5_placebo_usable(runner):
        app.state.media = dataclasses.replace(app.state.media, dv5_placebo=True)


async def _probe_hwaccel(app: Any, runner: Runner) -> None:
    """Hardware decoding is decided in the background; until it answers, the processor decodes."""
    hw = app.state.media.hw                 # shared by every copy of the context; taken before the first wait
    nodes = await asyncio.to_thread(selftest.render_nodes)
    device = await selftest.hwaccel_device(runner, nodes)
    # both at once: until the answer is in, the Status page must not say the device did not work
    hw.present, hw.device = bool(nodes), device


async def _self_tests(app: Any, runner: Runner) -> None:
    await _probe_hwaccel(app, runner)
    await _probe_vulkan(app, runner)


def clean_scratch(directory: Path) -> int:
    """Remove everything inside the scratch directory (left by a crash); never follows a link out of it."""
    removed = 0
    if not directory.is_dir():
        return removed
    for child in directory.iterdir():
        try:
            if child.is_symlink() or child.is_file():
                child.unlink()
            else:
                shutil.rmtree(child, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    return removed


def clean_pending(directory: Path) -> int:
    """Remove `.pending-*` files that a crash left in the saved directory; saved items never have such a name."""
    removed = 0
    if not directory.is_dir():
        return removed
    for child in directory.glob(".pending-*"):
        try:
            if child.is_file() or child.is_symlink():
                child.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def _retry_link_deletes(connect: Any, transport: Any = None) -> None:
    con = connect()
    try:
        links.flush_deletes(con, transport=transport)
    finally:
        con.close()


async def start_media(app: Any, cfg: Config) -> None:
    """Build the runner, cache and context from the settings; needs `app.state.con_factory`."""
    connect = app.state.con_factory
    con = connect()
    try:
        workers = int(knobs.get(con, "ffmpeg_workers"))
        cap_bytes = int(knobs.get(con, "cache_cap_mb")) * 1024 * 1024
    finally:
        con.close()
    await asyncio.to_thread(clean_scratch, cfg.data_dir / "tmp")      # before the first request can use it
    await asyncio.to_thread(clean_pending, cfg.saved_dir)
    userfonts.set_data_dir(cfg.data_dir)                              # the owner's caption fonts, read when the folder changes
    runner = Runner(workers)
    cache = DiskCache(connect, cfg.cache_dir, cap_bytes)
    await asyncio.to_thread(cache.reconcile)
    app.state.media = MediaContext(cfg, connect, runner, cache, paths.resolver(cfg, connect))
    app.state.media.crops.reopen()                                    # a reused object must accept requests again
    app.state.media_tasks = set()
    app.state.link_tasks = set()                                      # background flushes of the link deletion list
    app.state.media_closing = False
    # objects whose piece is gone and whose delete failed: tried in the background, so a bucket that does not answer
    # never delays start-up
    app.state.media_links_retry = asyncio.create_task(
        asyncio.to_thread(_retry_link_deletes, connect, getattr(app.state, "links_transport", None)))
    app.state.media_selftest = asyncio.create_task(_self_tests(app, runner))


async def cancel_media_work(app: Any) -> None:
    """Cancel every running and queued render, the self-test and the background crop detection at once, and wait until
    each FFmpeg process they started is gone. Safe to call before the media pipeline exists, and more than once.

    The server calls this when a stop signal arrives, before it waits for open requests; the requests that were
    waiting for a render then end (the server answers them with 503)."""
    media = getattr(app.state, "media", None)
    if media is None:
        return
    app.state.media_closing = True               # from here _serve starts no new work, so the list below is complete
    await media.crops.close()
    tasks = [t for t in (getattr(app.state, "media_selftest", None), getattr(app.state, "media_links_retry", None),
                         *getattr(app.state, "media_tasks", ()), *getattr(app.state, "link_tasks", ())) if t]
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


async def stop_media(app: Any) -> None:
    """Cancel running requests and the self-test, and wait until every FFmpeg process they started is gone."""
    await cancel_media_work(app)
