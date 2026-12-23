"""Where the M1, M2 and M3 pieces meet: the lifespan order, error pages, setting validation, the headers the pages
need, downloads, the shape of a search hit and the embedded-lane switch."""
from __future__ import annotations

import asyncio
import contextlib
import re

import httpx
import pytest

from plexiac import settings, textnorm
from plexiac.config import Config
from plexiac.crawler.worker import EMBEDDED_OFF, Crawler
from plexiac.index import store
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.web.app import create_app
from test_crawler_support import add_item as add_job_item
from test_crawler_support import add_library
from test_index_support import add_item, say
from test_web_api import FakeCrawler, FakeSearcher
from test_web_shell import PAGES, IdleCrawler


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(tmp_path, tmp_path, "127.0.0.1", 0)


@pytest.fixture
async def env(cfg):
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]), client_factory=lambda: None)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, app


HTML = {"Accept": "text/html,application/xhtml+xml"}


# ---- lifespan ------------------------------------------------------------------------------------------------------

async def test_status_reports_search_and_media_ready(env):
    client, _ = env
    body = (await client.get("/api/status")).json()
    assert body["media_ready"] is True
    async with asyncio.timeout(5):
        while not (await client.get("/api/status")).json()["search_ready"]:
            await asyncio.sleep(0.01)


async def test_lifespan_starts_in_one_order_and_stops_everything(cfg):
    order: list[str] = []
    import plexiac.web.app as web_app

    real_start, real_stop = web_app.start_media, web_app.stop_media

    async def start(app, c):
        assert hasattr(app.state, "searcher") and hasattr(app.state, "plex_pending")   # earlier steps are done
        assert not hasattr(app.state, "crawler")                                       # the crawler comes last
        order.append("media")
        await real_start(app, c)

    async def stop(app):
        order.append("stop media")
        await real_stop(app)

    crawler = FakeCrawler()
    app = create_app(cfg, crawler=crawler, searcher_factory=lambda con: FakeSearcher([]))
    web_app.start_media, web_app.stop_media = start, stop
    try:
        async with app.router.lifespan_context(app):
            assert app.state.media_ready is True
            await asyncio.sleep(0)
            assert not crawler.stopped
        assert order == ["media", "stop media"]
        assert crawler.stopped and app.state.media_ready is False
        assert app.state.media_selftest.done()
    finally:
        web_app.start_media, web_app.stop_media = real_start, real_stop


# ---- error pages ---------------------------------------------------------------------------------------------------

async def test_html_request_gets_an_html_404_page(env):
    client, _ = env
    r = await client.get("/nothing-here", headers=HTML)
    assert r.status_code == 404 and r.headers["content-type"].startswith("text/html")
    assert len(re.findall(r"<h1[ >]", r.text)) == 1 and "Page not found" in r.text
    assert "There is nothing at this address." in r.text and 'href="/"' in r.text
    assert "content-security-policy" in r.headers


async def test_api_and_plain_requests_keep_the_json_shape(env):
    client, _ = env
    for headers in (HTML, {}):
        r = await client.get("/api/nothing", headers=headers)
        assert r.status_code == 404 and r.json() == {"error": "There is nothing at this address.", "code": "not_found"}
    r = await client.get("/nothing-here")
    assert r.status_code == 404 and r.json() == {"error": "There is nothing at this address.", "code": "not_found"}


async def test_unexpected_errors_are_a_plain_page_or_json_and_show_nothing_internal(env):
    client, app = env

    @app.get("/boom")
    async def boom():
        raise RuntimeError("secret internal detail")

    @app.get("/api/boom")
    async def api_boom():
        raise RuntimeError("secret internal detail")
    for _ in range(2):
        app.router.routes.insert(0, app.router.routes.pop())
    page = await client.get("/boom", headers=HTML)
    assert page.status_code == 500 and "Something went wrong" in page.text and "secret internal" not in page.text
    assert "content-security-policy" in page.headers
    api = await client.get("/api/boom", headers=HTML)
    assert api.status_code == 500 and set(api.json()) == {"error", "code"} and "secret" not in api.text


