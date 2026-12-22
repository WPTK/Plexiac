"""Stop server work when the client has gone.

A browser aborts its request when the next key is typed, but the worker thread that was answering it keeps going
unless something tells it. `run_unless_gone` runs plain (blocking) work in the threadpool and, while it runs, polls the
connection; when the client is gone it sets the caller's `cancel` event, which the work reads through its `Stop`
(`index/engine.py`).
"""
from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable

from fastapi import Request
from starlette.concurrency import run_in_threadpool


async def _watch(request: Request, work: asyncio.Future, cancel: threading.Event) -> None:
    while not work.done():
        if await request.is_disconnected():
            cancel.set()
            return
        await asyncio.sleep(0.1)    # shortcut: polling at 10 Hz; switch to a receive() listener if it ever shows


async def run_unless_gone[T](request: Request, cancel: threading.Event, fn: Callable[..., T], *args) -> T:
    """`fn(*args)` in the threadpool. If the client disconnects meanwhile, `cancel` is set so `fn` can stop early."""
    work = asyncio.ensure_future(run_in_threadpool(fn, *args))
    watcher = asyncio.create_task(_watch(request, work, cancel))
    try:
        return await work
    except asyncio.CancelledError:
        cancel.set()
        raise
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
