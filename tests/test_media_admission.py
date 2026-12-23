"""Memory-weighted admission, through `Runner.run`, with a fake process that has a stated weight (no FFmpeg needed)."""
from __future__ import annotations

import asyncio
import contextlib
import random

import pytest

from plexiac.media import admission
from plexiac.media import runner as runner_module
from plexiac.media.runner import Busy, Cancelled, FFmpegError, Runner
from plexiac.models import MediaFacts


class Fleet:
    """Stands in for `asyncio.create_subprocess_exec`. A job names its weight in its input (`wNNN`); the fleet keeps
    the sum of the weights of the processes alive at each instant and the order they started in."""

    def __init__(self) -> None:
        self.live = 0
        self.live_peak = 0
        self.large_live = 0
        self.large_peak = 0          # the most the jobs above the small-job size weighed together
        self.count = 0
        self.count_peak = 0
        self.started: list[str] = []
        self.release: dict[str, asyncio.Event] = {}
        self.fail: set[str] = set()
        self.hold_s = 0.01

    def event(self, tag: str) -> asyncio.Event:
        return self.release.setdefault(tag, asyncio.Event())

    async def __call__(self, *cmd: str, **kwargs):
        tag = cmd[cmd.index("-i") + 1] if "-i" in cmd else cmd[-1]
        return _Proc(self, tag, int(tag.split("-")[0][1:]))


class _Proc:
    pid = 4242

    def __init__(self, fleet: Fleet, tag: str, weight: int) -> None:
        self.fleet, self.tag, self.weight = fleet, tag, weight
        self.returncode: int | None = None
        self._done = asyncio.Event()
        fleet.started.append(tag)
        fleet.live += weight
        fleet.count += 1
        fleet.live_peak = max(fleet.live_peak, fleet.live)
        fleet.large_live = fleet.large_live + (weight if weight > admission.SMALL_JOB_MB else 0)
        fleet.large_peak = max(fleet.large_peak, fleet.large_live)
        fleet.count_peak = max(fleet.count_peak, fleet.count)
        self._alive = True

    def _end(self, code: int) -> None:
        if self._alive:
            self._alive = False
            self.fleet.live -= self.weight
            self.fleet.large_live -= self.weight if self.weight > admission.SMALL_JOB_MB else 0
            self.fleet.count -= 1
        if self.returncode is None:
            self.returncode = code
        self._done.set()

    async def communicate(self):
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.fleet.event(self.tag).wait(), 5)
        if self.returncode is None:
            self._end(1 if self.tag in self.fleet.fail else 0)
        return b"", b"boom"

    def terminate(self) -> None:
        self._end(-15)
        self.fleet.event(self.tag).set()

    def kill(self) -> None:
        self.terminate()

    async def wait(self) -> int:
        await self._done.wait()
        return self.returncode or 0


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> Fleet:
    f = Fleet()
    monkeypatch.setattr(runner_module.asyncio, "create_subprocess_exec", f)
    monkeypatch.setattr(runner_module, "_lower_priority", lambda pid: None)
    return f


def job(runner: Runner, weight: int, tag: str, **kw):
    return asyncio.ensure_future(runner.run(["-i", f"w{weight}-{tag}"], weight_mb=weight, timeout_s=kw.pop("timeout_s", 20),
                                            low_priority=False, **kw))


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def free(fleet: Fleet, *tags: str) -> None:
    for tag in tags:
        fleet.event(tag).set()


async def test_budget_is_never_exceeded_under_random_arrivals(fleet: Fleet) -> None:
    rng = random.Random(53)
    for round_ in range(6):
        runner = Runner(workers=4, queue_limit=200, budget_mb=1000)
        weights = [rng.choice([60, 120, 250, 400, 600, 900]) for _ in range(40)]
        tasks = []
        for i, w in enumerate(weights):
            tasks.append(job(runner, w, f"{round_}x{i}"))
            await asyncio.sleep(rng.random() * 0.002)
            if rng.random() < 0.5:
                free(fleet, *rng.sample(fleet.started, k=min(len(fleet.started), 2)))
        free(fleet, *(f"w{w}-{round_}x{i}" for i, w in enumerate(weights)))
        await asyncio.gather(*tasks)
        assert fleet.live_peak <= 1000 + admission.SMALL_JOB_MB      # the small-job reserve, only small jobs use it
        assert fleet.large_peak <= 1000                              # large jobs alone never pass the budget
        assert fleet.count_peak <= 4
        assert runner.admission.used_mb == 0 and runner.admission.running == 0
        fleet.live_peak = fleet.large_peak = fleet.count_peak = 0
        fleet.started.clear()