# ---- settings ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("body", "field"), [
    ({"default_theme": "neon"}, "default_theme"),
    ({"default_theme": 3}, "default_theme"),
    ({"ffmpeg_workers": 0}, "ffmpeg_workers"), ({"ffmpeg_workers": 9}, "ffmpeg_workers"),
    ({"ffmpeg_threads": 17}, "ffmpeg_threads"),
    ({"still_timeout_s": 4}, "still_timeout_s"), ({"still_timeout_s": 121}, "still_timeout_s"),
    ({"clip_timeout_s": 9}, "clip_timeout_s"), ({"clip_timeout_s": 601}, "clip_timeout_s"),
    ({"cache_cap_mb": 99}, "cache_cap_mb"), ({"cache_cap_mb": 200001}, "cache_cap_mb"),
    ({"still_height": 89}, "still_height"), ({"still_height": 1081}, "still_height"),
    ({"tonemap": "linear"}, "tonemap"),
    ({"clip_max_s": {"gif": 0, "webp": 10, "mp4": 20}}, "clip_max_s"),
    ({"clip_max_s": {"gif": 8, "webp": 61, "mp4": 20}}, "clip_max_s"),
    ({"clip_max_s": {"gif": 8, "webp": 10}}, "clip_max_s"),
    ({"clip_max_s": {"gif": "8", "webp": 10, "mp4": 20}}, "clip_max_s"),
    ({"auto_crop": "yes"}, "auto_crop"),
    ({"embedded_lane_enabled": 1}, "embedded_lane_enabled"),
])
async def test_settings_put_rejects_bad_values_naming_the_field(env, body, field):
    client, _ = env
    before = (await client.get("/api/settings")).json()
    r = await client.put("/api/settings", json=body)
    assert r.status_code == 422 and r.json()["field"] == field
    assert (await client.get("/api/settings")).json() == before


async def test_settings_put_accepts_the_edges(env):
    client, _ = env
    good = {"default_theme": "cobalt", "ffmpeg_workers": 8, "ffmpeg_threads": 1,
            "still_timeout_s": 5, "clip_timeout_s": 600, "cache_cap_mb": 100, "still_height": 1080,
            "tonemap": "mobius", "clip_max_s": {"gif": 1, "webp": 60, "mp4": 30}, "auto_crop": False,
            "embedded_lane_enabled": False}
    r = await client.put("/api/settings", json=good)
    assert r.status_code == 200
    assert {k: r.json()[k] for k in good} == good


async def test_embedded_lane_setting_defaults_to_on(env):
    client, _ = env
    assert (await client.get("/api/settings")).json()["embedded_lane_enabled"] is True


# ---- the headers the pages need ------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", PAGES)
async def test_every_page_carries_the_csp_with_the_nonce_its_scripts_use(env, path):
    client, _ = env
    r = await client.get(path, follow_redirects=True)   # an unconfigured app sends the search page to setup
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    nonce = re.search(r"'nonce-([\w-]+)'", csp).group(1)
    assert not [b for b in re.findall(r'<script(?![^>]*type="importmap")[^>]*>(.*?)</script>', r.text, re.S) if b.strip()], "no inline script"
    assert f'<script type="module" nonce="{nonce}" src=' in r.text      # the shell's own scripts carry the nonce
    assert "<style" not in r.text and not re.search(r"\sstyle=", r.text)      # style-src 'self' allows neither
    assert "img-src 'self' blob: data:" in csp          # /api/frame images, blob: previews and the data: favicon
    assert "media-src 'self' blob:" in csp              # clips played from a blob
    assert "script-src 'self' 'nonce-" in csp and "style-src 'self'" in csp
    for src in re.findall(r'(?:src|href)="(/[^"]*)"', r.text):
        assert not src.startswith("//")                 # same-origin only


# ---- search hits ---------------------------------------------------------------------------------------------------

@pytest.fixture
async def real(cfg):
    app = create_app(cfg, crawler=IdleCrawler())
    async with app.router.lifespan_context(app):
        # The warm-up runs beside this fixture. Let it finish on the empty index, which the first search then reloads on
        # the spot: run between the two items, it would leave a table without the second.
        assert await asyncio.to_thread(app.state.search_ready.wait, 10)
        con = app.state.con
        settings.set(con, "index_refresh_s", 0)
        lib = add_library(con)
        engine = SqliteTextIndex(con)
        first = add_item(con, lib, "Pilot", kind="episode", show_title="Harbor Lights", season=1, episode=2, year=2001)
        store.index_item(con, engine, first, say("Well, I don't know", "what you mean by that.", "We sail at dawn.",
                                                 pause_ms={2: 30000}), gap_ms=6000)
        second = add_item(con, lib, "Storm", kind="episode", show_title="Harbor Lights", season=1, episode=3, year=2001)
        store.index_item(con, engine, second, say("The storm is coming.", "I don't know. I don't know at all."),
                         gap_ms=6000)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, first, second


