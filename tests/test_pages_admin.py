"""Setup, Status and Settings pages, with no browser. plex.tv and the Plex server are faked with httpx.MockTransport.

Every state-changing step is a plain POST form (what the pages do without script). No token string may appear in any
response body or log record.
"""
from __future__ import annotations

import logging
import re

import httpx
import pytest

from plexiac import settings
from plexiac.db import transaction
from test_crawler_support import add_item as add_job_item
from test_web_server import ACCOUNT, SECRETS, SERVER, TYPED, FakePlexServer, build, cfg, unreachable  # noqa: F401

PLEX_FILES = "/plex/films"


class FakeLibraryClient:
    async def libraries(self):
        return [{"key": "1", "title": "Harbor Films", "kind": "movie", "locations": [PLEX_FILES]},
                {"key": "2", "title": "Second Shift", "kind": "show", "locations": ["/plex/tv"]}]

    async def aclose(self):
        return None


async def fake_sync(con, client, library_id):
    with transaction(con):
        con.execute("UPDATE library SET synced_at = 1 WHERE id = ?", (library_id,))
        title = con.execute("SELECT title FROM library WHERE id = ?", (library_id,)).fetchone()[0]
    if title == "Harbor Films":
        add_job_item(con, library_id, "The Long Weekend", lane=None, file=f"{PLEX_FILES}/weekend.mkv")
    return {"items": 1}


class FakeCrawlerStatus:
    """A crawler whose status can be set by the test."""

    def __init__(self):
        self.status_value = {"state": "running", "reason": "Nobody is watching, so indexing runs at full speed.",
                             "current": {"item_id": 1, "title": "Harbor Lights"}, "items_per_minute": 4.5, "errors": 0}
        self.calls = []

    async def run(self):
        import asyncio
        await asyncio.sleep(3600)

    def status(self):
        return self.status_value

    def pause(self):
        self.calls.append("pause")
        self.status_value = {**self.status_value, "state": "paused", "reason": "Paused from the status page."}

    def resume(self):
        self.calls.append("resume")
        self.status_value = {**self.status_value, "state": "running", "reason": "Nobody is watching, so indexing runs at full speed."}


@pytest.fixture
async def site(cfg, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    crawler = FakeCrawlerStatus()
    from plexiac.web.app import create_app
    from test_web_api import FakeSearcher
    from test_web_server import FakePlexTv
    app = create_app(cfg, crawler=crawler, searcher_factory=lambda con: FakeSearcher([]),
                     client_factory=lambda: FakeLibraryClient(), sync_library=fake_sync,
                     plextv_transport=httpx.MockTransport(FakePlexTv()),
                     plex_transport=httpx.MockTransport(FakePlexServer(SERVER)))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers={"origin": "http://test"}) as client:
            client.app, client.crawler, client.cfg = app, crawler, cfg
            yield client
    for record in caplog.records:
        for secret in SECRETS:
            assert secret not in record.getMessage()


def clean(r: httpx.Response) -> str:
    for secret in SECRETS:
        assert secret not in r.text
    return r.text


def page_ok(html: str) -> None:
    assert html.count("<h1") == 1 and "<main" in html
    assert not re.search(r"\sstyle=", html) and not re.search(r"\son[a-z]+=", html)
    assert "<style" not in html


async def settle(c, path="/setup/libraries") -> httpx.Response:
    """Wait for the fake sync task, then load the page."""
    import asyncio
    task = c.app.state.sync_task
    if task:
        await task
    await asyncio.sleep(0)
    return await c.get(path)


# ---- setup wizard ------------------------------------------------------------------------------------------------

async def test_setup_redirects_to_the_step_from_the_api(site):
    r = await site.get("/setup")
    assert r.status_code == 303 and r.headers["location"] == "/setup/connect"
    assert (await site.get("/api/setup")).json() == {"step": "connect"}


async def test_every_step_page_has_one_heading_and_a_step_indicator(site):
    r = await site.get("/setup/connect")
    html = clean(r)
    page_ok(html)
    assert "Step 1 of 5" in html


