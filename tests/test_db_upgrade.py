"""Opening a database written by an earlier release: every schema version migrates with its data, the released steps
never change, and two processes starting together on an old database both succeed."""
from __future__ import annotations

import hashlib
import sqlite3
import threading

import pytest

from plexiac import db

# sha256 of each released schema step. A released step is never edited: a change goes in a new step, with its hash
# added here. If this fails because you edited SCHEMA_Vn, add a new step instead.
FROZEN = {
    1: "917f2d7099b12d515421dab4d5993d80e53ab7b8a1183478e30a0b16e6aa2823",
    2: "3c8a93bed7bb97914a4a2c394dfa01e6e18f6928b7c3ebd78166865053e42523",
    3: "3f32e37659df5fe9d58b831dc373302306940905abcac0aa3de7f0f173236af2",
    4: "4e8dcf600c6c04e8573cd61192c1c350a02c6547724d5ef74c46d5befa06e95e",
}


def _build(path, version: int) -> sqlite3.Connection:
    """A database exactly as release `version` left it, made from the frozen scripts."""
    con = sqlite3.connect(path, isolation_level=None)
    for n in range(version):
        con.executescript("BEGIN;" + db.MIGRATIONS[n] + f"PRAGMA user_version={n + 1};COMMIT;")
    return con


def _shape(con: sqlite3.Connection) -> list:
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    out: list = [tuple(r) for r in con.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY name")]
    for t in tables:
        if not t.startswith("sqlite_"):
            out.append((t, [tuple(r) for r in con.execute(f"PRAGMA table_info({t})")]))
    return out


def _fill(con: sqlite3.Connection, version: int) -> dict[str, list]:
    """Representative rows for the tables that exist in `version`; returns what a later read must find."""
    con.execute("INSERT INTO meta VALUES ('setting:crawl_paused', 'true')")
    con.execute("INSERT INTO library(id, plex_key, title, kind, enabled) VALUES (1, 'k1', 'Demo movies', 'movie', 1)")
    con.execute("INSERT INTO item(id, library_id, rating_key, kind, title, year) VALUES (7, 1, 'rk7', 'movie', 'Demo', 1999)")
    con.execute("INSERT INTO cue(item_id, seq, start_ms, end_ms, text) VALUES (7, 0, 1000, 2000, 'hello there')")
    con.execute("INSERT INTO transcript(item_id, norm, starts, seqs) VALUES (7, ' hello there ', x'01000000', x'00000000')")
    con.execute("INSERT INTO doc(rowid, t) VALUES (7, 'hello there')")
    con.execute("INSERT INTO preset(name, query, filters, created_at) VALUES ('p', 'hello', '{}', 5)")
    if version >= 2:
        con.execute("INSERT INTO saved(kind, item_id, title, params, path, mime, bytes, created_at) "
                    "VALUES ('meme', 7, 'Demo', '{}', 'a.jpg', 'image/jpeg', 10, 5)")
    if version >= 3:
        con.execute("UPDATE saved SET link_name = 'AbC.jpg', link_target = 'bucket'")
        con.execute("INSERT INTO link_deletes(object_key, target, queued_at) VALUES ('x.jpg', 'bucket', NULL)")
    tables = ["meta", "library", "item", "cue", "transcript", "preset"]
    tables += ["saved"] * (version >= 2) + ["link_deletes"] * (version >= 3)
    return {t: [tuple(r) for r in con.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in tables}


@pytest.mark.parametrize("version", range(1, len(db.MIGRATIONS) + 1))
def test_every_earlier_version_migrates_with_data(tmp_path, version):
    old = _build(tmp_path / "old.db", version)
    before = _fill(old, version)
    old.close()
    upgraded = db.open_database(tmp_path / "old.db")
    fresh = db.open_database(tmp_path / "fresh.db")
    try:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
        for table, rows in before.items():
            width = len(rows[0])        # the upgrade may add columns; the old ones keep their values
            now = [tuple(r)[:width] for r in upgraded.execute(f"SELECT * FROM {table} ORDER BY 1")]
            assert now == [r[:width] for r in rows], table
        assert upgraded.execute("PRAGMA integrity_check").fetchall()[0][0] == "ok"
        assert upgraded.execute("PRAGMA foreign_key_check").fetchall() == []
        assert _shape(upgraded) == _shape(fresh)
    finally:
        upgraded.close()
        fresh.close()


def test_released_migrations_are_frozen():
    for n, script in enumerate(db.MIGRATIONS, start=1):
        digest = hashlib.sha256(script.encode()).hexdigest()
        assert digest == FROZEN.get(n), (
            f"SCHEMA_V{n} changed (sha256 {digest}). A released step is never edited: add a new step instead.")


def test_two_processes_starting_together_both_succeed(tmp_path):
    """One start is partway through the upgrade when another begins; both end at the latest version."""
    path = tmp_path / "plexiac.db"
    _build(path, 1).close()
    a, b = db.connect(path), db.connect(path)
    inside, release = threading.Event(), threading.Event()
    calls = 0

    def hold() -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            inside.set()
            release.wait(10)
        return 0

    a.set_progress_handler(hold, 100)
    errors: list[BaseException] = []

    def start(con: sqlite3.Connection) -> None:
        try:
            db.migrate(con)
        except BaseException as e:
            errors.append(e)

    first = threading.Thread(target=start, args=(a,))
    first.start()
    assert inside.wait(10)
    second = threading.Thread(target=start, args=(b,))
    second.start()
    threading.Timer(0.5, release.set).start()
    first.join(20)
    second.join(20)
    try:
        assert errors == []
        for con in (a, b):
            assert not con.in_transaction
            assert con.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    finally:
        a.close()
        b.close()
