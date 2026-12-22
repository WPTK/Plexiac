from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from plexiac import db

try:
    from hypothesis import HealthCheck, settings
except ImportError:      # the property tests skip themselves when Hypothesis is not installed
    settings = None
else:
    # One name picks the size: "ci" (the default) keeps the whole property suite under a minute and is deterministic,
    # so a failure reproduces; "nightly" digs deeper. The example database is off in both: nothing is written to the repo.
    _COMMON = dict(deadline=None, database=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    settings.register_profile("ci", max_examples=100, derandomize=True, **_COMMON)
    settings.register_profile("nightly", max_examples=1000, derandomize=False, **_COMMON)
    settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))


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