async def test_whole_wizard_with_posts_only(site):
    c = site
    # 1. connect with the PIN
    r = await c.post("/setup/connect/pin")
    assert r.status_code == 303
    page = await c.get(r.headers["location"])
    assert "ABCD" in page.text and "https://plex.tv/link" in page.text and 'target="_blank"' in page.text
    clean(page)
    form = {"pin": "5", "code": "ABCD"}
    first = await c.post("/setup/connect/check", data=form)
    assert first.status_code == 200 and "Not yet" in first.text
    done = await c.post("/setup/connect/check", data=form)
    assert done.status_code == 303 and done.headers["location"] == "/setup/server"
    assert (await c.get("/setup")).headers["location"] == "/setup/server"
    # 2. server: owned and local first, with plain labels
    r = await c.get("/setup/server")
    html = clean(r)
    page_ok(html)
    assert html.index("My Server") < html.index("Shared Box")
    assert html.index("On this network") < html.index("Remote") < html.index("slower")
    assert "Step 2 of 5" in html
    # a made-up choice is refused beside the choice
    bad = await c.post("/setup/server", data={"uri": "http://203.0.113.9:32400"})
    assert bad.status_code == 200 and "Pick a server from the list." in bad.text
    chosen = await c.post("/setup/server", data={"uri": "http://192.0.2.10:32400"})
    assert chosen.status_code == 303 and chosen.headers["location"] == "/setup/libraries"
    assert (await c.get("/api/setup")).json() == {"step": "libraries"}
    # 3. libraries: all on by default; at least one must stay on
    r = await c.get("/setup/libraries")
    html = clean(r)
    page_ok(html)
    lib_inputs = re.findall(r'<input[^>]*name="lib_\d+"[^>]*>', html)
    assert len(lib_inputs) == 2 and all(" checked" in tag for tag in lib_inputs)
    none = await c.post("/setup/libraries", data={})
    assert none.status_code == 200 and "at least one library" in none.text
    r = await c.post("/setup/libraries", data={"lib_1": "1", "lib_2": "1"})
    assert r.status_code == 303 and r.headers["location"] == "/setup/libraries"
    await settle(c)
    assert (await c.get("/api/setup")).json() == {"step": "files"}
    # 4. files: no mapping yet, so the sample cannot be opened
    r = await c.get("/setup/files")
    html = clean(r)
    page_ok(html)
    assert "Not checked yet" in html and "weekend.mkv" not in html      # a page load tests nothing
    tested = await c.post("/setup/files/test")
    assert tested.status_code == 303 and tested.headers["location"] == "/setup/files"
    r = await c.get("/setup/files")
    html = clean(r)
    page_ok(html)
    assert "weekend.mkv" in html and PLEX_FILES + "/weekend" not in html      # the file name only
    assert "Cannot open the file" in html and "Plex says the files are in" in html
    half = await c.post("/setup/files", data={"map_plex_0": PLEX_FILES, "map_local_0": ""})
    assert half.status_code == 200 and "Enter the folder where those files are on this machine." in half.text
    media = c.cfg.media_root / "films"
    media.mkdir(parents=True)
    (media / "weekend.mkv").write_bytes(b"x")
    (c.cfg.media_root / "tv").mkdir()
    ok = await c.post("/setup/files", data={"map_plex_0": PLEX_FILES, "map_local_0": str(media),
                                            "map_plex_1": "/plex/tv", "map_local_1": str(c.cfg.media_root / "tv")})
    assert ok.status_code == 303
    r = await c.get("/setup/files")
    assert "Can open the file" in r.text and "All files can be opened" in r.text
    assert (await c.get("/api/setup")).json() == {"step": "done"}
    assert (await c.get("/setup")).headers["location"] == "/setup/start"
    # 5. start
    r = await c.get("/setup/start")
    html = clean(r)
    page_ok(html)
    assert "Harbor Films" in html and "Start indexing" in html and "Step 5 of 5" in html
    r = await c.post("/setup/start")
    assert r.status_code == 303 and r.headers["location"].startswith("/status")
    assert "resume" in c.crawler.calls


async def test_wrong_token_is_explained_beside_the_field_and_never_echoed(site):
    site.app.state.plex_transport = httpx.MockTransport(FakePlexServer(SERVER))
    r = await site.post("/setup/connect/manual", data={"url": "http://192.0.2.10:32400", "token": TYPED})
    assert r.status_code == 200
    assert "The Plex server refused that token." in r.text
    assert 'id="m-token-err"' in r.text and "m-token-err" in re.search(r'<input[^>]*name="token"[^>]*>', r.text).group(0)
    assert TYPED not in r.text and "192.0.2.10:32400" in r.text      # the address is kept, the token is not
    page_ok(r.text)
    assert (await site.get("/api/setup")).json() == {"step": "connect"}


