"""Plexiac killed hard in the middle of a write, a rebuild or a schema upgrade leaves a database that opens, passes its
own checks and carries on. The child process ends with no clean-up (`kill`, or `os._exit` from inside SQLite's
progress callback), which is the file a power cut or `docker kill` leaves behind. The disk's own write order and
`fsync` are not tested: with `synchronous=NORMAL` the last commits can be lost on a power cut, so these tests assert
that the file is sound, never that the last commit is there."""
from __future__ import annotations

import sqlite3

import pytest

from db_writer import Child, after_a_kill, problems, seed
from plexiac import db
from plexiac.index import maintenance
from test_db_upgrade import _build, _shape

START_VERSIONS = list(range(len(db.MIGRATIONS)))     # 0: no file content at all


def _steps_to_migrate(path, tmp_path, version: int) -> int:
    """How many SQLite steps the upgrade from `version` takes, counted on a copy."""
    copy = tmp_path / f"count-{version}.db"
    _build(copy, version).close()
    con = db.connect(copy)
    steps = 0

    def count() -> int:
        nonlocal steps
        steps += 1
        return 0

    con.set_progress_handler(count, 50)
    db.migrate(con)
    con.close()
    return steps


@pytest.mark.parametrize("version", START_VERSIONS)
def test_a_crash_mid_migration_leaves_the_old_version_and_it_migrates_again(tmp_path, version):
    total = _steps_to_migrate(tmp_path / "x.db", tmp_path, version)
    fresh = db.open_database(tmp_path / "fresh.db")
    for cut in (1, total // 2, total - 1):       # the first step, the middle (inside a table or ALTER), just before COMMIT
        path = tmp_path / f"v{version}-{cut}.db"
        _build(path, version).close()
        child = Child("migrate", path, cut)
        assert child.finish() == 9, child.err
        raw = sqlite3.connect(path)
        try:
            assert after_a_kill(lambda raw=raw: raw.execute("PRAGMA user_version").fetchone()[0]) == version, f"cut {cut}: the upgrade was not all or nothing"
        finally:
            raw.close()
        con = after_a_kill(lambda path=path: db.open_database(path))
        try:
            assert con.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
            assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert _shape(con) == _shape(fresh), f"cut {cut}"
        finally:
            con.close()
    fresh.close()


def _open_after_crash(path) -> sqlite3.Connection:
    con = after_a_kill(lambda: db.open_database(path))       # recovers the write-ahead log, as a restart does
    assert problems(con) == []
    return con


def _indexed(con) -> list[int]:
    return [r[0] for r in con.execute("SELECT id FROM item WHERE n_cues > 0 ORDER BY id")]


# The Nth change to the search index: 1 and 3 are the first and third item's document, 5 is the removal of item 4's
# document, 6 is item 5's. The child stops there with the write half done, so only the earlier items may be seen.
@pytest.mark.parametrize("hold, expected", [(1, []), (3, [1, 2]), (6, [1, 2, 3])])
def test_a_kill_mid_write_never_leaves_a_half_indexed_item(tmp_path, hold, expected):
    path = tmp_path / "plexiac.db"
    con = db.open_database(path)
    seed(con, 12, indexed=False)
    con.close()
    child = Child("write", path, hold)
    child.read_until("held")
    child.kill()
    con = _open_after_crash(path)
    try:
        assert _indexed(con) == expected
    finally:
        con.close()


@pytest.mark.parametrize("after", [1, 5, 9])
def test_a_kill_between_and_during_writes_leaves_a_sound_index(tmp_path, after):
    """No hold: the child keeps writing while the parent reads its progress line and kills it, wherever it is."""
    path = tmp_path / "plexiac.db"
    con = db.open_database(path)
    seed(con, 40, indexed=False)
    con.close()
    child = Child("write", path, 0)
    for _ in range(after):
        child.read_until("committed")
    child.kill()
    con = _open_after_crash(path)
    try:
        assert len(_indexed(con)) >= after - after // 4        # every printed commit was durable in the file
    finally:
        con.close()


def _rebuilt(con) -> None:
    result = maintenance.rebuild_index(con, chunk=3)
    assert result == {"items": 9, "queued": 9}
    assert problems(con) == []
    assert _indexed(con) == []
    assert con.execute("SELECT count(*) FROM job WHERE state = 'pending'").fetchone()[0] == 9


def test_a_kill_mid_rebuild_is_resumable(tmp_path):
    """Killed inside the second chunk: the first chunk is whole, the second is not there at all, and running it again finishes."""
    path = tmp_path / "plexiac.db"
    con = db.open_database(path)
    seed(con, 9, indexed=True)
    con.close()
    child = Child("rebuild", path, 5)          # the fifth removal from the index: the second title of chunk two
    child.read_until("held")
    child.kill()
    con = _open_after_crash(path)
    try:
        assert _indexed(con) == [4, 5, 6, 7, 8, 9]       # chunk one (titles 1 to 3) is reset; chunk two rolled back
        _rebuilt(con)
    finally:
        con.close()


def test_a_kill_between_rebuild_chunks_is_resumable(tmp_path):
    path = tmp_path / "plexiac.db"
    con = db.open_database(path)
    seed(con, 9, indexed=True)
    con.close()
    child = Child("rebuild", path, 0)
    child.read_until("chunk 3")
    child.kill()
    con = _open_after_crash(path)
    try:
        _rebuilt(con)
    finally:
        con.close()
