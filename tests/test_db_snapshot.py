"""A copy of the data folder taken while Plexiac is writing. A volume snapshot is one instant: `plexiac.db`, its `-wal`
and its `-shm` are copied together, and the copy opens, passes the checks and serves. The online backup API is the
other way to take a sound copy while the program runs.

Copying `plexiac.db` on its own while it runs is NOT claimed to be safe anywhere in this file: with the write-ahead
log in use, a checkpoint can leave that one file torn. A real volume or hypervisor snapshot is not tested here; the
writer is killed first, which leaves the three files as they were at that instant."""
from __future__ import annotations

import json
import shutil
import sqlite3
import threading
import urllib.request

from db_writer import GAP_MS, Child, after_a_kill, cues_for, problems, seed
from plexiac import db
from plexiac.index import store
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_shutdown import Server


def _indexed(con) -> list[int]:
    return [r[0] for r in con.execute("SELECT id FROM item WHERE n_cues > 0 ORDER BY id")]


def test_a_snapshot_taken_while_the_crawler_writes_restores_to_a_working_instance(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    con = db.open_database(live / "plexiac.db")
    seed(con, 40, indexed=False)
    con.close()
    child = Child("write", live / "plexiac.db", 0)
    for _ in range(7):
        child.read_until("committed")
    child.kill()                         # the writer is mid-stream: the files are as that instant left them
    data = tmp_path / "data"
    data.mkdir()
    wal = live / "plexiac.db-wal"
    assert wal.exists() and wal.stat().st_size > 0, "the point is a log that has not been checkpointed"
    for name in ("plexiac.db", "plexiac.db-wal", "plexiac.db-shm"):
        if (live / name).exists():
            after_a_kill(lambda name=name: shutil.copy2(live / name, data / name))

    copy = after_a_kill(lambda: db.open_database(data / "plexiac.db"))
    try:
        assert problems(copy) == []
        indexed = _indexed(copy)
        assert len(indexed) >= 5
    finally:
        copy.close()

    server = Server(tmp_path)            # serves the restored folder
    try:
        server.wait_ready()
        with urllib.request.urlopen(server.url("/api/search?q=harbor"), timeout=10) as r:
            hits = json.load(r)["hits"]
        assert hits and {h["item"]["title"] for h in hits} <= {f"Title {i}" for i in indexed}
        with urllib.request.urlopen(server.url("/"), timeout=10) as r:
            assert r.status == 200
        server.stop()
        assert server.proc.returncode == 0, server.text()
    finally:
        server.close()


def test_the_online_backup_api_copy_is_consistent_while_writing(tmp_path):
    path = tmp_path / "plexiac.db"
    src = db.open_database(path)
    seed(src, 60, indexed=False)
    src.close()
    committed = threading.Semaphore(0)
    stop = threading.Event()
    failures: list[BaseException] = []

    def write() -> None:
        con = db.connect(path)
        engine = SqliteTextIndex(con)
        try:
            for (item_id,) in con.execute("SELECT id FROM item ORDER BY id").fetchall():
                if stop.is_set():
                    break
                with db.transaction(con):
                    store.index_item(con, engine, item_id, cues_for(item_id), gap_ms=GAP_MS)
                committed.release()
        except BaseException as e:
            failures.append(e)
            committed.release()
        finally:
            con.close()

    writer = threading.Thread(target=write)
    writer.start()
    for _ in range(5):
        assert committed.acquire(timeout=20)
    reader = db.connect(path)
    target = sqlite3.connect(tmp_path / "backup.db")
    try:
        reader.backup(target)            # one step: a consistent view even though the writer is still going
    finally:
        reader.close()
        stop.set()
        writer.join(20)
    assert failures == []
    assert target.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    target.close()
    copy = db.open_database(tmp_path / "backup.db")
    try:
        assert problems(copy) == [] and len(_indexed(copy)) >= 5
    finally:
        copy.close()
