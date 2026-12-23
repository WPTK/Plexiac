"""The gate's checks fed with broken inputs: each one must now fail where it used to pass.

No Docker and no FFmpeg. `docker` is replaced by a recording fake, the in-container sampler by a list of samples, and the
app by a small local server where a real socket is needed. The steps under test are the Gate's own methods.
"""
from __future__ import annotations

import http.server
import json
import shutil
import signal
import socket
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

FUTURE = time.time() + 10_000          # fake samples are "taken" after any moment the code under test picks


def smp(ffn=0, ffprobe=0, app=100, oom=0, ts=None):
    return {"ts": ts if ts is not None else FUTURE, "ffmpeg": [200_000] * (ffn + ffprobe), "ffn": ffn, "app_kb": app, "cur": 1,
            "peak": 2**30, "oom_kill": oom, "pids": 40, "pids_peak": 60}


class FakeSampler:
    """Quacks like gate.Sampler: ignores the time filter, so a sample's own `ts` is the only thing the code can judge."""

    def __init__(self, samples, alive=True, first=None):
        self.samples = samples
        self._alive = alive
        self._first = first             # an event to wait for before a sample is handed out

    def since(self, t):
        return list(self.samples)

    def wait_for(self, pred, after, timeout):
        if self._first is not None:
            assert self._first.wait(10), "the fake app never answered"
        return next((s for s in self.samples if pred(s)), None)

    def alive(self):
        return self._alive

    def stop(self):
        pass


def done(stdout="", rc=0, stderr=""):
    return subprocess.CompletedProcess([], rc, stdout.encode(), stderr.encode())


class FakeDocker:
    def __init__(self, answers=None):
        self.calls = []
        self.answers = answers or {}

    def __call__(self, *args, check=True, timeout=600, input=None):
        self.calls.append(args)
        for key, fn in self.answers.items():
            if key in " ".join(args):
                r = fn(args) if callable(fn) else fn
                if isinstance(r, Exception):
                    raise r
                return r
        if args[0] == "run" and "--cidfile" in args:
            with open(args[args.index("--cidfile") + 1], "w") as f:
                f.write("cid-" + str(len(self.calls)))
        return done()

    def rm_targets(self):
        return [c[-1] for c in self.calls if c[:2] == ("rm", "-f")]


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


def answers_for(g, monkeypatch, *, status=200, headers=None):
    """Every HTTP call the gate makes answers `status`."""
    reply = (status, headers or {}, b"x", 0.1)
    monkeypatch.setattr(g, "post", lambda path, body, **kw: reply)
    monkeypatch.setattr(g, "get", lambda path, **kw: reply)


# ---- G1: the pressure step must show FFmpeg jobs overlapping -----------------------------------------------------------

def test_pressure_fails_when_the_renders_never_overlapped(make_gate, monkeypatch):
    g = make_gate()
    answers_for(g, monkeypatch)
    g.sampler = FakeSampler([smp(ffn=1), smp(ffn=1), smp(ffn=0)])          # one render at a time: all 200, no concurrency
    g.pressure()
    assert g.c["pressure_ran"]["ok"] is False and "at most 1" in g.c["pressure_ran"]["detail"]
    g.sampler = FakeSampler([smp(ffn=1), smp(ffn=2), smp(ffn=1)])
    g.pressure()
    assert g.c["pressure_ran"]["ok"] is True
    g.sampler = FakeSampler([smp(ffn=0, ffprobe=3)])                      # ffprobe processes are not renders
    g.pressure()
    assert g.c["pressure_ran"]["ok"] is False


def test_pressure_needs_a_finished_gif_and_only_200_or_429(make_gate, monkeypatch):
    g = make_gate()
    g.sampler = FakeSampler([smp(ffn=3)])
    answers_for(g, monkeypatch, status=429, headers={"retry-after": "2"})   # polite, but nothing was rendered
    g.pressure()
    assert g.c["pressure_ran"]["ok"] is False and "no GIF" in g.c["pressure_ran"]["detail"]
    answers_for(g, monkeypatch, status=404)                                 # not 200 or 429
    g.pressure()
    assert g.c["pressure_ran"]["ok"] is False


# ---- G3: cancel and SIGTERM must have had a live ffmpeg to act on -------------------------------------------------------

