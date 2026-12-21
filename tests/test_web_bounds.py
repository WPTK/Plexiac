"""Numbers a client sends (S3) and the `params` a saved entry keeps (S2): never a 500. Covers the integer path and query
parameters of every route, the integer fields of every JSON body model, the numbered form-row names, and /search?page=."""
from __future__ import annotations

import json

import httpx
import pytest

from plexiac.config import Config
from plexiac.media import history
from plexiac.web.app import create_app
from plexiac.web.params import MAX_INT, saved_params_problem, scene_time
from test_pages_make import _add_item, _jpeg
from test_web_api import FakeCrawler, FakeSearcher

HTML = {"Accept": "text/html"}
HUGE = [str(10**30), str(-(10**30)), str(MAX_INT + 1), "9" * 5000]


@pytest.fixture
async def env(tmp_path):
    cfg = Config(tmp_path / "data", tmp_path, "127.0.0.1", 0, None, None)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    async with app.router.lifespan_context(app):
        item = _add_item(app.state.con, "The Long Weekend", year=1999)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=HTML) as client:
            yield client, app, item, cfg


def _routes(routes, prefix=""):
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _routes(inner.routes, prefix + route.include_context.prefix)
        elif hasattr(route, "dependant"):
            yield prefix + route.path, sorted(m for m in route.methods if m != "HEAD"), route.dependant


def _whole_params(app) -> list[tuple[str, str, str, str]]:
    """(method, path template, kind, name) for every integer path or query parameter in the app."""
    found = []
    for path, methods, dependant in _routes(app.routes):
        for kind, params in (("path", dependant.path_params), ("query", dependant.query_params)):
            for p in params:
                if "int" in str(p.field_info.annotation):
                    found.extend((m, path, kind, p.name) for m in methods)
    return found


async def test_the_table_covers_the_routes_that_take_a_number(env):
    names = {(path, name) for _, path, _, name in _whole_params(env[1])}
    for expected in (("/scene/{item}", "t"), ("/edit/{item}", "t"), ("/status/coverage", "page"),
                     ("/saved/{saved_id}", "saved_id"), ("/api/frame", "item"), ("/api/search", "page")):
        assert expected in names


async def test_no_integer_in_any_route_gives_a_500(env):
    client, app, *_ = env
    cases = _whole_params(app)
    assert len(cases) > 30
    for method, path, _kind, name in cases:
        for value in HUGE:
            url = path
            query = {}
            # every other integer in the route gets 1; the one under test gets the huge value
            others = {n: "1" for m, p, k, n in cases if (m, p) == (method, path)}
            others[name] = value
            for n, v in others.items():
                if f"{{{n}}}" in url:
                    url = url.replace(f"{{{n}}}", v)
                else:
                    query[n] = v
            for leftover in ("{section}",):
                url = url.replace(leftover, "meme")
            r = await client.request(method, url, params=query)
            assert r.status_code in (404, 405, 415, 422, 400, 303), (method, path, name, value[:12], r.status_code)
            if r.status_code == 422 and url.startswith("/api/"):
                assert "error" in r.json()


async def test_a_number_out_of_range_on_a_page_shows_the_normal_error_page(env):
    client, *_ = env
    r = await client.get(f"/scene/1?t={10**30}")
    assert r.status_code == 422 and "<h1" in r.text and "not valid" in r.text


async def test_form_row_numbers_are_capped_in_digits(env):
    client, *_ = env
    key = "9" * 5000
    for path, field in (("/make/meme", f"text-{key}"), ("/make/strip", f"ptext-{key}")):
        r = await client.post(path, data={field: "x"})
        assert r.status_code < 500, path
    for path, field in (("/setup/files", f"map_plex_{key}"), ("/settings/files", f"map_plex_{key}"),
                        ("/settings/indexing", f"qh_from_{key}")):
        r = await client.post(path, data={field: "x"})
        assert r.status_code < 500, path
    for path, data in (("/settings/storage", {"size": key}), ("/settings/reading", {"when": key}),
                       ("/settings/look", {"theme": key}), ("/settings/libraries", {f"lib_{key}": "1"})):
        r = await client.post(path, data=data)
        assert r.status_code in (200, 303), path
    assert (await client.get("/status/title", params={"q": key})).status_code == 200
    assert (await client.get("/setup/connect", params={"pin": key, "code": "ABCD"})).status_code == 200
    assert (await client.post("/setup/connect/check", data={"pin": key, "code": "ABCD"})).status_code < 500


async def test_settings_numbers_that_are_not_finite_are_a_message(env):
    client, *_ = env
    for raw in ("inf", "nan", "-inf", "1e999"):
        r = await client.post("/settings/storage", data={"size": raw})
        assert r.status_code < 500, raw
        assert "That choice is not available." in r.text, raw


# ---- S2: params of a saved entry ----------------------------------------------------------------------------------

@pytest.mark.parametrize("params", [
    {"t": 1000}, {"start": 0, "end": 5000}, {"panels": [{"t": 0}, {"t": 2000}]}, {}, {"t": 0, "panels": []},
])
def test_good_params_are_accepted(params):
    assert saved_params_problem(params) is None