async def test_good_typed_token_connects_and_is_not_echoed(site):
    site.app.state.plex_transport = httpx.MockTransport(FakePlexServer(TYPED))
    r = await site.post("/setup/connect/manual", data={"url": "http://192.0.2.10:32400", "token": TYPED})
    assert r.status_code == 303 and r.headers["location"] == "/setup/libraries"
    for path in ("/setup/libraries", "/settings", "/status"):
        clean(await site.get(path))


async def test_bad_address_is_explained_beside_the_address(site):
    r = await site.post("/setup/connect/manual", data={"url": "ftp://nope", "token": TYPED})
    assert r.status_code == 200 and "must start with http://" in r.text and 'id="m-url-err"' in r.text
    assert TYPED not in r.text


async def test_unreachable_server_says_so_and_offers_another_try(site):
    site.app.state.plex_transport = httpx.MockTransport(unreachable)
    r = await site.post("/setup/connect/manual", data={"url": "http://192.0.2.10:32400", "token": TYPED})
    assert r.status_code == 200 and "Could not reach a Plex server at that address" in r.text
    assert "192.0.2.10:32400/" not in r.text and TYPED not in r.text
    # the same through the sign-in route: choosing a server that does not answer
    await site.post("/setup/connect/pin")
    await site.post("/setup/connect/check", data={"pin": "5", "code": "ABCD"})
    await site.post("/setup/connect/check", data={"pin": "5", "code": "ABCD"})
    await site.get("/setup/server")
    site.app.state.plex_transport = httpx.MockTransport(unreachable)
    r = await site.post("/setup/server", data={"uri": "http://192.0.2.10:32400"})
    assert r.status_code == 200 and "Could not reach a Plex server" in r.text and "Try again" in r.text
    clean(r)


async def test_server_page_without_a_sign_in_goes_back_to_connect(site):
    r = await site.get("/setup/server")
    assert r.status_code == 200 and "Step 1 of 5" in r.text and "Sign in with Plex" in r.text


async def test_plex_tv_down_shows_an_error_state(site):
    site.app.state.plextv_transport = httpx.MockTransport(unreachable)
    r = await site.post("/setup/connect/pin")
    assert r.status_code == 502 and "Could not reach plex.tv" in r.text


async def test_expired_pin_asks_to_start_again(site):
    r = await site.post("/setup/connect/check", data={"pin": "9", "code": "ABCD"})
    assert "expired" in r.text and "Sign in with Plex" in r.text


# ---- status ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("state", "reason", "title"), [
    ("running", "Nobody is watching, so indexing runs at full speed.", "Reading subtitles"),
    ("slowed", "1 stream is playing, so file reading is slowed.", "Slowed down: someone is watching"),
    ("slowed", "Could not see Plex playback, so reading is slowed.", "cannot see Plex playback"),
    ("paused", "Plex is transcoding a video, so indexing is paused.", "Paused for a transcode"),
    ("paused", "Quiet hours (22:00-06:30) are on, so only small downloads run.", "Quiet hours until 06:30"),
    ("paused", "3 streams are playing, so indexing is paused.", "Paused: someone is watching"),
    ("paused", "The crawler is turned off in the settings.", "Switched off"),
    ("paused", "Paused from the status page.", "Paused by you"),
    ("idle", "Nothing is waiting to be indexed.", "Idle"),
])
async def test_status_describes_each_indexer_state(site, state, reason, title):
    site.crawler.status_value = {**site.crawler.status_value, "state": state, "reason": reason}
    page = await site.get("/status")
    live = await site.get("/status/live")
    for r in (page, live):
        assert r.status_code == 200 and title in r.text and reason in r.text
    page_ok(page.text)
    assert "<h1" not in live.text and "<main" not in live.text      # a fragment


