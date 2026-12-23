"""Single flight for whole renders: every caller asking for the same cache key awaits one piece of work.

The first caller starts the work; later callers wait for the same result (or the same error). One caller going away
(its `cancel` event fires, or it is cancelled) leaves the work running while another caller still waits; when the
last one leaves, the work is cancelled and this returns only once it has stopped, so its scratch files can go.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from plexiac.media.runner import Cancelled

T = TypeVar("T")


async def together[R](jobs: Iterable[Coroutine[Any, Any, R]]) -> list[R]:
    """Run the jobs at the same time and return their results in order. One failure or cancellation stops the rest
    and is raised as itself (the first one), never as an exception group: callers and the API's error mapping see
    the same `Busy`, `Cancelled`, `KeyError` or `FFmpegError` a single job would raise."""
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(job) for job in jobs]
    except ExceptionGroup as errors:
        raise errors.exceptions[0] from None
    return [task.result() for task in tasks]


@dataclass
class _Flight:
    task: asyncio.Task
    waiters: int = 0
    done_key: str = field(default="")


class Flights:
    def __init__(self) -> None:
        self._flights: dict[str, _Flight] = {}

    def active(self) -> int:
        return len(self._flights)

    async def run(self, key: str, work: Callable[[], Awaitable[T]], cancel: asyncio.Event | None = None) -> T:
        flight = self._flights.get(key)
        if flight is None:
            task = asyncio.ensure_future(work())
            flight = _Flight(task, done_key=key)
            self._flights[key] = flight
            task.add_done_callback(lambda t, f=flight: (self._drop(f), t.cancelled() or t.exception()))
        flight.waiters += 1
        watcher = asyncio.ensure_future(cancel.wait()) if cancel is not None else None
        try:
            await asyncio.wait({flight.task, *([watcher] if watcher else [])}, return_when=asyncio.FIRST_COMPLETED)
            if not flight.task.done():
                raise Cancelled("cancelled by the caller")
            return flight.task.result()
        finally:
            if watcher is not None:
                watcher.cancel()
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.task.done():
                self._drop(flight)
                flight.task.cancel()
                await asyncio.wait({flight.task})

    def _drop(self, flight: _Flight) -> None:
        if self._flights.get(flight.done_key) is flight:
            del self._flights[flight.done_key]
