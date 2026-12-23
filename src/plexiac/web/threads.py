"""One read connection per thread, built on the app's connection factory.

Search handlers are plain functions that FastAPI runs in its threadpool; each pool thread keeps its own connection
for as long as it lives, so searches never share a connection and never wait on one another. The pool retires a
thread that has been idle and starts another when it needs one, so a connection is closed when its thread ends: the
number of open read connections follows the number of live threads and cannot grow with the number that ever existed.
"""
from __future__ import annotations

import contextlib
import sqlite3
import threading
import weakref
from collections.abc import Callable


class _Slot:
    """What a thread holds. The thread's local storage is dropped when the thread ends, which drops the slot and
    runs its finalizer; nothing else keeps the slot alive (the registry below is weak).

    Nothing may hold a _Slot (no cache, closure or list): a second reference keeps the connection open after its
    thread ends and brings the leak back. Hold the connection only through slot.con, as get() does.
    shortcut: relies on CPython dropping thread-local storage at thread end; another runtime needs an explicit close."""

    def __init__(self, con: sqlite3.Connection):
        self.con = con
        self._finalizer = weakref.finalize(self, _close, con)

    def close(self) -> None:
        self._finalizer()


def _close(con: sqlite3.Connection) -> None:
    with contextlib.suppress(sqlite3.Error):
        con.close()


class ThreadConnections:
    def __init__(self, factory: Callable[[], sqlite3.Connection]):
        self._factory = factory
        self._local = threading.local()
        self._lock = threading.Lock()
        self._slots: weakref.WeakSet[_Slot] = weakref.WeakSet()

    def get(self) -> sqlite3.Connection:
        slot = getattr(self._local, "slot", None)
        if slot is None:
            slot = self._local.slot = _Slot(self._factory())
            with self._lock:
                self._slots.add(slot)
        return slot.con

    def close_all(self) -> None:
        """Called at shutdown, after the worker threads are done; connections allow use from another thread."""
        with self._lock:
            slots = list(self._slots)
            self._slots.clear()
        for slot in slots:
            slot.close()