async def test_status_shows_coverage_cache_queue_versions_and_links(site):
    from plexiac.db import transaction
    con = site.app.state.con
    with transaction(con):
        lib = con.execute("INSERT INTO library(plex_key, title, kind) VALUES ('1', 'Harbor Films', 'movie')").lastrowid
    add_job_item(con, lib, "The Long Weekend", lane=None, state="indexed", source="sidecar")
    add_job_item(con, lib, "Second Shift", lane=None, state="none")
    add_job_item(con, lib, "Harbor Lights", lane=None, state="failed", track={"reason": "The file was not readable."})
    html = (await site.get("/status")).text
    assert "Harbor Films" in html and "Indexed" in html and "No subtitles" in html and "Could not be read" in html
    assert f"/status/coverage?library={lib}&amp;state=indexed" in html
    assert "Picture cache" in html and "Clear cache" in html and 'id="clear-cache"' in html
    assert "Encoder queue" in html and re.search(r"[0-9]+ running, [0-9]+ waiting", html)
    assert "Versions" in html and "FFmpeg" in html and 'href="/settings"' in html
    assert 'hx-trigger="every 5s"' in html
    assert "Harbor Lights" in html     # in the recent problems


async def test_status_with_no_libraries_has_an_empty_state(site):
    html = (await site.get("/status")).text
    assert "No libraries yet" in html and "Nothing has gone wrong" in html


async def test_pause_resume_and_sync_work_as_plain_forms_and_as_htmx(site):
    r = await site.post("/status/pause")
    assert r.status_code == 303 and r.headers["location"] == "/status?done=paused"
    page = await site.get("/status?done=paused")
    assert "Indexing is paused." in page.text and "Resume" in page.text
    r = await site.post("/status/resume", headers={"hx-request": "true"})
    assert r.status_code == 200 and "Indexing is running again." in r.text and "<html" not in r.text
    assert site.crawler.calls == ["pause", "resume"]
    r = await site.post("/status/sync")        # Plex is not set up: a plain message, not a crash
    assert r.status_code in (303, 400)


async def test_sync_now_starts_a_check(site):
    from plexiac.plex import connection
    connection.save(site.app.state.con, "http://192.0.2.10:32400", SERVER, {"name": "My Server"})
    r = await site.post("/status/sync", headers={"hx-request": "true"})
    assert r.status_code == 200 and ("checking Plex" in r.text or "already running" in r.text)


async def test_clear_cache_empties_it(site):
    r = await site.post("/status/cache/clear")
    assert r.status_code == 303 and r.headers["location"].endswith("done=cleared")
    assert "The picture cache is empty." in (await site.get(r.headers["location"])).text


async def test_coverage_list_pages(site):
    con = site.app.state.con
    with transaction(con):
        lib = con.execute("INSERT INTO library(plex_key, title, kind) VALUES ('1', 'Second Shift', 'show')").lastrowid
    for i in range(55):
        add_job_item(con, lib, f"Episode {i:02d}", lane=None, state="none", show="Second Shift")
    first = await site.get(f"/status/coverage?library={lib}&state=none")
    assert first.status_code == 200
    page_ok(first.text)
    assert "No subtitles" in first.text and "Showing 1 to 50." in first.text and "Episode 00" in first.text
    assert "page=2" in first.text and "rel=\"prev\"" not in first.text
    second = await site.get(f"/status/coverage?library={lib}&state=none&page=2")
    assert "Showing 51 to 55." in second.text and "Episode 54" in second.text and "rel=\"next\"" not in second.text and "rel=\"prev\"" in second.text
    assert (await site.get(f"/status/coverage?library={lib}&state=bogus")).status_code == 404
    assert (await site.get("/status/coverage?library=999&state=none")).status_code == 404
    empty = await site.get(f"/status/coverage?library={lib}&state=failed")
    assert "Nothing here" in empty.text


# ---- settings ----------------------------------------------------------------------------------------------------

async def test_settings_page_has_every_section_labelled(site):
    r = await site.get("/settings")
    html = clean(r)
    page_ok(html)
    for name in ("Appearance", "Plex", "Libraries", "Files", "Indexing", "Search", "Media"):
        assert f">{name}</h2>" in html
    # every input, select and textarea has a label that points at it (switches carry their own label)
    for tag in re.findall(r'<(?:input|select|textarea)\b[^>]*>', html):
        m = re.search(r'\sid="([^"]+)"', tag)
        if 'type="hidden"' in tag or 'type="radio"' in tag:
            continue
        if m is None:
            continue
        assert f'for="{m.group(1)}"' in html, tag
    assert "Applies after Plexiac restarts." in html
    assert "Quiet hours" in html and "Not connected" in html


