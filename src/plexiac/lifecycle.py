"""Running the server: a clean stop exits 0, and a stop does not wait for renders.

Two things the stock `uvicorn.run` gets wrong for a container that is stopped with SIGTERM:

* uvicorn re-raises the signal it caught once it has shut down, so the process dies from SIGTERM and the exit code is
  128 + 15 even though everything stopped cleanly. `GracefulServer` does not re-raise.
* uvicorn waits for open requests before it runs the app's shutdown, so a running FFmpeg render held the stop up for
  as long as it took. `GracefulServer.shutdown` first cancels every render, and `Draining` answers the requests that
  were waiting for one with 503 and `Retry-After`.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import threading
from collections.abc import Generator
from typing import Any

import uvicorn
from uvicorn.server import HANDLED_SIGNALS

from plexiac.web import errors

RETRY_AFTER_S = "5"


class Draining:
    """ASGI wrapper. Once `draining` is set, new requests get 503, and a request whose work was cancelled by the
    shutdown (and has not started its response) is answered with 503 instead of a broken connection."""

    def __init__(self, app: Any):
        self.app = app
        self.draining = False

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = False

        async def tracked(message: dict) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        async def unavailable() -> None:
            body = json.dumps(errors.body(503, "Plexiac is shutting down. Try again in a moment.")).encode()
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                    (b"retry-after", RETRY_AFTER_S.encode()), (b"connection", b"close")]})
            await send({"type": "http.response.body", "body": body})

        if self.draining:
            return await unavailable()
        try:
            await self.app(scope, receive, tracked)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if self.draining and not started and not (task and task.cancelling()):
                return await unavailable()
            raise


class GracefulServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, gate: Draining):
        super().__init__(config)
        self.gate = gate

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        """uvicorn's version, minus the re-raise of the captured signal at the end."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        originals = {sig: signal.signal(sig, self.handle_exit) for sig in HANDLED_SIGNALS}
        try:
            yield
        finally:
            for sig, handler in originals.items():
                signal.signal(sig, handler)

    async def shutdown(self, sockets: list | None = None) -> None:
        from plexiac.web.media_wiring import cancel_media_work
        self.gate.draining = True
        await cancel_media_work(self.gate.app)
        await super().shutdown(sockets)


def serve(app: Any, *, host: str, port: int) -> int:
    """Run until a stop signal. 0 after a graceful stop; non-zero when the server could not start or crashed."""
    gate = Draining(app)
    # shortcut: 10 s cap on waiting for open connections (inside the 30 s container grace period); one that never
    # closes (seen on Windows when a client resets) is cancelled instead of holding the stop up for ever.
    config = uvicorn.Config(gate, host=host, port=port, log_level="info", timeout_graceful_shutdown=10)
    server = GracefulServer(config, gate)
    try:
        server.run()
    except SystemExit as e:      # uvicorn exits with 1 when the port is taken and 3 when the app's start-up failed
        return e.code if isinstance(e.code, int) else 1
    return 0 if server.started else 1