async def test_three_small_jobs_run_together(fleet: Fleet) -> None:
    runner = Runner(workers=3, budget_mb=1000)
    tasks = [job(runner, 214, str(i)) for i in range(3)]
    await settle()
    assert fleet.count == 3
    free(fleet, *(f"w214-{i}" for i in range(3)))
    await asyncio.gather(*tasks)


async def test_big_jobs_do_not_run_together(fleet: Fleet) -> None:
    runner = Runner(workers=3, budget_mb=1000)
    tasks = [job(runner, 540, f"a{i}") for i in range(3)]
    await settle()
    assert fleet.count == 1 and runner.stats()["waiting"] == 2
    for i in range(3):
        free(fleet, f"w540-a{i}")
    await asyncio.gather(*tasks)
    assert fleet.live_peak == 540


async def test_process_cap_still_bounds_parallelism(fleet: Fleet) -> None:
    runner = Runner(workers=2, budget_mb=1000)
    tasks = [job(runner, 10, str(i)) for i in range(5)]
    await settle()
    assert fleet.count == 2
    for i in range(5):
        free(fleet, f"w10-{i}")
    await asyncio.gather(*tasks)


async def test_oversize_job_runs_alone_and_is_not_rejected(fleet: Fleet) -> None:
    runner = Runner(workers=3, budget_mb=1000)
    small = job(runner, 100, "s")
    await settle()
    big = job(runner, 5000, "big")
    await settle()
    assert fleet.started == ["w100-s"]                    # waits for the small one to finish
    free(fleet, "w100-s")
    await settle()
    assert fleet.started == ["w100-s", "w5000-big"]
    late = job(runner, 100, "late")                       # arrives while it runs: even a small job waits
    await settle()
    assert fleet.count == 1 and fleet.live == 5000
    free(fleet, "w5000-big")
    await settle()
    free(fleet, "w100-late")
    await asyncio.gather(small, big, late)
    assert fleet.live_peak == 5000 and runner.admission.used_mb == 0


async def test_fifo_among_equals(fleet: Fleet) -> None:
    runner = Runner(workers=1, budget_mb=1000)
    tasks = [job(runner, 100, str(i)) for i in range(6)]
    for i in range(6):
        free(fleet, f"w100-{i}")
    await asyncio.gather(*tasks)
    assert fleet.started == [f"w100-{i}" for i in range(6)]


async def test_a_large_waiting_job_is_not_starved_by_small_ones(fleet: Fleet) -> None:
    runner = Runner(workers=8, budget_mb=1000)
    holder = job(runner, 600, "hold")
    await settle()
    big = job(runner, 700, "big")                        # does not fit beside the holder
    smalls = [job(runner, 100, f"s{i}") for i in range(12)]
    await settle()
    # three small jobs may pass the big one (that is the rule), then nothing may
    passed = [t for t in fleet.started if t.startswith("w100")]
    assert len(passed) == admission.MAX_PASSES
    for tag in [t for t in fleet.started if t != "w600-hold"]:
        free(fleet, tag)
    await settle()
    assert "w700-big" not in fleet.started               # the holder still runs: 600 + 700 > 1000
    free(fleet, "w600-hold")
    await settle()
    assert fleet.started.index("w700-big") == admission.MAX_PASSES + 1       # next in line, ahead of the other nine
    for tag in [f"w100-s{i}" for i in range(12)] + ["w700-big"]:
        free(fleet, tag)
    await asyncio.gather(holder, big, *smalls)


async def test_cancel_while_waiting_returns_nothing_it_never_held(fleet: Fleet) -> None:
    runner = Runner(workers=1, budget_mb=1000)
    first = job(runner, 800, "a")
    await settle()
    cancel = asyncio.Event()
    waiting = job(runner, 500, "b", cancel=cancel)
    await settle()
    assert runner.admission.used_mb == 800 and runner.admission.waiting() == 1
    cancel.set()
    with pytest.raises(Cancelled):
        await waiting
    assert runner.admission.used_mb == 800 and runner.admission.waiting() == 0
    free(fleet, "w800-a")
    await first
    assert runner.admission.used_mb == 0


