"""Load the gate scripts as modules (they are scripts, not part of the installed package). No Docker, no FFmpeg."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def gate():
    return _load("container_gate", SCRIPTS / "container_gate.py")


@pytest.fixture(scope="session")
def fixtures():
    return _load("build_ci_fixtures", SCRIPTS / "build_ci_fixtures.py")
