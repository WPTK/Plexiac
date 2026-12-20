from __future__ import annotations

from datetime import UTC, datetime

import pytest

from plexiac.crawler.throttle import ThrottleSettings, decide, in_quiet_hours, parse_range

NOW = datetime(2026, 1, 5, 12, 0)
S = ThrottleSettings()


def play(decision: str = "directplay", state: str = "playing") -> dict:
    return {"rating_key": "1", "state": state, "transcode": decision == "transcode", "video_decision": decision}


@pytest.mark.parametrize(("sessions", "action", "api"), [
    ([], "run", True),
    ([play()], "slow", True),
    ([play(), play()], "slow", True),
    ([play(), play(), play()], "pause", False),
    ([play("transcode")], "pause", False),
    ([play("transcode", "paused")], "run", True),
    ([play(), play(state="paused"), play(state="paused"), play(state="paused")], "slow", True),
    ([play("copy")], "slow", True),
])
def test_decide_table(sessions, action, api):
    d = decide(sessions, NOW, S)
    assert (d.action, d.api) == (action, api)
    assert d.reason.endswith(".") and " " in d.reason


def test_transcode_ignored_when_setting_off():
    s = ThrottleSettings(pause_on_transcode=False)
    assert decide([play("transcode")], NOW, s).action == "slow"


def test_reasons_are_plain_sentences():
    assert decide([play()], NOW, S).reason == "1 stream is playing, so file reading is slowed."
    assert decide([play()] * 3, NOW, S).reason == "3 streams are playing, so indexing is paused."


@pytest.mark.parametrize(("hour", "minute", "quiet"), [(17, 59, False), (18, 0, True), (23, 29, True), (23, 30, False)])
def test_quiet_hours_same_day(hour, minute, quiet):
    assert bool(in_quiet_hours(datetime(2026, 1, 5, hour, minute), ("18:00-23:30",))) is quiet


@pytest.mark.parametrize(("hour", "quiet"), [(21, False), (22, True), (23, True), (0, True), (5, True), (6, False), (12, False)])
def test_quiet_hours_crossing_midnight(hour, quiet):
    assert bool(in_quiet_hours(datetime(2026, 1, 5, hour, 0), ("22:00-06:00",))) is quiet


def test_quiet_hours_pause_embedded_but_not_api():
    s = ThrottleSettings(quiet_hours=("22:00-06:00",))
    d = decide([], datetime(2026, 1, 5, 23, 0), s)
    assert (d.action, d.api) == ("pause", True)
    assert "22:00-06:00" in d.reason


def test_streams_pause_everything_even_in_quiet_hours():
    s = ThrottleSettings(quiet_hours=("22:00-06:00",))
    assert decide([play()] * 3, datetime(2026, 1, 5, 23, 0), s).api is False


def test_bad_range_is_a_plain_error():
    with pytest.raises(ValueError, match="not a time range"):
        parse_range("late-early")


def test_from_settings():
    from plexiac import settings
    s = ThrottleSettings.from_settings(settings.DEFAULTS)
    assert s == ThrottleSettings(1, 3, True, ())


@pytest.mark.parametrize("text", ["22:00+01:00-06:00", "22:00-06:00+01:00", "22:00Z-06:00", "22:00-06:00Z"])
def test_a_range_with_a_zone_is_refused(text):
    with pytest.raises(ValueError, match="not a time range"):
        parse_range(text)


def test_a_zone_range_is_refused_by_settings(con):
    from plexiac import settings
    with pytest.raises(ValueError, match="not a time range"):
        settings.set(con, "quiet_hours", ["22:00+01:00-06:00"])


def test_decide_never_raises_on_a_stored_bad_range_and_says_so():
    s = ThrottleSettings(quiet_hours=("22:00+01:00-06:00", "garbage", "22:00-06:00"))
    d = decide([], datetime(2026, 1, 5, 23, 0), s)
    assert d.action == "pause" and "22:00-06:00" in d.reason
    assert "'garbage'" in d.reason and "'22:00+01:00-06:00'" in d.reason
    d = decide([], datetime(2026, 1, 5, 12, 0), ThrottleSettings(quiet_hours=("22:00+01:00-06:00",)))
    assert d.action == "run" and "22:00+01:00-06:00" in d.reason


def test_quiet_hours_are_read_on_the_household_clock_not_the_servers():
    """The image has no zone (UTC). 02:00 UTC on 5 January is 21:00 on 4 January in New York."""
    from plexiac.crawler.worker import _household_time
    utc = datetime(2026, 1, 5, 2, 0, tzinfo=UTC)
    assert _household_time(utc, "America/New_York").hour == 21
    assert _household_time(utc, "") is utc and _household_time(utc, None) is utc
    assert _household_time(utc, "Not/AZone") is utc          # an unknown zone falls back to the server clock


def test_the_worker_reads_quiet_hours_in_the_stored_time_zone(con):
    """02:00 UTC is 21:00 in New York: inside 20:00-23:00 only when the stored zone is applied to the decision."""
    from plexiac import settings
    from plexiac.crawler.worker import Crawler
    settings.set(con, "quiet_hours", ["20:00-23:00"])
    crawler = Crawler(None, lambda: con, lambda: None, now=lambda: datetime(2026, 1, 5, 2, 0, tzinfo=UTC))
    assert crawler._decision(settings.all(con)).action == "run"
    settings.set(con, "time_zone", "America/New_York")
    decision = crawler._decision(settings.all(con))
    assert decision.action == "pause" and "Quiet hours" in decision.reason