@pytest.mark.parametrize("step", range(12))
async def test_cancel_at_each_await_returns_the_budget_exactly(fleet: Fleet, step: int) -> None:
    """Cancel the caller's task after `step` event-loop turns: whatever point it reached, nothing stays held."""
    runner = Runner(workers=1, budget_mb=1000)
    blocker = job(runner, 700, "blocker")
    await settle()
    victim = job(runner, 600, "victim")
    for _ in range(step):
        await asyncio.sleep(0)
    victim.cancel()
    free(fleet, "w700-blocker", "w600-victim")
    await asyncio.gather(blocker, victim, return_exceptions=True)
    await settle()
    assert runner.admission.used_mb == 0 and runner.admission.running == 0
    assert runner.admission.waiting() == 0 and fleet.live == 0


async def test_cancel_while_running_returns_the_budget(fleet: Fleet) -> None:
    runner = Runner(workers=2, budget_mb=1000)
    cancel = asyncio.Event()
    running = job(runner, 400, "r", cancel=cancel)
    await settle()
    assert runner.admission.used_mb == 400
    cancel.set()
    with pytest.raises(Cancelled):
        await running
    assert runner.admission.used_mb == 0 and fleet.live == 0


async def test_failure_returns_the_budget(fleet: Fleet) -> None:
    runner = Runner(workers=2, budget_mb=1000)
    fleet.fail.add("w400-f")
    failing = job(runner, 400, "f")
    free(fleet, "w400-f")
    with pytest.raises(FFmpegError):
        await failing
    assert runner.admission.used_mb == 0 and runner.admission.running == 0
    assert runner.stats()["failed"] == 1


async def test_timeout_returns_the_budget(fleet: Fleet) -> None:
    runner = Runner(workers=2, budget_mb=1000)
    slow = job(runner, 400, "t", timeout_s=0.05)
    with pytest.raises(FFmpegError, match="timed out"):
        await slow
    assert runner.admission.used_mb == 0 and runner.admission.running == 0 and fleet.live == 0


async def test_a_waiter_that_gives_up_lets_the_next_one_in(fleet: Fleet) -> None:
    runner = Runner(workers=3, budget_mb=1000)
    holder = job(runner, 600, "h")
    await settle()
    cancel = asyncio.Event()
    head = job(runner, 700, "head", cancel=cancel)       # cannot fit beside the holder
    behind = job(runner, 500, "behind")                  # could not pass: three passes are not used up, but it does not fit either
    await settle()
    assert fleet.started == ["w600-h"]
    cancel.set()
    with pytest.raises(Cancelled):
        await head
    await settle()
    assert fleet.started == ["w600-h"]                   # 600 + 500 > 1000: still waits, and now it is the head
    free(fleet, "w600-h")
    await settle()
    assert "w500-behind" in fleet.started
    free(fleet, "w500-behind")
    await asyncio.gather(holder, behind)


async def test_busy_still_counts_waiting_jobs(fleet: Fleet) -> None:
    runner = Runner(workers=1, queue_limit=1, budget_mb=1000)
    a, b = job(runner, 900, "a"), job(runner, 900, "b")
    await settle()
    with pytest.raises(Busy):
        await runner.run(["-i", "w900-c"], weight_mb=900, timeout_s=5)
    free(fleet, "w900-a", "w900-b")
    await asyncio.gather(a, b)


# --- the estimator: measured peaks (MB, FFmpeg 7.1 in the shipped image, synthetic sources) are lower bounds --------

MEASURED = [   # class, kind, decoder threads, measured peak resident MB
    ("480p", "still", 4, 69), ("480p", "clip", 4, 84),
    ("1080pSDR", "still", 4, 116), ("1080pSDR", "clip", 4, 131),
    ("1080pHDR", "still", 4, 220), ("1080pHDR", "clip", 4, 195),
    ("2160pSDR", "still", 4, 280), ("2160pSDR", "clip", 4, 315),
    ("2160pSDR", "still", 2, 210), ("2160pSDR", "clip", 2, 233),
    ("2160pHDR", "still", 4, 476), ("2160pHDR", "clip", 4, 449),
    ("2160pHDR", "still", 2, 339), ("2160pHDR", "clip", 2, 329),
    ("2160pHDR", "still", 1, 307), ("2160pHDR", "clip", 1, 291),
    ("2160pSDR", "still", 1, 185), ("2160pSDR", "clip", 1, 196),
    ("2160pSDR", "clip", 4, 537), ("2160pSDR", "clip", 2, 416),     # a real 2160p file, longest GIF (private run)
    ("2160pHDR", "clip", 4, 322), ("2160pHDR", "clip", 2, 227),     # a real Dolby Vision 2160p file
]
CLASSES = {"480p": (854, 480, "SDR", "h264"), "1080pSDR": (1920, 1080, "SDR", "h264"),
           "1080pHDR": (1920, 1080, "HDR10", "hevc"), "2160pSDR": (3840, 2160, "SDR", "hevc"),
           "2160pHDR": (3840, 2160, "HDR10", "hevc")}