@pytest.fixture
def app_socket(free_port):
    """A listener that never answers (a render in progress). The test can make it answer at once instead."""
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", free_port))
    srv.listen(4)
    conns = []
    state = {"reply": False, "replied": threading.Event(), "conns": conns}

    def serve():
        try:
            while True:
                c, _ = srv.accept()
                conns.append(c)
                if state["reply"]:
                    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                    state["replied"].set()
        except OSError:
            pass
    threading.Thread(target=serve, daemon=True).start()
    yield state
    srv.close()
    for c in conns:
        c.close()


def test_cancel_with_only_ffprobe_alive_proves_nothing(make_gate, app_socket):
    g = make_gate()
    g.sampler = FakeSampler([smp(ffn=0, ffprobe=1)])           # the app's probe step, not the render
    g.step("cancel", g.cancel)
    assert g.c["cancel_had_live_ffmpeg"]["ok"] is False
    assert "ffmpeg_after_cancel" not in g.m                     # not measured, so it fails as not run


def test_cancel_after_the_response_already_arrived_proves_nothing(make_gate, app_socket):
    g = make_gate()
    app_socket["reply"] = True
    g.sampler = FakeSampler([smp(ffn=1)], first=app_socket["replied"])      # the answer is sent before the check
    g.step("cancel", g.cancel)
    assert g.c["cancel_had_live_ffmpeg"]["ok"] is False and "already answered" in g.c["cancel_had_live_ffmpeg"]["detail"]
    assert "ffmpeg_after_cancel" not in g.m


def test_cancel_with_a_live_render_is_measured(make_gate, app_socket):
    g = make_gate()
    g.sampler = FakeSampler([smp(ffn=1)])
    g.step("cancel", g.cancel)
    assert g.c["cancel_had_live_ffmpeg"]["ok"] is True
    assert g.m["ffmpeg_after_cancel"] == 1.0                    # the fake sampler still shows one: the budget would fail


def test_the_cancel_step_asks_for_a_clip_no_earlier_step_made(make_gate, app_socket, monkeypatch):
    """A clip an earlier step already made is answered from the cache: no render starts, so there is nothing to cancel."""
    g = make_gate()
    g.ids["hd_sdr.mkv"] = 4
    g.sampler = FakeSampler([smp(ffn=2)])
    made = []

    def post(path, body, **kw):
        if path == "/api/clip":
            made.append(json.dumps(body, sort_keys=True))
        return 200, {}, b"x", 0.1
    monkeypatch.setattr(g, "post", post)
    monkeypatch.setattr(g, "get", lambda path, **kw: (200, {}, b"x", 0.1))
    for earlier in (g.pressure, g.small_behind_large):          # the two steps that render the same title in bulk
        g.step(earlier.__name__, earlier)
    g.step("cancel", g.cancel)                                  # the cancel step writes to the socket itself
    sent = app_socket["conns"][0].recv(65536)
    asked = json.dumps(json.loads(sent.split(b"\r\n\r\n", 1)[1]), sort_keys=True)
    assert len(made) == 8, "the earlier steps did not ask for their clips, so this test compared nothing"
    assert asked not in made, "an earlier step already made the clip the cancel step asks for"


def shutdown_docker(oom_killed="false", events="oom_kill 0\n"):
    def inspect(args):
        return done(oom_killed if "OOMKilled" in " ".join(args) else "0")
    return FakeDocker({"cat /sys/fs/cgroup/memory.events": done(events), "inspect": inspect, "stop": done()})


def test_sigterm_with_no_ffmpeg_alive_proves_nothing(make_gate, gate, monkeypatch):
    g = make_gate()
    answers_for(g, monkeypatch, status=503, headers={"retry-after": "2"})
    monkeypatch.setattr(gate, "docker", shutdown_docker())
    g.sampler = FakeSampler([smp(ffn=0), smp(ffn=0, ffprobe=1)])
    g.step("shutdown", g.shutdown)
    assert g.c["sigterm_had_live_ffmpeg"]["ok"] is False
    assert "ffmpeg_after_sigterm" not in g.m


def test_sigterm_with_a_live_render_is_measured(make_gate, gate, monkeypatch):
    g = make_gate()
    answers_for(g, monkeypatch, status=503, headers={"retry-after": "2"})
    monkeypatch.setattr(gate, "docker", shutdown_docker())
    g.sampler = FakeSampler([smp(ffn=1)])
    g.step("shutdown", g.shutdown)
    assert g.c["sigterm_had_live_ffmpeg"]["ok"] is True
    assert "ffmpeg_after_sigterm" in g.m and g.m["sigterm_exit_code"] == 0.0


