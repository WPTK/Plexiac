"""A small program the crash and snapshot tests run in a child process, and the checks they make afterwards.
Not collected by pytest (the name does not start with `test_`).

    python db_writer.py write   <db> <hold_after>   index every item, one transaction each
    python db_writer.py rebuild <db> <hold_after>   run the rebuild in chunks of three
    python db_writer.py migrate <db> <cut>          leave the process dead after <cut> steps of the migration

Every mode prints one line at each step it has finished (`committed 3`, `chunk 6`). With `hold_after` above zero the
child stops inside the transaction that makes the Nth change to the search index, prints `held` and waits for input
that never comes: the parent kills it there, with a write half done. A hard exit leaves the file as a power cut or
`docker kill` does (no flush, no clean close); it does not test the disk's own write order."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from plexiac import db
from plexiac.index import maintenance, store
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.models import Cue

SRC = Path(__file__).resolve().parents[1] / "src"
GAP_MS = 6000


def cues_for(item_id: int) -> list[Cue]:
    return [Cue(seq=i, start_ms=1000 + i * 2000, end_ms=2500 + i * 2000, text=f"line {i} of title {item_id} on the harbor")
            for i in range(6)]


def seed(con, items: int, *, indexed: bool) -> None:
    """A library of `items` titles. `indexed`: each is already read (cues, transcript, search document)."""
    lib = con.execute("INSERT INTO library(plex_key, title, kind, enabled) VALUES ('k', 'Demo', 'movie', 1)").lastrowid
    engine = SqliteTextIndex(con)
    detail = json.dumps({"state": "api", "track": {"key": "/k/1", "index": 2, "codec": "srt", "external": True}})
    for n in range(1, items + 1):
        item_id = con.execute(
            "INSERT INTO item(rating_key, library_id, kind, title, sub_state, sub_source, sub_detail, media) "
            "VALUES (?, ?, 'movie', ?, ?, ?, ?, '{}')",
            (f"rk-{n}", lib, f"Title {n}", "indexed" if indexed else "pending", "plex" if indexed else None, detail)).lastrowid
        if indexed:
            with db.transaction(con):
                store.index_item(con, engine, item_id, cues_for(item_id), gap_ms=GAP_MS)


def problems(con) -> list[str]:
    """What is wrong with the database, in words; an empty list is a sound one.

    Besides SQLite's own check: for every item the stored cue count is the number of cue rows, a transcript exists
    exactly when there are cues, and a search document exists exactly when there is a transcript (the document is
    read by row number, which is what search joins on)."""
    out = []
    first = con.execute("PRAGMA integrity_check").fetchall()
    if [r[0] for r in first] != ["ok"]:
        out.append(f"integrity_check: {[r[0] for r in first][:3]}")
    if con.execute("PRAGMA foreign_key_check").fetchall():
        out.append("foreign_key_check found rows")
    docs = {r[0] for r in con.execute("SELECT rowid FROM doc")}
    for item in con.execute("SELECT id, n_cues FROM item ORDER BY id").fetchall():
        item_id, n_cues = item[0], item[1]
        cues = con.execute("SELECT count(*) FROM cue WHERE item_id = ?", (item_id,)).fetchone()[0]
        transcript = con.execute("SELECT count(*) FROM transcript WHERE item_id = ?", (item_id,)).fetchone()[0]
        if n_cues != cues:
            out.append(f"item {item_id}: n_cues {n_cues} but {cues} cue rows")
        if bool(transcript) != bool(cues):
            out.append(f"item {item_id}: {cues} cue rows but {transcript} transcript rows")
        if (item_id in docs) != bool(transcript):
            out.append(f"item {item_id}: transcript {bool(transcript)} but search document {item_id in docs}")
    known = {r[0] for r in con.execute("SELECT id FROM item")}
    for table in ("cue", "transcript"):
        orphans = con.execute(f"SELECT count(*) FROM {table} WHERE item_id NOT IN (SELECT id FROM item)").fetchone()[0]
        if orphans:
            out.append(f"{orphans} {table} rows belong to no item")
    if docs - known:
        out.append(f"search documents with no item: {sorted(docs - known)[:5]}")
    return out


def after_a_kill(step, *, seconds: float = 15.0):
    """Run `step()`, trying again while Windows still holds the locks of a process that was just killed.

    A killed process's byte-range locks on the database and its shared-memory file are let go a moment after the
    process has ended; until then a read of the `-shm` file fails with "locked a portion of the file" and SQLite
    answers "disk I/O error" instead of "busy". The loop ends the moment the locks are gone and never runs on Linux.
    shortcut: a bounded poll, because Windows offers nothing to wait on; drop it if the tests only ever run on Linux."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return step()
        except PermissionError:
            pass
        except sqlite3.OperationalError as e:
            if (e.sqlite_errorcode or 0) & 0xFF != sqlite3.SQLITE_IOERR:
                raise
        if time.monotonic() > deadline:
            return step()
        time.sleep(0.05)