def facts_of(name: str, interlaced: bool = False) -> MediaFacts:
    w, h, hdr, codec = CLASSES[name]
    return MediaFacts("m.mkv", 60_000, w, h, 24.0, codec, interlaced, 1.0, hdr, "fp")


@pytest.mark.parametrize(("name", "kind", "threads", "measured"), MEASURED)
def test_estimate_is_never_below_the_measurement(name: str, kind: str, threads: int, measured: int) -> None:
    got = admission.estimate_mb(facts_of(name), kind=kind, threads=threads)
    assert measured < got <= 2.5 * measured


def test_estimate_grows_with_size_depth_threads_and_work() -> None:
    def est(n: str, kind: str = "still", t: int = 4) -> int:
        return admission.estimate_mb(facts_of(n), kind=kind, threads=t)

    assert est("480p") < est("1080pSDR") < est("2160pSDR") < est("2160pHDR")
    assert est("1080pSDR") < est("1080pHDR")
    assert est("2160pHDR", t=1) < est("2160pHDR", t=2) < est("2160pHDR", t=4)
    assert est("1080pSDR") < est("1080pSDR", "clip")
    assert admission.estimate_mb(facts_of("1080pSDR", True), kind="still", threads=4) > est("1080pSDR")


def test_large_frames_get_fewer_decoder_threads_and_1080p_keeps_its_four() -> None:
    assert admission.decoder_threads(facts_of("2160pHDR"), 4) == 2
    assert admission.decoder_threads(facts_of("2160pHDR"), 1) == 1
    assert admission.decoder_threads(facts_of("1080pHDR"), 4) == 4


def test_three_1080p_jobs_and_two_2160p_jobs_fit_the_default_budget() -> None:
    est = admission.estimate_mb
    assert 3 * est(facts_of("1080pHDR"), kind="clip", threads=4) <= admission.DEFAULT_BUDGET_MB
    assert 2 * est(facts_of("2160pHDR"), kind="clip", threads=2) <= admission.DEFAULT_BUDGET_MB
    assert 3 * est(facts_of("2160pHDR"), kind="clip", threads=2) > admission.DEFAULT_BUDGET_MB


# --- small jobs (issue 58): a reserve above the budget, never taken from large jobs ---------------------------------------

LARGE = 527      # a 2160p HDR GIF pass at two decoder threads
SMALL = 170      # a 1080p H.264 still


async def test_large_jobs_alone_never_pass_the_budget(fleet: Fleet) -> None:
    runner = Runner(workers=4, budget_mb=admission.DEFAULT_BUDGET_MB)
    tasks = [job(runner, w, f"{i}") for i, w in enumerate([527, 527, 527, 400, 300, 527])]
    await settle()
    assert fleet.started == ["w527-0", "w527-1"]                  # a third large job waits, as before the reserve
    for tag in list(fleet.started):
        free(fleet, tag)
    for _ in range(8):
        await settle()
        free(fleet, *fleet.started)
    await asyncio.gather(*tasks)
    assert fleet.large_peak <= admission.DEFAULT_BUDGET_MB


async def test_small_jobs_pass_two_large_ones(fleet: Fleet) -> None:
    """Twelve 1080p thumbnails behind two 2160p HDR GIF renders: they start while both renders still run."""
    runner = Runner(workers=3, budget_mb=admission.DEFAULT_BUDGET_MB)
    large = [job(runner, LARGE, f"g{i}") for i in range(2)]
    await settle()
    assert fleet.started == [f"w{LARGE}-g0", f"w{LARGE}-g1"]
    smalls = [job(runner, SMALL, f"t{i}") for i in range(12)]
    await settle()
    assert fleet.started[2:] == [f"w{SMALL}-t0"]              # the third slot is free, so one at a time
    for i in range(12):
        free(fleet, f"w{SMALL}-t{i}")
        await settle()
    assert fleet.started[2:] == [f"w{SMALL}-t{i}" for i in range(12)]       # first come, first served
    assert fleet.live == 2 * LARGE                                       # both renders ran throughout
    free(fleet, *(f"w{LARGE}-g{i}" for i in range(2)))
    await asyncio.gather(*large, *smalls)


