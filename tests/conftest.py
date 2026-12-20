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