SECTION_FORMS = {
    "appearance": ({"default_theme": "cobalt"}, {"default_theme": "cobalt"}),
    "indexing": ({"slow_at_streams": "2", "pause_at_streams": "4", "slow_readrate": "8", "idle_workers": "3",
                  "crawler_enabled": "1", "pause_on_transcode": "1", "qh_from_0": "22:00", "qh_to_0": "06:00"},
                 {"slow_at_streams": 2, "pause_at_streams": 4, "slow_readrate": 8, "idle_workers": 3, "pause_on_transcode": True,
                  "embedded_lane_enabled": False, "quiet_hours": ["22:00-06:00"]}),
    "search": ({"scene_gap_ms": "9.5", "near_distance": "20", "max_cue_span": "2", "sdh_mode": "strip"},
               {"scene_gap_ms": 9500, "near_distance": 20, "max_cue_span": 2, "strip_sdh": True, "prefer_sdh": False}),
    "media": ({"cache_cap_mb": "2000", "ffmpeg_workers": "2", "ffmpeg_threads": "3", "still_height": "480", "tonemap": "mobius",
               "clip_gif": "5", "clip_webp": "6", "clip_mp4": "15"},
              {"cache_cap_mb": 2000, "ffmpeg_workers": 2, "ffmpeg_threads": 3, "still_height": 480, "tonemap": "mobius",
               "auto_crop": False, "clip_max_s": {"gif": 5, "webp": 6, "mp4": 15}}),
    "files": ({"map_plex_0": "/plex/tv", "map_local_0": "/media/tv", "action": "save"}, {"path_mappings": [["/plex/tv", "/media/tv"]]}),
}


@pytest.mark.parametrize("section", list(SECTION_FORMS))
async def test_every_settings_section_saves(site, section):
    form, expected = SECTION_FORMS[section]
    r = await site.post(f"/settings/{section}", data=form)
    assert r.status_code == 303 and r.headers["location"] == f"/settings?saved={section}#sec-{section}"
    con = site.app.state.con
    for key, value in expected.items():
        assert settings.get(con, key) == value, key
    page = await site.get(f"/settings?saved={section}")
    assert "settings saved." in page.text or "saved." in page.text


async def test_htmx_save_returns_just_the_section(site):
    r = await site.post("/settings/search", data=SECTION_FORMS["search"][0], headers={"hx-request": "true"})
    assert r.status_code == 200 and "<html" not in r.text and "Search settings saved." in r.text
    assert 'data-announce="Search settings saved."' in r.text


@pytest.mark.parametrize(("section", "field", "value", "message"), [
    ("search", "scene_gap_ms", "99999", "must be between 0 and 3600 seconds"),
    ("search", "near_distance", "abc", "Enter a number."),
    ("search", "max_cue_span", "2.5", "Enter a whole number."),
    ("media", "ffmpeg_workers", "50", "must be between 1 and 8"),
    ("media", "clip_gif", "0", "must be between 1 and 60 seconds"),
    ("media", "tonemap", "neon", "Choose one of the options"),
    ("indexing", "pause_at_streams", "0", "must be between 1 and 50"),
])
async def test_bad_values_are_refused_beside_the_field_and_other_values_are_kept(site, section, field, value, message):
    form = dict(SECTION_FORMS[section][0])
    form[field] = value
    other = next(k for k in form if k != field and k != "action")
    typed = {"search": {"near_distance": "33"}, "media": {"still_height": "444"}, "indexing": {"idle_workers": "5"}}[section]
    typed = {k: v for k, v in typed.items() if k != field} or {other: form[other]}
    form.update(typed)
    before = settings.all(site.app.state.con)
    r = await site.post(f"/settings/{section}", data=form)
    assert r.status_code == 200, r.text
    assert message in r.text
    page_ok(r.text)
    # the message sits in the error paragraph that the bad field points at
    ids = re.findall(r'id="([^"]+-err)"', r.text)
    assert ids and any(re.search(r'aria-describedby="[^"]*' + re.escape(i), r.text) for i in ids)
    assert 'aria-invalid="true"' in r.text
    # the rest of what was typed is still in the form, and nothing was stored
    for k, v in typed.items():
        assert f'value="{v}"' in r.text or f'<option value="{v}" selected>' in r.text, k
    assert settings.all(site.app.state.con) == before
    htmx = await site.post(f"/settings/{section}", data=form, headers={"hx-request": "true"})
    assert htmx.status_code == 200 and message in htmx.text and "<html" not in htmx.text