@pytest.mark.parametrize("params", [
    [], "x", None, {"t": "5"}, {"t": 1.5}, {"t": True}, {"t": -1}, {"t": 10**30}, {"start": None}, {"end": [1]},
    {"panels": "x"}, {"panels": [1]}, {"panels": [{}]}, {"panels": [{"t": "1"}]}, {"panels": [{"t": 1}] * 5},
    {"boxes": []}, {"t": 1, "extra": 2},
])
def test_bad_params_are_named(params):
    assert saved_params_problem(params)


@pytest.mark.parametrize("params", [
    {"t": "abc"}, {"t": 10**30}, {"panels": [1]}, {"panels": "x"}, {"panels": [{}]}, {"start": [1]}, [], "x", 7,
    {"panels": [{"t": {"a": 1}}]},
])
def test_stored_bad_params_give_no_scene_time(params):
    assert scene_time(params) is None


def test_stored_params_pick_t_then_start_then_first_panel():
    assert scene_time({"t": 5, "start": 9}) == 5
    assert scene_time({"start": 9}) == 9
    assert scene_time({"panels": [{"t": 3}]}) == 3
    assert scene_time({}) == 0


async def upload(client, **fields):
    return await client.post("/api/saved", data={"kind": "meme", **fields},
                             files={"file": ("a.jpg", _jpeg(), "image/jpeg")})


async def test_saving_with_bad_params_is_a_422_that_names_the_field(env):
    client, _app, item, _ = env
    for params in ('{"t": "x"}', '{"t": 1e30}', '{"panels": [1]}', '{"boxes": []}', "[1]", "{", "[" * 3000,
                   json.dumps({"panels": [{"t": 1}] * 5}), json.dumps({"t": 1, "pad": "x" * 5000})):
        r = await upload(client, params=params)
        assert r.status_code == 422, (params[:30], r.status_code)
        assert "'params'" in r.json()["error"]
    for bad_item in ("abc", "0", str(10**30)):
        r = await upload(client, params="{}", item=bad_item)
        assert r.status_code == 422 and "'item'" in r.json()["error"]
    ok = await upload(client, params=json.dumps({"t": 1000}), item=str(item))
    assert ok.status_code == 201, ok.text


async def test_an_old_saved_row_with_bad_params_still_renders_without_a_scene_link(env):
    client, app, item, cfg = env
    ids = [history.save(app.state.con, cfg, kind="meme", title="Old row", item_id=item, params=p, data=_jpeg(),
                        mime="image/jpeg")
           for p in ({"t": "abc"}, {"panels": [1]}, {"t": 10**30}, {"panels": "x"}, {"t": 4000})]
    for saved_id in ids[:-1]:
        r = await client.get(f"/saved/{saved_id}")
        assert r.status_code == 200 and f"/edit/{item}?t=" not in r.text, saved_id
    good = await client.get(f"/saved/{ids[-1]}")
    assert f"/edit/{item}?t=4000" in good.text


# ---- the other places a client sends a number: JSON bodies and the hand-parsed /search page ------------------------

def _json_int_fields(app) -> list[tuple[str, str, str]]:
    """(method, path, field) for every integer field of every JSON body model, found from the route table."""
    found = []
    for path, methods, dependant in _routes(app.routes):
        for body in dependant.body_params:
            model = body.field_info.annotation
            for name, field in getattr(model, "model_fields", {}).items():
                if "int" in str(field.annotation):
                    found.extend((m, path, name) for m in methods)
    return found


async def test_the_table_covers_the_json_bodies(env):
    names = {(path, name) for _, path, name in _json_int_fields(env[1])}
    for expected in (("/api/meme", "item"), ("/api/meme", "t"), ("/api/clip", "start"), ("/api/clip", "end")):
        assert expected in names, expected


async def test_no_integer_in_a_json_body_gives_a_500(env):
    client, app, *_ = env
    cases = _json_int_fields(app)
    assert len(cases) >= 6
    for method, path, name in cases:
        for value in (10**30, -(10**30), MAX_INT + 1, -1, 1.5, "7", None, True):
            r = await client.request(method, path, json={name: value})
            assert r.status_code in (400, 404, 413, 415, 422), (path, name, value, r.status_code)
            assert "error" in r.json()
    r = await client.post("/api/meme", content='{"item": ' + "9" * 5000 + "}", headers={"Content-Type": "application/json"})
    assert r.status_code in (400, 413, 422)


async def test_the_search_page_number_is_parsed_without_a_500(env):
    client, *_ = env
    for raw in (*HUGE, "0", "-3", "abc", "1.5", "", " 2 ", "٣", "２"):
        for headers in (HTML, {**HTML, "HX-Request": "true", "HX-Target": "more"}):
            r = await client.get("/search", params={"q": "ship", "page": raw}, headers=headers)
            # a full page on a library that is not set up yet redirects to Setup; a fragment is always answered
            assert r.status_code == (200 if "HX-Request" in headers else 302), (raw[:12], headers.get("HX-Target"), r.status_code)