# ---- G2: OOMKilled, the final memory.events and a dead or stale sampler -----------------------------------------------

def test_oom_killed_during_shutdown_is_counted(make_gate, gate, monkeypatch):
    g = make_gate()
    answers_for(g, monkeypatch, status=503, headers={"retry-after": "2"})
    monkeypatch.setattr(gate, "docker", shutdown_docker(oom_killed="true"))
    g.sampler = FakeSampler([smp(ffn=1, oom=0)])               # the sampler never saw the kill
    g.step("shutdown", g.shutdown)
    g.summarise()
    assert g.m["oom_kill"] >= 1


def test_oom_in_the_final_memory_events_is_counted(make_gate, gate, monkeypatch):
    g = make_gate()
    answers_for(g, monkeypatch, status=503, headers={"retry-after": "2"})
    monkeypatch.setattr(gate, "docker", shutdown_docker(events="low 0\noom 1\noom_kill 1\n"))
    g.sampler = FakeSampler([smp(ffn=1, oom=0)])
    g.step("shutdown", g.shutdown)
    g.summarise()
    assert g.m["oom_kill"] == 1.0


def test_unreadable_oom_state_is_not_a_pass(make_gate, gate, monkeypatch):
    g = make_gate()
    answers_for(g, monkeypatch, status=503, headers={"retry-after": "2"})
    monkeypatch.setattr(gate, "docker", shutdown_docker(oom_killed=""))
    g.sampler = FakeSampler([smp(ffn=1)])
    g.step("shutdown", g.shutdown)
    g.summarise()
    assert g.m.get("oom_kill") is None


@pytest.mark.parametrize("sampler", [
    FakeSampler([smp(ffn=1)], alive=False),                       # the exec stream ended early
    FakeSampler([smp(ffn=1, ts=1.0)]),                            # a sample from long before the run ended
    FakeSampler([smp(ffn=1, ts=time.time() - 60), smp(ffn=1, ts=time.time() - 0.2)]),     # a 60 s hole in the middle
], ids=["dead", "stale", "gap"])
def test_a_dead_or_stale_sampler_fails_the_run(make_gate, gate, monkeypatch, sampler):
    g = make_gate()
    answers_for(g, monkeypatch, status=503, headers={"retry-after": "2"})
    monkeypatch.setattr(gate, "docker", shutdown_docker())
    g.sampler = sampler
    g.step("shutdown", g.shutdown)
    assert g.c["sampler_healthy"]["ok"] is False


def test_a_live_sampler_is_healthy(make_gate, gate, monkeypatch):
    g = make_gate()
    answers_for(g, monkeypatch, status=503, headers={"retry-after": "2"})
    monkeypatch.setattr(gate, "docker", shutdown_docker())
    now = time.time()
    g.sampler = FakeSampler([smp(ffn=1, ts=now - 0.1 * i) for i in range(30, 0, -1)])
    g.step("shutdown", g.shutdown)
    assert g.c["sampler_healthy"]["ok"] is True, g.c["sampler_healthy"]


# ---- G4: answers sent during shutdown are not 5xx failures of the run ------------------------------------------------