async def test_quiet_hours_add_remove_and_reject_half_a_row(site):
    await site.post("/settings/indexing", data={**SECTION_FORMS["indexing"][0], "qh_from_1": "01:00", "qh_to_1": "02:00"})
    assert settings.get(site.app.state.con, "quiet_hours") == ["22:00-06:00", "01:00-02:00"]
    page = (await site.get("/settings")).text
    assert 'value="22:00"' in page and 'value="02:00"' in page
    data = {**SECTION_FORMS["indexing"][0], "qh_from_1": "01:00", "qh_to_1": "02:00", "qh_remove_0": "1"}
    await site.post("/settings/indexing", data=data)
    assert settings.get(site.app.state.con, "quiet_hours") == ["01:00-02:00"]
    bad = await site.post("/settings/indexing", data={**SECTION_FORMS["indexing"][0], "qh_from_0": "22:00", "qh_to_0": ""})
    assert bad.status_code == 200 and "Fill in both times" in bad.text and 'value="22:00"' in bad.text


async def test_mapping_rows_are_removable_and_a_half_row_is_refused(site):
    await site.post("/settings/files", data={"map_plex_0": "/a", "map_local_0": "/b", "map_plex_1": "/c", "map_local_1": "/d"})
    assert settings.get(site.app.state.con, "path_mappings") == [["/a", "/b"], ["/c", "/d"]]
    await site.post("/settings/files", data={"map_plex_0": "/a", "map_local_0": "/b", "map_remove_0": "1", "map_plex_1": "/c", "map_local_1": "/d"})
    assert settings.get(site.app.state.con, "path_mappings") == [["/c", "/d"]]
    bad = await site.post("/settings/files", data={"map_plex_0": "/c", "map_local_0": "/d", "map_plex_1": "", "map_local_1": ""})
    assert bad.status_code == 303      # an empty extra row is not an error
    half = await site.post("/settings/files", data={"map_plex_0": "", "map_local_0": "/d"})
    assert half.status_code == 200 and "Enter the folder Plex reports" in half.text and 'value="/d"' in half.text


async def test_files_test_reports_a_sample_name_only(site):
    c = site
    site.app.state.sync = {"running": False, "error": None, "stats": None}
    from plexiac.plex import sync as _s  # noqa: F401
    con = c.app.state.con
    with transaction(con):
        lib = con.execute("INSERT INTO library(plex_key, title, kind, locations) VALUES ('1', 'Harbor Films', 'movie', ?)",
                          ('["' + PLEX_FILES + '"]',)).lastrowid
    add_job_item(con, lib, "The Long Weekend", lane=None, file=f"{PLEX_FILES}/weekend.mkv")
    r = await c.post("/settings/files", data={"action": "test"})
    assert r.status_code == 303
    r = await c.post("/settings/files", data={"action": "test"}, headers={"hx-request": "true"})
    assert "weekend.mkv" in r.text and PLEX_FILES + "/weekend" not in r.text and "Cannot open the file" in r.text


async def test_libraries_section_toggles(site):
    con = site.app.state.con
    with transaction(con):
        a = con.execute("INSERT INTO library(plex_key, title, kind) VALUES ('1', 'Harbor Films', 'movie')").lastrowid
        b = con.execute("INSERT INTO library(plex_key, title, kind) VALUES ('2', 'Second Shift', 'show')").lastrowid
    page = (await site.get("/settings")).text
    assert "Harbor Films" in page and page.count("role=\"switch\"") >= 2
    r = await site.post("/settings/libraries", data={f"lib_{b}": "1"})
    assert r.status_code == 303
    assert [row[0] for row in con.execute("SELECT enabled FROM library ORDER BY id")] == [0, 1]
    assert a


