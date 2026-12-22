from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from plexiac import db


@pytest.fixture
def con(tmp_path: Path) -> sqlite3.Connection:
    """A fresh, migrated database."""
    c = db.open_database(tmp_path / "plexiac.db")
    yield c
    c.close()


def pytest_addoption(parser):
    parser.addoption("--flow-report", default=None, metavar="FOLDER",
                     help="where the browser pass writes its results and pictures (default: a temporary folder); "
                          "scripts/flow_report.py turns the folder into one report")
