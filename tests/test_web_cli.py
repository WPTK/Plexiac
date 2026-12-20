from __future__ import annotations

import pytest

from plexiac import cli, db
from test_crawler_support import add_item, add_library


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("PLEXIAC_DATA_DIR", str(tmp_path))
    return tmp_path


def test_index_status_on_empty_database(data_dir, capsys):
    assert cli.main(["index-status"]) == 0
    assert "No libraries yet" in capsys.readouterr().out


def test_index_status_prints_coverage_and_jobs(data_dir, capsys):
    con = db.open_database(data_dir / "plexiac.db")
    lib = add_library(con)
    add_item(con, lib, "A", state="indexed", source="plex", lane=None)
    add_item(con, lib, "B")
    con.close()
    assert cli.main(["index-status"]) == 0
    out = capsys.readouterr().out
    assert "Example Films (2 items)" in out
    assert "indexed" in out and "plex 1" in out
    assert "api pending 1" in out


def test_sync_without_plex_fails_with_a_message(data_dir, capsys, monkeypatch):
    monkeypatch.delenv("PLEXIAC_PLEX_URL", raising=False)
    monkeypatch.delenv("PLEXIAC_PLEX_TOKEN", raising=False)
    import sys
    import types
    stub = types.ModuleType("plexiac.plex.sync")
    stub.sync_library = None
    monkeypatch.setitem(sys.modules, "plexiac.plex.sync", stub)
    assert cli.main(["sync"]) == 1
    assert "Plex is not set up yet" in capsys.readouterr().err


def test_unknown_command_exits(data_dir):
    with pytest.raises(SystemExit):
        cli.main(["bogus"])