async def test_plex_section_and_disconnect(site):
    from plexiac.plex import connection
    connection.save(site.app.state.con, "http://192.0.2.10:32400", SERVER, {"name": "My Server", "version": "1.2.3"})
    html = clean(await site.get("/settings"))
    assert "My Server" in html and "1.2.3" in html and "Reconnect" in html and 'id="disconnect"' in html
    r = await site.post("/settings/plex/disconnect")
    assert r.status_code == 303 and r.headers["location"] == "/setup/connect"
    assert (await site.get("/api/plex/state")).json()["configured"] is False
    assert "Not connected" in (await site.get("/settings")).text


async def test_unknown_section_is_404_and_pages_leak_no_token(site):
    assert (await site.post("/settings/nonsense", data={})).status_code == 404
    assert (await site.post("/settings/plex", data={})).status_code == 404
    site.app.state.plex_transport = httpx.MockTransport(FakePlexServer(ACCOUNT))
    await site.post("/setup/connect/manual", data={"url": "http://192.0.2.10:32400", "token": ACCOUNT})
    for path in ("/setup", "/setup/connect", "/setup/libraries", "/setup/files", "/setup/start", "/status", "/status/live", "/settings"):
        r = await site.get(path)
        assert ACCOUNT not in r.text


@pytest.mark.parametrize("path", ["/setup/connect", "/status", "/settings"])
async def test_form_pages_keep_the_origin_header_on_same_site_posts(site, path):
    """Chromium sends `Origin: null` for a form POST under `Referrer-Policy: no-referrer`, which the origin guard
    refuses. These pages relax the policy to same-origin so their plain forms work."""
    assert '<meta name="referrer" content="same-origin">' in (await site.get(path)).text


async def test_setup_pages_only_show_what_is_stored(site):
    """S4: loading a setup page never calls Plex and never opens a media file; the buttons are POSTs."""
    c = site
    await c.post("/setup/connect/pin")
    form = {"pin": "5", "code": "ABCD"}
    await c.post("/setup/connect/check", data=form)
    await c.post("/setup/connect/check", data=form)
    await c.get("/setup/server")
    chosen = await c.post("/setup/server", data={"uri": "http://192.0.2.10:32400"})
    assert chosen.status_code == 303                       # choosing the server fetched the libraries
    con = c.app.state.con
    assert con.execute("SELECT COUNT(*) FROM library").fetchone()[0] == 2

    def forbidden(*a, **k):
        raise AssertionError("a page load reached Plex")
    real_factory = c.app.state.client_factory
    c.app.state.client_factory = forbidden
    con.execute("DELETE FROM library")
    empty = await c.get("/setup/libraries")
    assert empty.status_code == 200 and "Refresh from Plex" in empty.text
    assert con.execute("SELECT COUNT(*) FROM library").fetchone()[0] == 0     # a GET did not rewrite the table
    c.app.state.client_factory = real_factory
    r = await c.post("/setup/libraries/refresh")
    assert r.status_code == 303 and r.headers["location"] == "/setup/libraries"
    assert con.execute("SELECT COUNT(*) FROM library").fetchone()[0] == 2
    shown = await c.get("/setup/libraries")
    assert "Refresh from Plex" in shown.text and shown.text.count('name="lib_') == 2
    con.execute("UPDATE library SET enabled = 1, path_ok = NULL")
    before = con.execute("SELECT id, path_ok FROM library ORDER BY id").fetchall()
    from plexiac.plex import pathreport
    real_report = pathreport.report
    pathreport.report = forbidden
    try:
        page = await c.get("/setup/files")
        assert page.status_code == 200 and "Test the files" in page.text
    finally:
        pathreport.report = real_report
    assert con.execute("SELECT id, path_ok FROM library ORDER BY id").fetchall() == before
    for path in ("/setup/libraries/refresh", "/setup/files/test"):
        assert (await c.get(path)).status_code == 405


async def test_a_bad_theme_is_refused_beside_the_select_and_nothing_is_stored(site):
    before = settings.all(site.app.state.con)
    r = await site.post("/settings/appearance", data={"default_theme": "nope"})
    assert r.status_code == 200 and "Choose one of the options" in r.text
    page_ok(r.text)
    assert settings.all(site.app.state.con) == before


async def test_the_appearance_select_offers_every_theme(site):
    from plexiac.web.themes import THEMES
    html = (await site.get("/settings")).text
    for theme in THEMES:
        assert f'<option value="{theme.id}"' in html, theme.id
