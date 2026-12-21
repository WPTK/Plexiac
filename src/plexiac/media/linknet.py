"""One overall time limit for a request to the bucket.

httpx times each read and write on its own, so a peer that sends a byte now and then keeps a request open for good.
`DeadlineTransport` builds the connection pool on a network layer that stops every read, write and connect at one
point in time, whatever the other side does. Used by `links` for every upload and delete.

The limit covers reading, writing and the handshake. Looking up the name and trying each of its addresses is not under
it: each connect attempt is bounded by the connect timeout, once per address."""
from __future__ import annotations

import time

import httpcore
import httpx


class Deadline:
    def __init__(self, seconds: float) -> None:
        self.at = time.monotonic() + seconds

    def left(self) -> float:
        return self.at - time.monotonic()

    def passed(self) -> bool:
        return self.left() <= 0


class _Stream(httpcore.NetworkStream):
    """A connection that stops at one overall time. Every read and write waits at most until the deadline, so a peer
    that sends a byte now and then cannot keep a request open past it."""

    def __init__(self, inner: httpcore.NetworkStream, limit: Deadline) -> None:
        self._inner, self._limit = inner, limit

    def _left(self, timeout: float | None, error: type[Exception]) -> float:
        left = self._limit.left()
        if left <= 0:
            raise error("deadline passed")
        return left if timeout is None else min(timeout, left)

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, self._left(timeout, httpcore.ReadTimeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        for start in range(0, len(buffer), 65536):                      # in pieces, so the deadline is checked as it goes
            self._inner.write(buffer[start:start + 65536], self._left(timeout, httpcore.WriteTimeout))

    def close(self) -> None:
        self._inner.close()

    def start_tls(self, ssl_context, server_hostname: str | None = None, timeout: float | None = None):
        return _Stream(self._inner.start_tls(ssl_context, server_hostname, self._left(timeout, httpcore.ConnectTimeout)),
                               self._limit)

    def get_extra_info(self, info: str):
        return self._inner.get_extra_info(info)


class _Backend(httpcore.NetworkBackend):
    def __init__(self, deadline: Deadline) -> None:
        self._limit, self._real = deadline, httpcore.SyncBackend()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        left = self._limit.left()
        if left <= 0:
            raise httpcore.ConnectTimeout("deadline passed")
        stream = self._real.connect_tcp(host, port, left if timeout is None else min(timeout, left), local_address,
                                        socket_options)
        return _Stream(stream, self._limit)

    def connect_unix_socket(self, path, timeout=None, socket_options=None):   # never used: the address is https or http
        raise httpcore.ConnectError("unix sockets are not used")

    def sleep(self, seconds: float) -> None:
        self._real.sleep(seconds)


class DeadlineTransport(httpx.HTTPTransport):
    """The ordinary transport with its connection pool built on a connection that ends at `deadline`."""

    def __init__(self, deadline: Deadline) -> None:
        super().__init__(trust_env=False)
        self._pool = httpcore.ConnectionPool(ssl_context=httpx.create_ssl_context(trust_env=False),
                                             network_backend=_Backend(deadline))