async def test_a_small_job_never_takes_room_from_a_large_one(fleet: Fleet) -> None:
    runner = Runner(workers=3, budget_mb=admission.DEFAULT_BUDGET_MB)
    a, b = job(runner, LARGE, "a"), job(runner, SMALL, "s")
    await settle()
    c = job(runner, LARGE, "c")                        # 527 + 170 + 527 > 1100: a large job sees the budget only
    await settle()
    assert "w527-c" not in fleet.started
    free(fleet, "w170-s")
    await settle()
    assert "w527-c" in fleet.started                   # 527 + 527 <= 1100
    free(fleet, "w527-a", "w527-c")
    await asyncio.gather(a, b, c)


def test_small_job_threshold_covers_1080p_h264_and_excludes_2160p() -> None:
    est = admission.estimate_mb
    for kind in ("still", "crop", "clip"):
        assert est(facts_of("480p"), kind=kind, threads=4) <= admission.SMALL_JOB_MB
        assert est(facts_of("1080pSDR"), kind=kind, threads=4) <= admission.SMALL_JOB_MB
    assert admission.PROBE_MB <= admission.SMALL_JOB_MB
    assert est(facts_of("2160pSDR"), kind="still", threads=2) > admission.SMALL_JOB_MB
    assert est(facts_of("2160pHDR"), kind="crop", threads=2) > admission.SMALL_JOB_MB
    assert est(facts_of("1080pHDR"), kind="still", threads=4) > admission.SMALL_JOB_MB       # known limit of the reserve


