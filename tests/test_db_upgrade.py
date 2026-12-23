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
    4: "bc2f65b779e10e62cd4b7a6a8d8330f4acf016e3d8a6f1bd68a3b8a72736d579",
    5: "4e8dcf600c6c04e8573cd61192c1c350a02c6547724d5ef74c46d5befa06e95e",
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
    # a second and third item in other states, each with a job: the two tables the newest step makes again
    con.execute("INSERT INTO item(id, library_id, rating_key, kind, title, sub_state, sub_source, sub_detail, sub_fingerprint) "
                "VALUES (8, 1, 'rk8', 'movie', 'Embedded', 'indexed', 'embedded', '{\"track\": {\"index\": 2}}', 'fp8')")
    con.execute("INSERT INTO item(id, library_id, rating_key, kind, title, sub_state, gone) "
                "VALUES (12, 1, 'rk12', 'movie', 'Pictures', 'bitmap', 1)")
    con.execute("INSERT INTO job(item_id, lane, state, priority, attempts, last_error, updated_at) "
                "VALUES (8, 'embedded', 'done', 3, 1, NULL, 9)")
    con.execute("INSERT INTO job(item_id, lane, state, priority, attempts, last_error, updated_at) "
                "VALUES (7, 'api', 'failed', 0, 3, 'it broke', 10)")
    con.execute("INSERT INTO vocab(term, docs) VALUES ('hello', 1)")
    con.execute("INSERT INTO cue(item_id, seq, start_ms, end_ms, text) VALUES (7, 0, 1000, 2000, 'hello there')")
    con.execute("INSERT INTO transcript(item_id, norm, starts, seqs) VALUES (7, ' hello there ', x'01000000', x'00000000')")
    con.execute("INSERT INTO doc(rowid, t) VALUES (7, 'hello there')")
    con.execute("INSERT INTO doc(rowid, t) VALUES (8, 'second film words')")
    con.execute("INSERT INTO preset(name, query, filters, created_at) VALUES ('p', 'hello', '{}', 5)")
    if version >= 2:
        con.execute("INSERT INTO saved(kind, item_id, title, params, path, mime, bytes, created_at) "
                    "VALUES ('meme', 7, 'Demo', '{}', 'a.jpg', 'image/jpeg', 10, 5)")
    if version >= 3:
        con.execute("UPDATE saved SET link_name = 'AbC.jpg', link_target = 'bucket'")
        con.execute("INSERT INTO link_deletes(object_key, target, queued_at) VALUES ('x.jpg', 'bucket', NULL)")
    tables = ["meta", "library", "item", "cue", "transcript", "preset", "job", "vocab"]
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
        # the search document of every item still has the item's id as its rowid
        assert [r[0] for r in upgraded.execute("SELECT id FROM doc_docsize ORDER BY id")] == [7, 8]
        assert {r[0] for r in upgraded.execute("SELECT id FROM doc_docsize")} <= {r[0] for r in upgraded.execute("SELECT id FROM item")}
        assert [r[0] for r in upgraded.execute("SELECT rowid FROM doc WHERE doc MATCH 'second'")] == [8]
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


def _many_items(con: sqlite3.Connection, n: int) -> None:
    con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, 'k1', 'Demo', 'movie')")
    for i in range(1, n + 1):
        con.execute("INSERT INTO item(id, library_id, rating_key, kind, title, media, sub_state, sub_source) "
                    "VALUES (?, 1, ?, 'movie', ?, ?, 'indexed', 'plex')", (i, f"rk{i}", f"Film {i}", "x" * 600))
        con.execute("INSERT INTO job(item_id, lane, state, updated_at) VALUES (?, 'api', 'done', 1)", (i,))


