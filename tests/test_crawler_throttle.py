from __future__ import annotations

import random

import httpx
import pytest

from plexiac import settings
from plexiac.crawler.throttle import ORDER, PACES, Decision, Smoother, decide, read_pressure
from plexiac.plex.client import PlexClient, parse_host_cpu


def play(transcode=False, state="playing"):
    return {"rating_key": "1", "state": state, "transcode": transcode,
            "video_decision": "transcode" if transcode else "directplay"}


# (pace, streams, transcode, load) -> (action, why)
TABLE = [
    ("gentle", 0, False, None, "full", ""), ("gentle", 0, False, 49, "full", ""), ("gentle", 0, False, 50, "slowed", "machine"),
    ("gentle", 0, False, 70, "slowest", "machine"), ("gentle", 1, False, 0, "slowed", "plex"),
    ("gentle", 1, True, 0, "slowest", "plex"), ("gentle", 2, False, 0, "slowest", "plex"),
    ("normal", 0, False, 69, "full", ""), ("normal", 0, False, 70, "slowed", "machine"),
    ("normal", 0, False, 85, "slowest", "machine"), ("normal", 1, False, 0, "slowed", "plex"),
    ("normal", 2, False, 0, "slowed", "plex"), ("normal", 3, False, 0, "slowest", "plex"),
    ("normal", 1, True, 0, "slowest", "plex"),
    ("fast", 0, False, 84, "full", ""), ("fast", 2, False, 0, "full", ""), ("fast", 3, False, 0, "slowed", "plex"),
    ("fast", 1, True, 0, "slowed", "plex"), ("fast", 4, False, 0, "slowed", "plex"), ("fast", 5, False, 0, "slowest", "plex"),
    ("fast", 0, False, 85, "slowed", "machine"), ("fast", 0, False, 95, "slowest", "machine"),
    ("fast", 1, True, 95, "slowest", "machine"),
]


@pytest.mark.parametrize(("pace", "streams", "transcode", "load", "action", "why"), TABLE)
def test_decide_per_pace(pace, streams, transcode, load, action, why):
    sessions = [play(transcode=(transcode and i == 0)) for i in range(streams)]
    d = decide(sessions, load, pace)
    assert (d.action, d.why) == (action, why)


def test_paused_streams_do_not_count():
    assert decide([play(state="paused")] * 5, None, "gentle").action == "full"


def test_numbers_come_from_the_table():
    for name, row in PACES.items():
        for i, action in enumerate(("full", "slowed", "slowest")):
            d = Decision.of(name, action, "plex")
            assert (d.files, d.readrate) == (row.files[i], row.readrate[i])
    assert Decision.of("normal", "full").readrate is None


def test_unreadable_playback_slows_but_never_stops():
    d = decide([], None, "normal", blind=True)
    assert (d.action, d.why) == ("slowed", "blind") and d.files == 1


def test_never_a_pause_and_slowest_still_reads_one_file():
    rng = random.Random(86)
    for _ in range(4000):
        pace = rng.choice(list(PACES))
        sessions = [play(transcode=rng.random() < 0.3, state=rng.choice(["playing", "paused", "buffering"]))
                    for _ in range(rng.randint(0, 9))]
        load = rng.choice([None, rng.uniform(0, 100), 0, 100])
        d = decide(sessions, load, pace, blind=rng.random() < 0.2)
        assert d.action in ("full", "slowed", "slowest") and d.api is True
        row = PACES[pace]
        i = ORDER[d.action]
        assert (d.files, d.readrate) == (row.files[i], row.readrate[i])      # the table, not a stray number
        assert d.files >= 1 and (d.action == "full" or d.readrate)
        if d.action == "slowest":
            assert d.files == 1


def test_step_down_applies_at_once():
    m = Smoother()
    assert m.settle(decide([], None, "normal")) == ("full", "")
    assert m.settle(decide([play()], None, "normal")) == ("slowed", "plex")
    assert m.settle(decide([play()] * 3, None, "normal")) == ("slowest", "plex")


def test_step_up_needs_three_polls_in_a_row():
    m = Smoother()
    m.settle(decide([play()] * 3, None, "normal"))
    free = decide([], None, "normal")
    assert m.settle(free)[0] == "slowest" and m.settle(free)[0] == "slowest"
    assert m.settle(free)[0] == "full"


def test_a_slower_poll_resets_the_step_up_count():
    m = Smoother()
    m.settle(decide([play()] * 3, None, "normal"))
    free, busy = decide([], None, "normal"), decide([play()] * 3, None, "normal")
    m.settle(free), m.settle(free)
    m.settle(busy)
    assert m.settle(free)[0] == "slowest" and m.settle(free)[0] == "slowest"
    assert m.settle(free)[0] == "full"


