"""One read connection per thread, built on the app's connection factory.

Search handlers are plain functions that FastAPI runs in its threadpool; each pool thread keeps its own connection
for as long as it lives, so searches never share a connection and never wait on one another.
"""
from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Callable


class ThreadConnections:
    def __init__(self, factory: Callable[[], sqlite3.Connection]):
        self._factory = factory
        self._local = threading.local()
        self._lock = threading.Lock()
        self._all: list[sqlite3.Connection] = []

    def get(self) -> sqlite3.Connection:
        con = getattr(self._local, "con", None)
        if con is None:
            con = self._local.con = self._factory()
            with self._lock:
                self._all.append(con)
        return con

    def close_all(self) -> None:
        """Called at shutdown, after the worker threads are done; connections allow use from another thread."""
        with self._lock:
            conns, self._all = self._all, []
        for con in conns:
            with contextlib.suppress(sqlite3.Error):
                con.close()