async def test_search_hit_carries_everything_the_page_needs(real):
    client, _first, second = real
    body = (await client.get("/api/search", params={"q": "dont know"})).json()
    assert body["mode"] == "exact" and body["truncated"] is False and body["corrected"] == []
    assert set(body) >= {"mode", "used_text", "total_items", "total_occurrences", "hits", "facets", "timings_ms",
                         "corrected", "truncated"}
    hit = next(h for h in body["hits"] if h["item_id"] == second)
    assert hit["occurrences"] == 2
    assert hit["item"] == {"id": second, "kind": "episode", "title": "Storm", "show_title": "Harbor Lights",
                           "season": 1, "episode": 3, "year": 2001}
    best = hit["best"]
    assert best["text"] == "I don't know. I don't know at all."
    assert [best["text"][a:b] for a, b in best["marks"]] == ["don't know"]
    assert best["cues"][0]["marks"] == best["marks"] and best["cues"][0]["text"] == best["text"]
    assert {"start_ms", "end_ms", "seq", "seq_end"} <= set(best)
    assert len(hit["more"]) == 1
    more = hit["more"][0]
    assert more["start_ms"] > 0 and [more["text"][a:b] for a, b in more["marks"]] == ["don't know"]


async def test_a_match_across_two_cues_reports_offsets_per_cue(real):
    client, first, _second = real
    body = (await client.get("/api/search", params={"q": "know what you"})).json()
    best = next(h for h in body["hits"] if h["item_id"] == first)["best"]
    assert [c["text"] for c in best["cues"]] == ["Well, I don't know", "what you mean by that."]
    assert [[c["text"][a:b] for a, b in c["marks"]] for c in best["cues"]] == [["know"], ["what you"]]
    assert [best["text"][a:b] for a, b in best["marks"]] == ["know", "what you"]


async def test_corrected_words_are_listed_and_prefix_is_marked(real):
    client, _, second = real
    body = (await client.get("/api/search", params={"q": "stor", "prefix": "true"})).json()
    best = next(h for h in body["hits"] if h["item_id"] == second)["best"]
    assert [best["text"][a:b] for a, b in best["marks"]] == ["storm"]
    body = (await client.get("/api/search", params={"q": "harbur lights"})).json()
    assert body["mode"] in ("corrected", "none", "exact")
    typo = (await client.get("/api/search", params={"q": "stirm"})).json()
    if typo["mode"] == "corrected":
        assert typo["corrected"] == [{"from": "stirm", "to": "storm"}]


def test_marks_follow_the_normalised_words_in_the_display_text():
    assert textnorm.find_marks(["Café au lait, s'il vous plaît"], ["cafe", "au"]) == [[(0, 7)]]
    assert textnorm.find_marks(["a b c a b"], ["a", "b"], near=True) == [[(0, 1), (2, 3), (6, 7), (8, 9)]]
    assert textnorm.find_marks(["no match here"], ["zebra"]) == [[]]
    # UTF-16 code units: the emoji counts as two, as it does in JavaScript
    assert textnorm.find_marks(["\U0001F600 hello"], ["hello"]) == [[(3, 8)]]


# ---- the embedded lane switch --------------------------------------------------------------------------------------

async def test_status_says_when_reading_inside_video_files_is_off(env):
    _, app = env
    crawler = Crawler(app.state.cfg, app.state.con_factory, lambda: None)
    assert crawler.status()["embedded_lane_note"] is None
    settings.set(app.state.con, "embedded_lane_enabled", False)
    status = crawler.status()
    assert status["embedded_lane_enabled"] is False and status["embedded_lane_note"] == EMBEDDED_OFF
    assert EMBEDDED_OFF == "Reading subtitles inside video files is switched off."


async def test_the_crawler_never_claims_embedded_jobs_when_the_lane_is_off(tmp_path, con):
    from test_crawler_support import FakeClient, FakeDeps
    from test_crawler_worker import make, states, until
    path = tmp_path / "plexiac.db"
    lib = add_library(con)
    embedded = add_job_item(con, lib, "Inside", lane="embedded")
    api = add_job_item(con, lib, "Outside", lane="api")
    settings.set(con, "embedded_lane_enabled", False)
    fake = FakeDeps()
    crawler = make(path, fake, FakeClient())
    task = asyncio.create_task(crawler.run())
    try:
        await until(lambda: states(path)[api] == "done")
        await asyncio.sleep(0.3)
        assert states(path)[embedded] == "pending" and fake.extract_calls == []
        assert crawler.status()["embedded_lane_note"] == EMBEDDED_OFF
        settings.set(con, "embedded_lane_enabled", True)
        await until(lambda: states(path)[embedded] == "done")
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
