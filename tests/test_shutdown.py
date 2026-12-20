"""A stop signal ends `plexiac serve` quickly and with exit code 0, and does not wait for renders.

Every test starts the real command (`plexiac.cli.main(["serve"])`) in a subprocess on a free loopback port. The
render test adds one route to the app, through the same `_serve` helper the media routes use, that runs a long
real-time FFmpeg job (`-re`), so it needs FFmpeg like the other media tests."""
from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
WINDOWS = sys.platform == "win32"

LAUNCHER = textwrap.dedent('''
    import os, sys
    from pathlib import Path
    from fastapi import Request
    from plexiac import cli
    from plexiac.web import app as appmod, api_media

    original = appmod.create_app

    def create_app(cfg, **kw):
        app = original(cfg, **kw)

        @app.get("/slow/{n}")
        async def slow(request: Request, n: int):
            async def work(cancel):
                ctx = request.app.state.media
                with ctx.scratch() as folder:
                    (folder / "partial.bin").write_bytes(b"x")
                    with open(os.environ["PIDS_FILE"], "a") as f:
                        f.write(str(folder) + "\\n")
                    await ctx.runner.run(
                        ["-re", "-f", "lavfi", "-i", f"testsrc2=size=64x64:rate=25", "-t", "60", "-f", "null", "-"],
                        weight_mb=10, timeout_s=120, cancel=cancel, key=f"slow-{n}", on_start=lambda p: open(os.environ["PIDS_FILE"], "a").write(f"pid {p}\\n"))
                from fastapi.responses import JSONResponse
                return JSONResponse({"done": True})
            return await api_media._serve(request, work)

        return app

    appmod.create_app = create_app
    sys.exit(cli.main(["serve"]))
''')


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, tmp_path: Path, launcher: str | None = None):
        self.port = free_port()
        self.data = tmp_path / "data"
        self.data.mkdir(exist_ok=True)
        self.pids_file = tmp_path / "pids.txt"
        self.pids_file.write_text("")
        self.log_path = tmp_path / "server.log"
        env = {**os.environ, "PYTHONPATH": str(SRC), "PLEXIAC_DATA_DIR": str(self.data), "PLEXIAC_HOST": "127.0.0.1",
               "PLEXIAC_PORT": str(self.port), "PIDS_FILE": str(self.pids_file), "PYTHONUNBUFFERED": "1"}
        if launcher:
            script = tmp_path / "launch.py"
            script.write_text(launcher)
            argv = [sys.executable, str(script)]
        else:
            argv = [sys.executable, "-c", "import sys; from plexiac import cli; sys.exit(cli.main(['serve']))"]
        self.log = self.log_path.open("wb")
        self.proc = subprocess.Popen(argv, env=env, stdout=self.log, stderr=subprocess.STDOUT,
                                     creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def wait_ready(self, timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            assert self.proc.poll() is None, "the server exited early:\n" + self.text()
            try:
                with urllib.request.urlopen(self.url("/healthz"), timeout=1) as r:
                    if r.status == 200:
                        return
            except OSError:
                time.sleep(0.1)
        raise AssertionError("the server did not become ready:\n" + self.text())

    def stop(self) -> float:
        """Send the platform's stop signal; returns the seconds until the process exited."""
        started = time.monotonic()
        self.proc.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM)
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            raise AssertionError("the server did not stop in 20 s:\n" + self.text()) from None
        return time.monotonic() - started

    def text(self) -> str:
        self.log.flush()
        return self.log_path.read_text(errors="replace")

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        self.log.close()


@pytest.fixture
def server(tmp_path):
    made: list[Server] = []

    def start(launcher: str | None = None) -> Server:
        s = Server(tmp_path, launcher)
        made.append(s)
        return s
    yield start
    for s in made:
        s.close()


def test_stop_signal_exits_zero_after_a_clean_shutdown(server):
    s = server()
    s.wait_ready()
    seconds = s.stop()
    assert s.proc.returncode == 0, s.text()
    assert "shutdown complete" in s.text().lower()
    assert seconds < 5


def alive(pid: int) -> bool:
    if WINDOWS:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.ffmpeg
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
def test_stop_cancels_running_renders_and_answers_waiters(server, tmp_path):
    s = server(LAUNCHER)
    s.wait_ready()
    results: dict[int, object] = {}

    def call(n: int) -> None:
        try:
            with urllib.request.urlopen(s.url(f"/slow/{n}"), timeout=30) as r:
                results[n] = r.status
        except urllib.error.HTTPError as e:
            results[n] = (e.code, e.headers.get("Retry-After"))
        except OSError as e:           # a closed connection is an acceptable answer too
            results[n] = type(e).__name__

    threads = [threading.Thread(target=call, args=(n,)) for n in (1, 2)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 15
    while s.pids_file.read_text().count("pid ") < 2:
        assert time.monotonic() < deadline, "the renders did not start:\n" + s.text()
        time.sleep(0.05)
    seconds = s.stop()
    for t in threads:
        t.join(timeout=10)
    assert s.proc.returncode == 0, s.text()
    assert seconds < (12 if WINDOWS else 2.5), f"stop took {seconds:.1f} s:\n" + s.text()
    lines = s.pids_file.read_text().splitlines()
    assert not [p for p in lines if p.startswith("pid ") and alive(int(p.split()[1]))], "an FFmpeg process is left"
    assert not [p for p in lines if not p.startswith("pid ") and Path(p).exists()], "a scratch folder is left"
    assert set(results) == {1, 2}
    for answer in results.values():
        # On Windows the break event also reaches the FFmpeg children (same process group), which then fail by themselves.
        assert isinstance(answer, str) or answer[0] in ((503, 502) if WINDOWS else (503,)), results
    assert (s.data / "tmp").is_dir() and not list((s.data / "tmp").iterdir())
