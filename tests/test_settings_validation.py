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
    ("max_cue_span", 99), ("reading_pace", "Fast"), ("reading_pace", "stop"), ("reading_pace", 2),
    ("scene_gap_ms", -1), ("max_cue_span", 0), ("rank_length_normalisation", 1.5),
    ("index_refresh_s", -1), ("sessions_poll_s", 0),
    ("path_mappings", [["x"]]), ("path_mappings", [["a", ""]]), ("path_mappings", "x"), ("path_mappings", [[1, 2]]),
    ("max_cue_span", 1.5), ("near_distance", 12.25), ("sessions_poll_s", 0.5e-3),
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
    ({"reading_pace": "stop"}, "reading_pace"),
    ({"scene_gap_ms": -1}, "scene_gap_ms"),
    ({"path_mappings": [["x"]]}, "path_mappings"),
    ({"max_cue_span": "many"}, "max_cue_span"),
    ({"reading_pace": ["fast"]}, "reading_pace"),
])
async def test_put_settings_answers_422_with_the_field(env, body, field):  # noqa: F811
    client, *_ = env
    r = await client.put("/api/settings", json=body)
    assert r.status_code == 422, r.text
    assert r.json()["field"] == field and r.json()["error"]
    assert (await client.get("/api/settings")).json()["max_cue_span"] == 3


async def test_put_settings_is_all_or_nothing(env):  # noqa: F811
    client, *_ = env
    r = await client.put("/api/settings", json={"max_cue_span": 4, "near_distance": -1})
    assert r.status_code == 422
    assert (await client.get("/api/settings")).json()["max_cue_span"] == 3


def test_a_whole_float_is_stored_as_an_integer(con):
    settings.set(con, "max_cue_span", 4.0)
    assert settings.get(con, "max_cue_span") == 4 and isinstance(settings.get(con, "max_cue_span"), int)


async def test_put_accepts_a_pace_and_refuses_anything_else_with_a_plain_message(env):  # noqa: F811
    client, *_ = env
    assert (await client.get("/api/settings")).json()["reading_pace"] == "normal"
    r = await client.put("/api/settings", json={"reading_pace": "fast"})
    assert r.status_code == 200 and r.json()["reading_pace"] == "fast"
    r = await client.put("/api/settings", json={"reading_pace": "pause"})
    assert r.status_code == 422 and r.json()["field"] == "reading_pace"
    assert r.json()["error"] == "Reading pace must be Gentle, Normal or Fast."
    assert (await client.get("/api/settings")).json()["reading_pace"] == "fast"


async def test_the_old_reading_keys_are_not_settings_any_more(env):  # noqa: F811
    client, *_ = env
    for key in ("quiet_hours", "slow_at_streams", "pause_at_streams", "pause_on_transcode", "slow_readrate", "idle_workers"):
        r = await client.put("/api/settings", json={key: 1})
        assert r.status_code == 400 and "not a setting" in r.json()["error"]


@pytest.mark.parametrize(("name", "value", "stored"), [
    ("allowed_hosts", ["Plex.Example", " .tail.example. "], ["plex.example", ".tail.example"]),
    ("allowed_hosts", ["a.example, b.example"], ["a.example", "b.example"]),
    ("allowed_hosts", [], []),
    ("trusted_proxies", ["10.0.0.0/8", "192.0.2.7"], ["10.0.0.0/8", "192.0.2.7"]), ("trusted_proxies", [], []),
    ("root_path", "plexiac/", "/plexiac"), ("root_path", "/a/b-c_d.e", "/a/b-c_d.e"), ("root_path", "", ""),
])
def test_the_web_address_settings_are_cleaned_and_stored(con, name, value, stored):
    settings.set(con, name, value)
    assert settings.get(con, name) == stored


@pytest.mark.parametrize(("name", "value"), [
    ("allowed_hosts", ["a.example:80"]), ("allowed_hosts", ["a b"]), ("allowed_hosts", ["*", "a.example"]),
    ("allowed_hosts", "a.example"), ("allowed_hosts", [5]), ("allowed_hosts", ["*"]),
    ("trusted_proxies", ["0.0.0.0/0"]), ("trusted_proxies", ["::/0"]), ("trusted_proxies", ["10.0.0.0/7"]),
    ("trusted_proxies", ["8000::/15"]), ("trusted_proxies", ["172.18.0.0/16", "0.0.0.0/0"]),
    ("trusted_proxies", ["nonsense"]), ("trusted_proxies", ["10.0.0.0/99"]), ("trusted_proxies", "10.0.0.1"),
    ("root_path", "a b"), ("root_path", "/../x"), ("root_path", "/a//b/.."), ("root_path", 5),
])
def test_a_bad_web_address_is_refused_in_plain_words(con, name, value):
    with pytest.raises((ValueError, TypeError)) as e:
        settings.set(con, name, value)
    assert "PLEXIAC" not in str(e.value)


@pytest.mark.parametrize(("name", "value"), [("allowed_hosts", ["*"]), ("trusted_proxies", ["0.0.0.0/0"]),
                                             ("trusted_proxies", ["::/0"]), ("trusted_proxies", ["11.0.0.0/7"])])
async def test_put_refuses_a_star_and_a_range_that_covers_everything(env, name, value):  # noqa: F811
    client, *_ = env
    r = await client.put("/api/settings", json={name: value})
    assert r.status_code == 422 and r.json()["field"] == name
    assert (await client.get("/api/settings")).json()[name] == []


@pytest.mark.parametrize(("name", "value"), [("trusted_proxies", ["10.0.0.0/8"]), ("trusted_proxies", ["fd00::/16"]),
                                             ("trusted_proxies", ["172.18.0.0/16", "192.0.2.7"])])
def test_the_widest_ranges_still_allowed_are_stored(con, name, value):
    settings.set(con, name, value)
    assert settings.get(con, name) == value


def test_a_refused_proxy_range_suggests_one_address_not_a_range(con):
    with pytest.raises(ValueError) as e:
        settings.set(con, "trusted_proxies", ["0.0.0.0/0"])
    assert "like 192.168.1.10." in str(e.value) and "172.18" not in str(e.value)