def test_a_crash_in_the_middle_of_the_readers_step_leaves_the_old_version(tmp_path):
    path = tmp_path / "old.db"
    old = _build(path, 3)
    before = _fill(old, 3)
    shape = _shape(old)
    old.close()
    broken = db.SCHEMA_V4.replace("DROP TABLE job_v3;", "SELECT boom FROM nothing_here;")
    assert broken != db.SCHEMA_V4
    con = db.connect(path)
    real = db.MIGRATIONS
    db.MIGRATIONS = [*real[:3], broken]
    try:
        with pytest.raises(sqlite3.OperationalError):
            db.migrate(con)
    finally:
        db.MIGRATIONS = real
    assert not con.in_transaction
    assert con.execute("PRAGMA user_version").fetchone()[0] == 3
    assert _shape(con) == shape                         # no item_v3, no half-made job table
    for table, rows in before.items():
        assert [tuple(r) for r in con.execute(f"SELECT * FROM {table} ORDER BY 1")] == rows, table
    con.close()
    again = db.open_database(path)                      # the real step then runs cleanly
    assert again.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    again.close()


def test_a_full_disk_in_the_readers_step_leaves_the_old_version_and_can_be_retried(tmp_path):
    path = tmp_path / "old.db"
    old = _build(path, 3)
    _many_items(old, 300)
    old.close()
    con = db.connect(path)
    con.execute(f"PRAGMA max_page_count={con.execute('PRAGMA page_count').fetchone()[0] + 3}")
    with pytest.raises(sqlite3.OperationalError) as caught:
        db.migrate(con)
    assert caught.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert not con.in_transaction
    assert con.execute("PRAGMA user_version").fetchone()[0] == 3
    assert con.execute("SELECT count(*) FROM item").fetchone()[0] == 300
    assert con.execute("SELECT count(*) FROM job").fetchone()[0] == 300
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    con.execute("PRAGMA max_page_count=1000000")
    assert db.migrate(con) == len(db.MIGRATIONS)
    assert con.execute("SELECT count(*) FROM item").fetchone()[0] == 300
    con.close()


def test_the_upgrade_keeps_ids_settings_and_saved_pictures_and_takes_the_new_names(tmp_path):
    path = tmp_path / "old.db"
    old = _build(path, 3)
    before = _fill(old, 3)
    old.close()
    con = db.open_database(path)
    try:
        assert [tuple(r) for r in con.execute("SELECT * FROM saved ORDER BY 1")] == [(*r, 0) for r in before["saved"]]   # thumb_bytes
        assert [tuple(r) for r in con.execute("SELECT * FROM meta ORDER BY 1")] == before["meta"]
        assert [r[0] for r in con.execute("SELECT id FROM item ORDER BY id")] == [7, 8, 12]
        con.execute("UPDATE item SET sub_source = 'ocr' WHERE id = 7")
        con.execute("UPDATE item SET sub_source = 'captions' WHERE id = 8")
        con.execute("UPDATE item SET sub_source = 'speech' WHERE id = 12")
        for lane in ("ocr", "captions", "speech"):
            con.execute("UPDATE job SET lane = ? WHERE item_id = 8", (lane,))
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE item SET sub_source = 'whisper' WHERE id = 7")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE job SET lane = 'whisper' WHERE item_id = 8")
        with pytest.raises(sqlite3.IntegrityError):         # the one foreign key survived the rebuild
            con.execute("INSERT INTO item(library_id, rating_key, kind, title) VALUES (99, 'x', 'movie', 'x')")
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert {"item_library", "item_sub_state", "job_pick"} <= names
    finally:
        con.close()


def test_an_older_image_refuses_the_database_with_the_existing_message(tmp_path):
    path = tmp_path / "new.db"
    db.open_database(path).close()
    real = db.MIGRATIONS
    db.MIGRATIONS = real[:3]               # what the previous release knew
    try:
        problem = db.schema_problem(path)
        assert problem and f"database is version {len(real)}" in problem and "understands up to 3" in problem
        assert "restore the backup" in problem
        with pytest.raises(db.NewerSchema, match="restore the backup"):
            db.open_database(path)
    finally:
        db.MIGRATIONS = real
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == len(real)      # the refusal changed nothing
    con.close()