def test_step_up_goes_only_as_far_as_the_slowest_poll_asked():
    m = Smoother()
    m.settle(decide([play()] * 3, None, "normal"))                  # slowest
    slowed, free = decide([play()], None, "normal"), decide([], None, "normal")
    assert [m.settle(slowed)[0] for _ in range(3)] == ["slowest", "slowest", "slowed"]
    m = Smoother()
    m.settle(decide([play()] * 3, None, "normal"))
    assert [m.settle(d)[0] for d in (slowed, slowed, free)] == ["slowest", "slowest", "slowed"]
    assert [m.settle(free)[0] for _ in range(3)] == ["slowed", "slowed", "full"]


async def test_host_cpu_asks_the_resources_route_and_takes_the_mean_of_three():
    seen = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json={"MediaContainer": SAMPLE})

    client = PlexClient("http://plex.example:32400", "token", "client", transport=httpx.MockTransport(server))
    try:
        assert await client.host_cpu() == pytest.approx((10.0 + 20.5 + 40.0) / 3)
    finally:
        await client.aclose()
    assert seen == [("/statistics/resources", {"timespan": "6"})]


async def _host_cpu_with(body: dict) -> tuple[float | None, list]:
    seen = []

    def server(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, dict(request.url.params)))
        return httpx.Response(200, json=body)

    client = PlexClient("http://plex.example:32400", "token", "client", transport=httpx.MockTransport(server))
    try:
        return await client.host_cpu(), seen
    finally:
        await client.aclose()


async def test_host_cpu_reads_the_latest_samples_of_a_hand_written_answer():
    body = {"MediaContainer": {"size": 4, "StatisticsResources": [
        {"at": 1000, "timespan": 6, "hostCpuUtilization": 90.0},
        {"at": 1006, "timespan": 6, "hostCpuUtilization": 30.0},
        {"at": 1012, "timespan": 6, "hostCpuUtilization": 60.0},
        {"at": 1018, "timespan": 6, "hostCpuUtilization": 12.0}]}}
    value, seen = await _host_cpu_with(body)
    assert value == pytest.approx((30.0 + 60.0 + 12.0) / 3)
    assert seen == [("GET", "/statistics/resources", {"timespan": "6"})]


async def test_host_cpu_is_none_when_the_answer_has_no_samples():
    value, seen = await _host_cpu_with({"MediaContainer": {"size": 0, "StatisticsResources": []}})
    assert value is None and len(seen) == 1


def test_pace_setting_defaults_to_normal_and_refuses_other_words():
    assert settings.DEFAULTS["reading_pace"] == "normal"
    assert settings.validate("reading_pace", "fast") == "fast"
    for bad in ("Fast", "slow", "", "quiet"):
        with pytest.raises(ValueError, match="Gentle, Normal or Fast"):
            settings.validate("reading_pace", bad)
    with pytest.raises(TypeError):
        settings.validate("reading_pace", 3)


def test_old_keys_left_the_settings():
    for key in ("quiet_hours", "slow_at_streams", "pause_at_streams", "pause_on_transcode", "slow_readrate",
                "idle_workers"):
        assert key not in settings.DEFAULTS and key not in settings.BOUNDS


SAMPLE = {"StatisticsResources": [
    {"at": 1700000030, "timespan": 6, "hostCpuUtilization": 40.0, "hostMemoryUtilization": 30.0},
    {"at": 1700000000, "timespan": 6, "hostCpuUtilization": 90.0},
    {"at": 1700000018, "timespan": 6, "hostCpuUtilization": 10.0},
    {"at": 1700000024, "timespan": 6, "hostCpuUtilization": 20.5},
    {"at": 1700000036, "timespan": 6, "processCpuUtilization": 3.0}]}


def test_resources_parser_means_the_last_three_samples():
    assert parse_host_cpu(SAMPLE) == pytest.approx((10.0 + 20.5 + 40.0) / 3)
    assert parse_host_cpu({"StatisticsResources": [{"at": 1, "hostCpuUtilization": 8}]}) == 8.0


@pytest.mark.parametrize("box", [{}, {"StatisticsResources": []}, {"StatisticsResources": [{"at": 1}]}])
def test_resources_parser_says_unknown_when_there_is_nothing(box):
    assert parse_host_cpu(box) is None


def test_pressure_file_reads_some_avg10(tmp_path):
    f = tmp_path / "cpu"
    f.write_text("some avg10=12.50 avg60=3.00 avg300=1.00 total=123\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
    assert read_pressure(f) == 12.5
    f.write_text("garbage")
    assert read_pressure(f) is None
    assert read_pressure(tmp_path / "missing") is None
