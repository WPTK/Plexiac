"""Every setting has a validator; the API answers 422 with the field name and a plain message."""
from __future__ import annotations

import pytest

from plexiac import settings
from plexiac.config import Config
from test_web_api import env  # noqa: F401  (fixture)


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(tmp_path, tmp_path, "127.0.0.1", 0)


@pytest.mark.parametrize(("name", "value"), [
    ("near_distance", -1), ("near_distance", 0), ("near_distance", 1000),
    ("idle_workers", 0), ("idle_workers", 99),
    ("scene_gap_ms", -1), ("max_cue_span", 0), ("rank_length_normalisation", 1.5),
    ("index_refresh_s", -1), ("pause_at_streams", 0), ("slow_readrate", 0), ("sessions_poll_s", 0),
    ("path_mappings", [["x"]]), ("path_mappings", [["a", ""]]), ("path_mappings", "x"), ("path_mappings", [[1, 2]]),
    ("quiet_hours", ["late"]),
    ("idle_workers", 1.5), ("near_distance", 12.25), ("slow_at_streams", 0.5),
])
def test_invalid_values_are_refused_before_storage(con, name, value):
    before = settings.get(con, name)
    with pytest.raises((ValueError, TypeError)):
        settings.set(con, name, value)
    assert settings.get(con, name) == before


def test_valid_values_are_stored_and_mappings_are_trimmed(con):
    settings.set(con, "near_distance", 20)
    settings.set(con, "path_mappings", [[" /data/Films ", "/media/films"]])
    assert settings.get(con, "near_distance") == 20
    assert settings.get(con, "path_mappings") == [["/data/Films", "/media/films"]]
    settings.set(con, "rank_length_normalisation", 1)    # an int where a float is expected is fine


@pytest.mark.parametrize(("body", "field"), [
    ({"near_distance": -1}, "near_distance"),
    ({"idle_workers": 0}, "idle_workers"),
    ({"scene_gap_ms": -1}, "scene_gap_ms"),
    ({"path_mappings": [["x"]]}, "path_mappings"),
    ({"idle_workers": "many"}, "idle_workers"),
    ({"quiet_hours": ["late"]}, "quiet_hours"),
])
async def test_put_settings_answers_422_with_the_field(env, body, field):  # noqa: F811
    client, *_ = env
    r = await client.put("/api/settings", json=body)
    assert r.status_code == 422, r.text
    assert r.json()["field"] == field and r.json()["error"]
    assert (await client.get("/api/settings")).json()["idle_workers"] == 2


async def test_put_settings_is_all_or_nothing(env):  # noqa: F811
    client, *_ = env
    r = await client.put("/api/settings", json={"idle_workers": 4, "near_distance": -1})
    assert r.status_code == 422
    assert (await client.get("/api/settings")).json()["idle_workers"] == 2


def test_a_whole_float_is_stored_as_an_integer(con):
    settings.set(con, "idle_workers", 3.0)
    assert settings.get(con, "idle_workers") == 3 and isinstance(settings.get(con, "idle_workers"), int)


@pytest.mark.parametrize(("body", "field"), [
    ({"slow_at_streams": 5}, "slow_at_streams"),                      # above the stored pause_at_streams (3)
    ({"pause_at_streams": 1, "slow_at_streams": 2}, "slow_at_streams"),
    ({"pause_at_streams": 1}, "pause_at_streams"),                    # below the stored slow value once it is raised
])
async def test_put_refuses_slow_above_pause(env, body, field):  # noqa: F811
    client, *_ = env
    if field == "pause_at_streams":
        assert (await client.put("/api/settings", json={"slow_at_streams": 2, "pause_at_streams": 2})).status_code == 200
    r = await client.put("/api/settings", json=body)
    assert r.status_code == 422, r.text
    assert r.json()["field"] == field and "pause_at_streams" in r.json()["error"]
    after = (await client.get("/api/settings")).json()
    assert after["slow_at_streams"] <= after["pause_at_streams"]


async def test_put_accepts_both_values_together_when_they_fit(env):  # noqa: F811
    client, *_ = env
    r = await client.put("/api/settings", json={"slow_at_streams": 4, "pause_at_streams": 6})
    assert r.status_code == 200 and (r.json()["slow_at_streams"], r.json()["pause_at_streams"]) == (4, 6)


@pytest.mark.parametrize(("name", "value", "stored"), [
    ("allowed_hosts", ["Plex.Example", " .tail.example. "], ["plex.example", ".tail.example"]),
    ("allowed_hosts", ["a.example, b.example"], ["a.example", "b.example"]),
    ("allowed_hosts", ["*"], ["*"]), ("allowed_hosts", [], []),
    ("trusted_proxies", ["10.0.0.0/8", "192.0.2.7"], ["10.0.0.0/8", "192.0.2.7"]), ("trusted_proxies", [], []),
    ("root_path", "plexiac/", "/plexiac"), ("root_path", "/a/b-c_d.e", "/a/b-c_d.e"), ("root_path", "", ""),
    ("time_zone", "America/New_York", "America/New_York"), ("time_zone", "", ""),
])
def test_the_web_address_and_time_zone_settings_are_cleaned_and_stored(con, name, value, stored):
    settings.set(con, name, value)
    assert settings.get(con, name) == stored


@pytest.mark.parametrize(("name", "value"), [
    ("allowed_hosts", ["a.example:80"]), ("allowed_hosts", ["a b"]), ("allowed_hosts", ["*", "a.example"]),
    ("allowed_hosts", "a.example"), ("allowed_hosts", [5]),
    ("trusted_proxies", ["nonsense"]), ("trusted_proxies", ["10.0.0.0/99"]), ("trusted_proxies", "10.0.0.1"),
    ("root_path", "a b"), ("root_path", "/../x"), ("root_path", "/a//b/.."), ("root_path", 5),
    ("time_zone", "Mars/Olympus"), ("time_zone", 5),
])
def test_a_bad_web_address_or_time_zone_is_refused_in_plain_words(con, name, value):
    with pytest.raises((ValueError, TypeError)) as e:
        settings.set(con, name, value)
    assert "PLEXIAC" not in str(e.value)