class Child:
    """A child process of the test, killed by its own PID and no other way."""

    def __init__(self, *args: str | Path):
        env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONUNBUFFERED": "1"}
        self.proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), *map(str, args)], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.lines: list[str] = []

    def read_until(self, prefix: str) -> str:
        """Read progress lines until one starts with `prefix`; fails if the child ends first."""
        while True:
            line = self.proc.stdout.readline()
            assert line, f"the child ended before printing {prefix!r}: {self.proc.wait()} {self.proc.stderr.read()[-800:]}"
            self.lines.append(line.strip())
            if line.startswith(prefix):
                return line.strip()

    def kill(self) -> None:
        self.proc.kill()
        self.proc.wait()
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            stream.close()

    def finish(self) -> int:
        """Wait for the child to end by itself; returns its exit code."""
        code = self.proc.wait()
        self.err = self.proc.stderr.read()
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            stream.close()
        return code


class _Hold(SqliteTextIndex):
    """The search index, except that the Nth change to it stops the process inside the open transaction."""

    def __init__(self, con, hold_after: int):
        super().__init__(con)
        self.hold_after = hold_after
        self.changes = 0

    def _maybe_hold(self) -> None:
        self.changes += 1
        if self.hold_after and self.changes == self.hold_after:
            print("held", flush=True)
            sys.stdin.readline()          # nothing is ever sent: the parent kills this process here

    def replace(self, item_id: int, text: str) -> None:
        SqliteTextIndex.delete(self, item_id)
        self._maybe_hold()                # the cue rows and the transcript are written, the search document is not
        self.con.execute("INSERT INTO doc(rowid, t) VALUES (?, ?)", (item_id, text))

    def delete(self, item_id: int) -> None:
        super().delete(item_id)
        self._maybe_hold()


def _write(path: str, hold_after: int) -> None:
    con = db.connect(path)
    engine = _Hold(con, hold_after)
    ids = [r[0] for r in con.execute("SELECT id FROM item WHERE n_cues = 0 ORDER BY id")]
    for n, item_id in enumerate(ids, start=1):
        with db.transaction(con):
            store.index_item(con, engine, item_id, cues_for(item_id), gap_ms=GAP_MS)
        print(f"committed {item_id}", flush=True)
        if n % 4 == 0:
            with db.transaction(con):
                store.remove_item(con, engine, item_id)
            print(f"removed {item_id}", flush=True)


def _rebuild(path: str, hold_after: int) -> None:
    con = db.connect(path)
    maintenance.rebuild_index(con, chunk=3, engine=_Hold(con, hold_after),
                              progress=lambda done, total: print(f"chunk {done}", flush=True))
    print("finished", flush=True)


def _migrate(path: str, cut: int) -> None:
    con = db.connect(path)
    steps = 0

    def count() -> int:
        nonlocal steps
        steps += 1
        if steps >= cut:
            os._exit(9)
        return 0

    con.set_progress_handler(count, 50)
    print("migrating", flush=True)
    db.migrate(con)
    print("finished", flush=True)


if __name__ == "__main__":
    mode, path, number = sys.argv[1], sys.argv[2], int(sys.argv[3])
    {"write": _write, "rebuild": _rebuild, "migrate": _migrate}[mode](path, number)