class Stub(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(503)
        self.send_header("Retry-After", "2")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


def test_a_503_during_shutdown_is_not_counted_as_a_5xx(gate):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        h = gate.Http(srv.server_address[1])
        h.call("GET", "/x", tag="shutdown")
        assert h.five_xx == 0
        h.call("GET", "/x")
        assert h.five_xx == 1                                   # the same answer outside shutdown is a failure
    finally:
        srv.shutdown()


@pytest.mark.parametrize("status,headers,ok", [
    (503, {"retry-after": "2"}, True), (200, {}, True),
    (503, {}, False), (500, {}, False), (502, {"retry-after": "2"}, False),
])
def test_shutdown_answers_are_judged_separately(make_gate, gate, monkeypatch, status, headers, ok):
    g = make_gate()
    answers_for(g, monkeypatch, status=status, headers=headers)
    monkeypatch.setattr(gate, "docker", shutdown_docker())
    g.sampler = FakeSampler([smp(ffn=1)])
    g.step("shutdown", g.shutdown)
    assert g.c["shutdown_answers"]["ok"] is ok


def test_a_dropped_connection_in_shutdown_is_a_failure(make_gate, gate, monkeypatch):
    g = make_gate()

    def boom(path, body, **kw):
        raise ConnectionResetError("gone")
    monkeypatch.setattr(g, "post", boom)
    monkeypatch.setattr(gate, "docker", shutdown_docker())
    g.sampler = FakeSampler([smp(ffn=1)])
    g.step("shutdown", g.shutdown)
    assert g.c["shutdown_answers"]["ok"] is False


# ---- G3a, G4a: the read-only root check and docker diff -----------------------------------------------------------------

RO_MOUNTS = "overlay / overlay ro,relatime,lowerdir=/x 0 0\nproc /proc proc rw,nosuid 0 0\n"
RW_MOUNTS = RO_MOUNTS.replace(" ro,", " rw,")


def fs_docker(*, readonly="true", mounts=RO_MOUNTS, root_write=None, diff=""):
    root_write = root_write or done("", 1, "touch: cannot touch '/usr/gate-write-test': Read-only file system")
    return FakeDocker({"diff": done(diff), "ReadonlyRootfs": done(readonly), "cat /proc/mounts": done(mounts),
                       "--user 0": root_write})


def test_read_only_root_is_proved_by_the_daemon_the_mount_and_a_write_by_root(make_gate, gate, monkeypatch):
    g = make_gate()
    monkeypatch.setattr(gate, "docker", fs_docker())
    g.filesystem()
    assert g.c["read_only_root"]["ok"] is True and g.m["rootfs_stray_writes"] == 0.0
    cmds = [" ".join(c) for c in gate.docker.calls]
    assert any("--user 0" in c and "touch /usr/" in c for c in cmds)       # a path root can write on a normal root filesystem


@pytest.mark.parametrize("kw", [
    {"readonly": "false"},                                                  # the gate lost its own --read-only flag
    {"mounts": RW_MOUNTS},                                                  # the daemon says ro but the mount is rw
    {"root_write": done("wrote\n", 0)},                                     # root could write to /usr
    {"root_write": done("", 1, "touch: cannot touch: Permission denied")},  # refused for another reason: proves nothing
])
def test_read_only_root_fails_when_any_proof_is_missing(make_gate, gate, monkeypatch, kw):
    g = make_gate()
    monkeypatch.setattr(gate, "docker", fs_docker(**kw))
    g.filesystem()
    assert g.c["read_only_root"]["ok"] is False


def test_daemon_entries_present_at_start_are_not_stray_but_new_ones_are(make_gate, gate, monkeypatch):
    g = make_gate()
    g.diff_baseline = ["C /etc", "A /etc/hosts"]
    monkeypatch.setattr(gate, "docker", fs_docker(diff="C /etc\nA /etc/hosts\nA /data/plexiac.db\nA /tmp/x\n"))
    g.filesystem()
    assert g.m["rootfs_stray_writes"] == 0.0
    monkeypatch.setattr(gate, "docker", fs_docker(diff="C /etc\nA /etc/hosts\nA /usr/leak\nC /data\n"))
    g.filesystem()
    assert g.m["rootfs_stray_writes"] == 1.0
    assert g.detail["docker_diff_stray"] == ["A /usr/leak"]


# ---- clips: warm-up must not land on the minute-20 time --------------------------------------------------------------------

def test_minute_one_is_measured_before_minute_twenty_after_a_warm_up(make_gate, gate, monkeypatch):
    scenes = [{"cb": 128 + i, "cr": 128} for i in range(7)]
    g = make_gate(files=[{"name": "long_letterbox.mkv", "scenes": scenes}])
    starts = []

    def post(path, body, **kw):
        if path == "/api/clip" and body["item"] == g.ids["long_letterbox.mkv"]:
            starts.append((body["format"], body["start"]))
        return (200, {}, b"RIFF....WEBPANMFANMF", 0.1)
    monkeypatch.setattr(g, "post", post)
    monkeypatch.setattr(gate, "probe_bytes", lambda *a: {"frames": 10, "duration": 4.0, "codec": "x", "width": 1, "height": 1})
    monkeypatch.setattr(gate, "mean_chroma", lambda *a: (0, 128, 128))
    g.clips()
    for fmt in ("gif", "webp", "mp4"):
        order = [s for f, s in starts if f == fmt]
        assert order[-2:] == [60_000, 1_200_000], order            # minute 1 first, then minute 20
        assert len(order) == 3 and order[0] not in (60_000, 1_200_000)     # a throwaway warm-up came before both


# ---- G5: cleanup by container id, never by name --------------------------------------------------------------------------

def test_a_taken_name_is_refused_and_nothing_is_removed(make_gate, gate, monkeypatch):
    g = make_gate()
    g.cid = None
    fake = FakeDocker({"inspect -f {{.Id}} gate-test": done("someone-elses-id"), "inspect -f {{.Id}} img:t": done("sha256:abc")})
    monkeypatch.setattr(gate, "docker", fake)
    with pytest.raises(RuntimeError, match="already in use"):
        g.run()
    assert fake.rm_targets() == []                              # not by name, not by id: it was never ours
    assert not any(c[0] == "run" and "--name" in c and "gate-test" in c for c in fake.calls)


def free_name_docker(**more):
    """A daemon where the run name is free and the image exists, and a container that dies while starting."""
    answers = {"inspect -f {{.Id}} gate-test": done("", 1), "inspect -f {{.Id}} img:t": done("sha256:abc"),
               "State.Health.Status": done("unhealthy false")}
    answers.update(more)
    return FakeDocker(answers)


def test_the_seed_container_is_removed_by_id_when_the_seed_fails(make_gate, gate, monkeypatch):
    g = make_gate()
    g.cid = None

    def seed_fails(args):
        with open(args[args.index("--cidfile") + 1], "w") as f:
            f.write("seed-cid")                                              # created, then the CLI call timed out
        return RuntimeError("seed timed out")
    fake = free_name_docker(**{"/tmp/gate/seed_library.py": seed_fails})
    monkeypatch.setattr(gate, "docker", fake)
    g.run()
    assert "seed-cid" in fake.rm_targets()
    assert "gate-test" not in fake.rm_targets()


def test_the_run_container_is_removed_by_the_id_it_was_given(make_gate, gate, monkeypatch):
    g = make_gate()
    g.cid = None
    fake = free_name_docker(**{"/tmp/gate/seed_library.py": RuntimeError("stop here"), "--name gate-test": done("run-cid-9")})
    monkeypatch.setattr(gate, "docker", fake)
    g.run()
    assert "run-cid-9" in fake.rm_targets() and "gate-test" not in fake.rm_targets()


def test_sigterm_and_sigint_unwind_through_the_cleanup(gate, monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(gate.Gate, "__init__", lambda self, a: None)

    def run(self):
        seen["sigterm"] = signal.getsignal(signal.SIGTERM)
        seen["sigint"] = signal.getsignal(signal.SIGINT)
        raise RuntimeError("stop")
    monkeypatch.setattr(gate.Gate, "run", run)
    old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    try:
        with pytest.raises(RuntimeError):
            gate.main(["img", "fx", str(tmp_path)])
    finally:
        signal.signal(signal.SIGTERM, old[0])
        signal.signal(signal.SIGINT, old[1])
    for h in seen.values():
        with pytest.raises(SystemExit):                  # SystemExit passes `except Exception`, so `finally` blocks run
            h(signal.SIGTERM, None)


# ---- the small-job step: twelve thumbnails behind two large renders ------------------------------------------------------

def test_small_behind_large_records_the_median_and_prints_it(make_gate, monkeypatch, capsys):
    g = make_gate()
    g.ids["hd_sdr.mkv"] = 4
    g.sampler = FakeSampler([smp(ffn=2)])
    slow = threading.Event()

    def get(path, **kw):
        assert "/api/frame?item=4&" in path and "h=180" in path and "accurate=false" in path
        return 200, {}, b"x", 0.5

    def post(path, body, **kw):
        slow.wait(2)                                            # the renders outlast the thumbnails
        return 200, {}, b"x", 3.0

    monkeypatch.setattr(g, "get", get)
    monkeypatch.setattr(g, "post", post)
    threading.Timer(0.5, slow.set).start()
    g.small_behind_large()
    assert g.m["thumb_wait_behind_4k_median"] == 0.5
    assert g.c["small_behind_large_ran"]["ok"] is True
    err = capsys.readouterr().err
    assert "median 0.50 s over 12 requests" in err and "budget 5 s" in err


def test_small_behind_large_fails_when_the_renders_never_overlapped(make_gate, monkeypatch):
    g = make_gate()
    g.ids["hd_sdr.mkv"] = 4
    g.sampler = FakeSampler([smp(ffn=1)])
    monkeypatch.setattr(g, "get", lambda path, **kw: (200, {}, b"x", 0.1))
    monkeypatch.setattr(g, "post", lambda path, body, **kw: (200, {}, b"x", 1.0))
    with pytest.raises(RuntimeError):
        g.small_behind_large()
    assert g.c["small_behind_large_ran"]["ok"] is False
    assert "thumb_wait_behind_4k_median" not in g.m


def test_small_behind_large_fails_when_some_thumbnails_answered_after_the_renders_ended(make_gate, monkeypatch):
    g = make_gate()
    g.ids["hd_sdr.mkv"] = 4
    g.sampler = FakeSampler([smp(ffn=2)])
    lock = threading.Lock()
    calls = []

    def get(path, **kw):
        with lock:
            calls.append(path)
            late = len(calls) > 7
        if late:
            time.sleep(1.0)                                     # answered once the renders have drained
        return 200, {}, b"x", 0.5

    def post(path, body, **kw):
        time.sleep(0.4)
        return 200, {}, b"x", 3.0

    monkeypatch.setattr(g, "get", get)
    monkeypatch.setattr(g, "post", post)
    g.small_behind_large()
    assert g.c["small_behind_large_ran"]["ok"] is False
    assert "only 7 of 12" in g.c["small_behind_large_ran"]["detail"]


# ---- the image's Vulkan device: the Dolby Vision tone-mapping path must be usable inside the container ----------------------

def _limits_answers(g, monkeypatch, answers):
    """Make the limits endpoint give these `dv5_placebo` values in turn (the last one repeats), and waiting cost nothing."""
    asked = []

    def get(path, **kw):
        assert path == "/api/media/limits"
        asked.append(path)
        value = answers[min(len(asked), len(answers)) - 1]
        return 200, {}, json.dumps({"runner": {"workers": 2}, "dv5_placebo": value}).encode(), 0.01
    monkeypatch.setattr(g, "get", get)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    return asked


def test_the_gate_passes_the_vulkan_check_when_the_self_test_has_passed(make_gate, monkeypatch):
    g = make_gate()
    _limits_answers(g, monkeypatch, [True])
    g.limits()
    assert g.c["vulkan_tone_mapping_usable"]["ok"] is True


def test_the_gate_waits_for_a_self_test_that_is_still_running(make_gate, monkeypatch):
    g = make_gate()
    asked = _limits_answers(g, monkeypatch, [False, False, True])       # the self-test runs in the background at start
    g.limits()
    assert g.c["vulkan_tone_mapping_usable"]["ok"] is True and len(asked) == 3


def test_the_gate_fails_an_image_whose_vulkan_self_test_never_passes(make_gate, gate, monkeypatch):
    g = make_gate()
    monkeypatch.setattr(gate, "VULKAN_WAIT_S", 0.05)
    _limits_answers(g, monkeypatch, [False])
    g.limits()
    assert g.c["vulkan_tone_mapping_usable"]["ok"] is False
    assert "no usable Vulkan device" in g.c["vulkan_tone_mapping_usable"]["detail"]
    assert "vulkan_tone_mapping_usable" in gate.CHECKS              # so a run that never reached the check fails too


# ---- a preview picture at the end of a transport stream ------------------------------------------------------------------

def test_the_tail_check_fails_a_502_and_a_body_that_is_not_a_picture(gate):
    jpg = b"\xff\xd8rest"
    assert gate.tail_pictures_ok([(2954, 200, jpg), (3002, 200, jpg)])[0] is True
    ok, detail = gate.tail_pictures_ok([(2954, 200, jpg), (2984, 502, b"{}")])
    assert ok is False and "t=2984: 502" in detail
    assert gate.tail_pictures_ok([(2984, 200, b"{}")])[0] is False
    assert gate.tail_pictures_ok([])[0] is False                    # a run that asked for nothing is not a pass


def test_the_gate_asks_for_pictures_in_the_last_50_ms_of_the_transport_stream(make_gate, gate, monkeypatch):
    g = make_gate()
    g.ids["interlaced_mpeg2.ts"] = 7
    g.files = {"interlaced_mpeg2.ts": {"duration": 3.003}}
    asked = []

    def get(path, **kw):
        asked.append(path)
        return 200, {}, b"\xff\xd8x", 0.1
    monkeypatch.setattr(g, "get", get)
    g.ts_tail()
    assert g.c["ts_tail_picture"]["ok"] is True
    assert [p.split("&t=")[1].split("&")[0] for p in asked] == ["2954", "2984", "3002"]
    assert all("accurate=false" in p and "item=7" in p for p in asked)
    assert "ts_tail_picture" in gate.CHECKS
