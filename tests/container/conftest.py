"""Load the gate scripts as modules (they are scripts, not part of the installed package). No Docker, no FFmpeg."""
from __future__ import annotations

import importlib.util
import json
import shutil
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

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


@pytest.fixture
def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def make_gate(gate, tmp_path, free_port):
    made = []

    def make(files=None):
        fx = tmp_path / "fx"
        fx.mkdir(exist_ok=True)
        (fx / "manifest.json").write_text(json.dumps({"key": "k", "files": files or []}), encoding="utf-8")
        a = SimpleNamespace(image="img:t", fixtures=str(fx), out=str(tmp_path / "out"), name="gate-test", port=free_port, calibrate=False)
        g = gate.Gate(a)
        g.ids = {"uhd_hdr10.mkv": 1, "uhd_hlg.mkv": 2, "long_letterbox.mkv": 3}
        g.cid = "cid-main"
        made.append(g)
        return g
    yield make
    for g in made:
        shutil.rmtree(g.data_dir, ignore_errors=True)