def _gate_limit_mib() -> float:
    """The FFmpeg resident-memory limit the container gate enforces (scripts are not a package: load by path)."""
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "scripts" / "container_gate.py"
    spec = importlib.util.spec_from_file_location("container_gate_for_limits", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return next(b["limit"] for b in mod.BUDGETS if b["name"] == "ffmpeg_rss_sum_max")


def test_worst_admitted_combination_stays_under_the_gate_limit() -> None:
    """Every job class the app can start and every set of at most three the rule admits (in any arrival order): the
    largest total estimate fits the budget plus the reserve, and the largest total of MEASURED peaks (the table above,
    at the thread counts the app uses) stays under the limit the container gate enforces."""
    import itertools
    kinds = ("still", "crop", "clip")
    est: dict[tuple[str, str], int] = {}
    meas: dict[tuple[str, str], int] = {("probe", "probe"): admission.PROBE_MB}
    est[("probe", "probe")] = admission.PROBE_MB
    for n in CLASSES:
        threads = admission.decoder_threads(facts_of(n), 4)
        for k in kinds:
            est[(n, k)] = admission.estimate_mb(facts_of(n), kind=k, threads=threads)
            seen = [m for name, kind, t, m in MEASURED if name == n and (kind == k or (k == "crop" and kind == "still")) and t == threads]
            assert seen, (n, k)
            meas[(n, k)] = max(seen)
    placebo = ("2160pDV5", "still")        # the libplacebo chain on 2160p: measured 892 (598 + 294 decoded frames)
    est[placebo] = admission.estimate_mb(facts_of("2160pHDR"), kind="still", threads=2, placebo=True)
    meas[placebo] = 598 + 294
    budget, small = admission.DEFAULT_BUDGET_MB, admission.SMALL_JOB_MB
    worst_est = worst_meas = 0
    for count in (1, 2, 3):
        for combo in itertools.combinations_with_replacement(list(est), count):
            for order in set(itertools.permutations(combo)):
                used, whole = 0, False             # `whole`: a job holds the whole budget, so the reserve is off
                for key in order:
                    w = est[key]
                    if used + w > budget + (small if w <= small and not whole else 0):
                        break
                    used += w
                    whole = whole or w >= budget
                else:
                    worst_est = max(worst_est, used)
                    worst_meas = max(worst_meas, sum(meas[k] for k in order))
    assert worst_est <= budget + small
    assert worst_meas <= 0.95 * _gate_limit_mib(), (worst_meas, worst_est)


def test_a_placebo_render_is_estimated_from_the_measured_vulkan_peak() -> None:
    """One 2160p frame through the software Vulkan chain peaked near 600 MB (decode not included, start-up
    included). Decoder frames come on top: estimate = (BASE 90 + decoded frames of the 2160p 10-bit class at 2
    threads, 294 + the Vulkan term 510) * SAFETY 1.2 = 1074 MB, which is raised to the whole budget: a 2160p placebo
    job runs alone, because beside the 200 MB small-job reserve its real peak (892 + one small job of at most 167 =
    1059 MB) is over the 1024 MiB the container gate allows for all FFmpeg processes together."""
    f = facts_of("2160pHDR")
    with_placebo = admission.estimate_mb(f, kind="still", threads=2, placebo=True)
    without = admission.estimate_mb(f, kind="still", threads=2)
    assert with_placebo == admission.DEFAULT_BUDGET_MB      # (90 + 294 + 510) * 1.2 = 1074, raised: runs alone
    assert with_placebo > without
    measured_peak_mb, decode_mb = 598, 294
    assert with_placebo >= (measured_peak_mb + decode_mb) * 1.2 * 0.95
    assert measured_peak_mb + decode_mb <= 0.95 * _gate_limit_mib()      # alone, under the gate's limit


def test_a_small_placebo_render_is_estimated_from_its_own_size() -> None:
    """The Vulkan peak follows the frame size: a 1080p frame measured 196 MB, 2160p 598. A 1080p Dolby Vision job is
    not held to the 2160p figure, so it can run beside other jobs; it stays above its measurement plus decode."""
    f = MediaFacts("m.mkv", 60_000, 1920, 1080, 24.0, "hevc", False, 1.0, "DV5", "fp")
    got = admission.estimate_mb(f, kind="still", threads=4, placebo=True)
    decode_mb = admission.frame_mb(1920, 1080, True) * (admission.POOL_FRAMES + admission.FRAMES_PER_THREAD * 4)
    assert got >= (196 + decode_mb) * 1.2
    assert got < admission.DEFAULT_BUDGET_MB / 2


def test_placebo_changes_nothing_for_a_crop_or_for_other_estimates() -> None:
    f = facts_of("2160pHDR")
    assert admission.estimate_mb(f, kind="crop", threads=2, placebo=True) == admission.estimate_mb(f, kind="crop", threads=2)


def test_estimate_grows_with_caption_layers():
    f = facts_of("1080pSDR")
    base = admission.estimate_mb(f, kind="clip", threads=4)
    assert admission.estimate_mb(f, kind="clip", threads=4, layers=0) == base
    assert admission.estimate_mb(f, kind="still", threads=4, layers=12, layer_pixels=720 * 1280) \
        == admission.estimate_mb(f, kind="still", threads=4)


@pytest.mark.parametrize(("width", "height", "measured_mb"), [(720, 1280, 116), (720, 406, 39)])
def test_the_layer_term_covers_what_twelve_layers_were_measured_to_take(width, height, measured_mb):
    """Peak committed memory of a real FFmpeg with 12 timed layers less that with none, largest of GIF, WebP and MP4."""
    f = facts_of("1080pSDR")
    added = admission.estimate_mb(f, kind="clip", threads=4, layers=12, layer_pixels=width * height) \
        - admission.estimate_mb(f, kind="clip", threads=4)
    assert added >= measured_mb


# MP4 (x264) holds frames at the output size: source size, output size, decoder threads, measured peak resident MB
# (FFmpeg 7.1 in the shipped image, synthetic sources)
MP4_MEASURED = [
    ((854, 480), (720, 404), 4, 162), ((854, 480), (720, 404), 2, 149),
    ((720, 1280), (480, 854), 4, 202), ((720, 1280), (720, 1280), 4, 349), ((720, 1280), (720, 1280), 2, 322),
    ((1920, 1080), (480, 270), 4, 163), ((1920, 1080), (720, 406), 4, 204), ((1920, 1080), (720, 406), 2, 181),
    ((1080, 1920), (360, 640), 4, 190), ((1080, 1920), (480, 854), 4, 234), ((1080, 1920), (480, 854), 2, 209),
    ((1080, 1920), (720, 1280), 4, 388), ((1080, 1920), (720, 1280), 2, 349),
    ((1080, 1920), (720, 1280), 8, 418), ((1080, 1920), (720, 1280), 16, 477),      # x264 held at 4 threads
    ((720, 1280), (720, 1280), 16, 399),
]


@pytest.mark.parametrize(("source", "out", "threads", "measured"), MP4_MEASURED)
def test_the_mp4_estimate_covers_what_the_output_size_takes(source, out, threads, measured):
    f = MediaFacts("m.mkv", 60_000, *source, 24.0, "h264", False, 1.0, "SDR", "fp")
    got = admission.estimate_mb(f, kind="clip", threads=threads, mp4_pixels=out[0] * out[1])
    assert measured < got <= 2.5 * measured
