"""The test server's port hand-off and the per-test trace line, both of which must hold when files run side by side."""
from __future__ import annotations

import io
import sys
import threading
import urllib.request

import pytest
import uvicorn

from plexiac import demo

from . import conftest
from .conftest import serve

pytestmark = pytest.mark.browser


@pytest.fixture(scope="module")
def tiny_data(tmp_path_factory):
    data = tmp_path_factory.mktemp("ports-demo") / "data"
    demo.build(data, episodes=1, limit=1, seconds=3)
    return data


def test_the_port_is_held_from_the_moment_it_is_chosen(tiny_data, monkeypatch) -> None:
    """uvicorn is handed the already-listening socket, so no other process can take the port before it binds."""
    seen: list = []
    original = uvicorn.Server.run

    def spy(self, sockets=None):
        seen.append(sockets)
        return original(self, sockets=sockets)

    monkeypatch.setattr(uvicorn.Server, "run", spy)
    with serve(tiny_data) as url:
        assert len(seen) == 1 and seen[0] is not None and len(seen[0]) == 1
        assert seen[0][0].getsockname()[1] == int(url.rsplit(":", 1)[1])


def test_two_servers_started_together_never_share_a_port(tiny_data) -> None:
    """Eight servers started from eight threads at once: eight distinct ports, all answering."""
    urls: list[str] = []
    answers: list[int] = []
    errors: list[BaseException] = []
    started = threading.Barrier(8)
    hold = threading.Event()

    def run() -> None:
        try:
            started.wait(timeout=30)
            with serve(tiny_data) as url:
                urls.append(url)
                with urllib.request.urlopen(url + "/healthz", timeout=30) as response:
                    answers.append(response.status)
                hold.wait(timeout=60)    # keep every server up until all eight have a port
        except BaseException as exc:    # reported below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(8)]
    for t in threads:
        t.start()
    while len(answers) + len(errors) < 8:
        threading.Event().wait(0.1)
    hold.set()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    assert len(set(urls)) == 8
    assert answers == [200] * 8


def test_the_trace_line_is_written_without_a_terminal_reporter(monkeypatch) -> None:
    """An xdist worker has no terminal reporter; the trace goes to the process's own stderr with the worker id."""
    out = io.StringIO()
    monkeypatch.setattr(sys, "__stderr__", out)
    monkeypatch.setenv("PLEXIAC_TEST_TRACE", "1")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    conftest.pytest_runtest_logstart("tests/browser/test_x.py::test_y")
    assert out.getvalue() == "[gw2] start tests/browser/test_x.py::test_y\n"
    monkeypatch.delenv("PLEXIAC_TEST_TRACE")
    conftest.pytest_runtest_logstart("tests/browser/test_x.py::test_z")
    assert "test_z" not in out.getvalue()
