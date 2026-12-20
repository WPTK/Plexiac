"""A data folder the process cannot use gives one plain sentence and exit code 78, never a traceback.

Each test runs the real command (`plexiac serve`) as a subprocess."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
CODE = "import sys; from plexiac import cli; sys.exit(cli.main(['serve']))"


def serve(data_dir: Path, port: int = 0, timeout: float = 20) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(SRC), "PLEXIAC_DATA_DIR": str(data_dir), "PLEXIAC_HOST": "127.0.0.1",
           "PLEXIAC_PORT": str(port or 7571)}
    return subprocess.run([sys.executable, "-c", CODE], env=env, capture_output=True, text=True, timeout=timeout)


def assert_plain_failure(run: subprocess.CompletedProcess, folder: Path) -> None:
    assert run.returncode == 78, run.stderr
    assert "Traceback" not in run.stderr
    assert str(folder) in run.stderr
    assert len(run.stderr.strip().splitlines()) == 1, run.stderr


def test_file_where_the_folder_should_be(tmp_path):
    blocker = tmp_path / "data"
    blocker.write_text("not a folder")
    run = serve(blocker)
    assert_plain_failure(run, blocker)
    assert "not a folder" in run.stderr


def test_missing_parent(tmp_path):
    folder = tmp_path / "missing" / "data"
    run = serve(folder)
    assert_plain_failure(run, folder)
    assert "parent folder" in run.stderr
    assert not (tmp_path / "missing").exists()


@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs a POSIX user that is not root; root can write anywhere")
def test_unwritable_folder_names_the_user_and_the_fix(tmp_path):
    folder = tmp_path / "data"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        run = serve(folder)
    finally:
        folder.chmod(0o700)
    assert_plain_failure(run, folder)
    assert f"user id {os.getuid()}" in run.stderr
    assert f"chown -R {os.getuid()}:{os.getgid()}" in run.stderr


@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs a POSIX user that is not root; root can write anywhere")
def test_unwritable_cache_folder_under_a_good_data_folder(tmp_path):
    folder = tmp_path / "data"
    (folder / "cache").mkdir(parents=True)
    (folder / "cache").chmod(0o500)
    try:
        run = serve(folder)
    finally:
        (folder / "cache").chmod(0o700)
    assert_plain_failure(run, folder / "cache")


def test_a_good_folder_starts_normally(tmp_path):
    from test_shutdown import Server
    s = Server(tmp_path)
    try:
        s.wait_ready()
        s.stop()
        assert s.proc.returncode == 0, s.text()
    finally:
        s.close()


def test_a_database_from_a_newer_version_is_refused_and_left_alone(tmp_path):
    """Rolling back to an older image after an update that changed the database: say so and stop, change nothing."""
    import sqlite3

    from plexiac import db
    newer = len(db.MIGRATIONS) + 1
    db.open_database(tmp_path / "plexiac.db").close()
    con = sqlite3.connect(tmp_path / "plexiac.db")
    con.execute(f"PRAGMA user_version={newer}")
    con.close()
    run = serve(tmp_path, timeout=20)
    assert run.returncode == 78, run.stderr
    assert "Traceback" not in run.stderr
    assert len(run.stderr.strip().splitlines()) == 1, run.stderr
    assert "newer version of Plexiac" in run.stderr and "backup" in run.stderr
    con = sqlite3.connect(tmp_path / "plexiac.db")
    assert con.execute("PRAGMA user_version").fetchone()[0] == newer
    con.close()
    env = {**os.environ, "PYTHONPATH": str(SRC), "PLEXIAC_DATA_DIR": str(tmp_path)}
    status = subprocess.run([sys.executable, "-c", CODE.replace("serve", "index-status")], env=env, capture_output=True,
                            text=True, timeout=20)
    assert status.returncode == 78 and "Traceback" not in status.stderr, status.stderr
    with pytest.raises(db.NewerSchema):            # the same refusal for anything else that opens the database
        db.open_database(tmp_path / "plexiac.db")
