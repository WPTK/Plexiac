"""Black-bar detection for items nobody has opened yet, run in the background so a preview never waits for it."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from plexiac.media.runner import Busy, FFmpegError

if TYPE_CHECKING:
    from plexiac.media.context import MediaContext

QUEUE_LIMIT = 64                 # items waiting for background detection; more are dropped (a later preview asks again)


class BackgroundCrops:
    """Detection run after the preview that asked for it was already answered.

    One detection at a time, one flight per item (`probe.crop` takes it, so a foreground request shares it), none started while the FFmpeg queue has waiters
    (the request is dropped; the next preview of the item asks again), and `close()` cancels the work at shutdown."""

    def __init__(self) -> None:
        self._wanted: dict[int, None] = {}
        self._current: int | None = None
        self._task: asyncio.Task | None = None
        self._finished = 0
        self._closed = False

    def request(self, ctx: MediaContext, item_id: int, detect: Callable[[MediaContext, int], Awaitable]) -> None:
        if self._closed or item_id == self._current or item_id in self._wanted or len(self._wanted) >= QUEUE_LIMIT:
            return
        self._wanted[item_id] = None
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._drain(ctx, detect))
            self._task.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def _drain(self, ctx: MediaContext, detect: Callable[[MediaContext, int], Awaitable]) -> None:
        while self._wanted:
            item_id = next(iter(self._wanted))
            del self._wanted[item_id]
            if ctx.runner.stats()["waiting"] > 0:
                self._wanted.clear()                    # busy: give way to the people waiting
                return
            self._current = item_id
            try:
                await detect(ctx, item_id)              # `crop` takes the per-item flight itself
            except (OSError, KeyError, ValueError, Busy, FFmpegError):
                pass                                    # best effort: the item is asked for again by the next preview
            finally:
                self._current = None
                self._finished += 1

    def stats(self) -> dict:
        return {"queued": len(self._wanted) + (self._current is not None), "finished": self._finished}

    def reopen(self) -> None:
        self._closed = False

    async def close(self) -> None:
        self._closed = True                             # a thumbnail finishing during the stop must not start new work
        self._wanted.clear()
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task})
