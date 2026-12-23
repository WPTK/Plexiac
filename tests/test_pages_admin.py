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
from plexiac.media.context import HwDecode
from test_crawler_support import add_item as add_job_item
from test_web_server import ACCOUNT, SECRETS, SERVER, TYPED, FakePlexServer, FakePlexTv, build, cfg, unreachable  # noqa: F401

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
        self.status_value = {"state": "running", "reason": "Reading at full speed.",
                             "current": {"item_id": 1, "title": "Harbor Lights"}, "items_per_minute": 4.5, "errors": 0}
        self.calls = []
        self.held = None

    async def run(self):
        import asyncio
        await asyncio.sleep(3600)

    def status(self):
        return self.status_value

    def pause(self, reason=None):
        if reason is None:
            self.calls.append("pause")      # a person's pause; the server's own hold (a reason) is kept apart
        else:
            self.held = reason
        reason = reason or "Paused from the status page."
        self.status_value = {**self.status_value, "state": "paused", "reason": reason}

    def resume(self):
        self.calls.append("resume")
        self.status_value = {**self.status_value, "state": "running", "reason": "Reading at full speed."}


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
    assert "1 of 5" in html


async def test_whole_wizard_with_posts_only(site):
    c = site
    # 1. connect with the PIN
    r = await c.post("/setup/connect/pin")
    assert r.status_code == 303
    page = await c.get(r.headers["location"])
    assert "ABCD" in page.text and "https://plex.tv/link" in page.text and 'target="_blank"' in page.text
    assert page.text.count("btn main") == 1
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
    assert html.count("btn main") == 1
    assert "2 of 5" in html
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
    assert "Test files" in html and "weekend.mkv" not in html      # a page load tests nothing
    tested = await c.post("/setup/files/test")
    assert tested.status_code == 303 and tested.headers["location"] == "/setup/files"
    r = await c.get("/setup/files")
    html = clean(r)
    page_ok(html)
    assert "weekend.mkv" in html and PLEX_FILES + "/weekend" not in html      # the file name only
    assert "Cannot open" in html and "Folder in Plex" in html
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
    assert "Can open" in r.text and "Cannot open" not in r.text
    assert (await c.get("/api/setup")).json() == {"step": "done"}
    assert (await c.get("/setup")).headers["location"] == "/setup/start"
    # 5. start
    r = await c.get("/setup/start")
    html = clean(r)
    page_ok(html)
    assert "Harbor Films" in html and "Start reading" in html and "5 of 5" in html
    assert c.crawler.held == "Waiting for you to press Start reading in setup." and "resume" not in c.crawler.calls
    assert not settings.reading_started(c.app.state.con)
    r = await c.post("/setup/start")
    assert r.status_code == 303 and r.headers["location"].startswith("/status")
    assert "resume" in c.crawler.calls and settings.reading_started(c.app.state.con)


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
    assert r.status_code == 200 and "1 of 5" in r.text and "Sign in to Plex" in r.text


async def test_plex_tv_down_shows_an_error_state(site):
    site.app.state.plextv_transport = httpx.MockTransport(unreachable)
    r = await site.post("/setup/connect/pin")
    assert r.status_code == 502 and "Could not reach plex.tv" in r.text


async def test_expired_pin_asks_to_start_again(site):
    r = await site.post("/setup/connect/check", data={"pin": "9", "code": "ABCD"})
    assert "expired" in r.text and "Sign in to Plex" in r.text


# ---- status ------------------------------------------------------------------------------------------------------

def add_library(con, title="Harbor Films", kind="movie") -> int:
    with transaction(con):
        return con.execute("INSERT INTO library(plex_key, title, kind) VALUES (?, ?, ?)", (title, title, kind)).lastrowid


@pytest.mark.parametrize(("state", "reason", "title"), [
    ("running", "Reading at full speed.", "Reading subtitles"),
    ("slowed", "Reading slowly while Plex is playing.", "Reading slowly while Plex is playing"),
    ("slowed", "Reading slowly while the machine is busy.", "Reading slowly while the machine is busy"),
    ("paused", "The crawler is turned off in the settings.", "Switched off"),
    ("paused", "Paused from the status page.", "Paused by you"),
    ("idle", "Nothing is waiting to be indexed.", "Idle"),
    ("slowed", "Reading slowly while Plex is out of sight.", "Reading slowly while Plex is out of sight"),
])
async def test_status_details_describe_each_indexer_state(site, state, reason, title):
    con = site.app.state.con
    add_job_item(con, add_library(con), "Waiting", lane=None, state="pending")
    site.crawler.status_value = {**site.crawler.status_value, "state": state, "reason": reason}
    page = await site.get("/status")
    details = await site.get("/status/details")
    for r in (page, details):
        assert r.status_code == 200 and title in r.text
        if state != "slowed":
            assert (reason in r.text) is (title != "Paused by you")
    if state == "slowed":      # the full sentence leads the page; the Reading row of the details shows it as a title, with no stop
        assert f'<p class="lead">{reason} 0 of 1 titles are searchable.</p>' in page.text
        assert title in details.text and reason not in details.text
    for text in ("Quiet hours", "Slowed down:", "someone is watching", "streams", "indexing is paused"):
        assert text not in page.text + details.text
    page_ok(page.text)
    assert "<h1" not in details.text and "<main" not in details.text      # a fragment
    assert "<details" in page.text and "<details open" not in page.text   # closed, and it holds the numbers


@pytest.mark.parametrize(("reason", "sentence"), [
    ("Reading slowly while Plex is playing.", "Reading slowly while Plex is playing."),
    ("Reading slowly while the machine is busy.", "Reading slowly while the machine is busy."),
    ("Reading slowly while Plex is out of sight.", "Reading slowly while Plex is out of sight."),
])
async def test_status_says_why_reading_is_slow_in_the_lead_sentence(site, reason, sentence):
    con = site.app.state.con
    add_job_item(con, add_library(con), "Waiting", lane=None, state="pending")
    site.crawler.status_value = {**site.crawler.status_value, "state": "slowed", "reason": reason}
    for path in ("/status", "/status/live"):
        text = (await site.get(path)).text
        assert f'<p class="lead">{sentence} 0 of 1 titles are searchable.</p>' in text
        assert "Still reading subtitles" not in text and "Pause</button>" in text


async def test_paused_by_you_does_not_repeat_the_reason(site):
    site.crawler.status_value = {**site.crawler.status_value, "state": "paused", "reason": "Paused from the status page."}
    text = (await site.get("/status/details")).text
    assert "Paused by you" in text and "status page" not in text


async def test_status_opens_with_one_sentence_a_bar_and_the_reasons_as_links(site):
    con = site.app.state.con
    lib = add_library(con)
    add_job_item(con, lib, "The Long Weekend", lane=None, state="indexed", source="sidecar")
    for n in range(3):
        add_job_item(con, lib, f"Waiting {n}", lane=None, state="pending")
    add_job_item(con, lib, "Second Shift", lane=None, state="none")
    add_job_item(con, lib, "Harbor Lights", lane=None, state="failed", track={"reason": "The file was not readable."})
    html = (await site.get("/status")).text
    page_ok(html)
    assert "Still reading subtitles. 1 of 6 titles are searchable." in html
    assert '<progress max="6" value="1"' in html and "16%" in html
    assert ">Pause</button>" in html and html.count("btn main") == 0
    assert html.index("Still reading") < html.index("Find a title") < html.index("3 titles not read yet") < html.index("<details")
    assert "1 title has no subtitles" in html and "1 title could not be read" in html
    assert 'href="/status/coverage?state=pending"' in html
    for word in ("Indexed", "Library coverage", "Recent problems", "Versions", "Sync now"):
        assert word not in html
    assert "Harbor Lights" in html and "FFmpeg" in html          # the failed item and the version sit inside Details
    assert 'hx-trigger="every 5s"' in html


async def test_current_names_the_plain_title_and_the_reader_title_when_both_are_running(site):
    assert "<dd>Harbor Lights</dd>" in (await site.get("/status")).text
    site.app.state.crawler.status_value = {**site.app.state.crawler.status_value, "also_reading": "Silent Reel"}
    html = (await site.get("/status")).text
    assert "<dd>Harbor Lights and Silent Reel</dd>" in html


async def test_the_refresh_carries_the_reasons_so_they_follow_the_sentence(site):
    con = site.app.state.con
    lib = add_library(con)
    add_job_item(con, lib, "The Long Weekend", lane=None, state="indexed", source="sidecar")
    assert 'id="reasons"' in (await site.get("/status")).text
    live = (await site.get("/status/live")).text
    assert 'id="reasons" hx-swap-oob="innerHTML"' in live and "not read yet" not in live
    add_job_item(con, lib, "Waiting", lane=None, state="pending")
    for r in (await site.get("/status/live"), await site.post("/status/pause", headers={"hx-request": "true"})):
        assert 'id="reasons" hx-swap-oob="innerHTML"' in r.text and "1 title not read yet" in r.text


async def test_the_two_refreshes_can_run_at_the_same_time(site):
    import asyncio
    add_job_item(site.app.state.con, add_library(site.app.state.con), "Waiting", lane=None, state="pending")
    answers = await asyncio.gather(*[site.get(path) for _ in range(30) for path in ("/status/live", "/status/details")])
    assert [r.status_code for r in answers] == [200] * 60


async def test_status_lead_when_everything_is_searchable_or_nothing_is_there(site):
    assert "No titles yet." in (await site.get("/status")).text
    con = site.app.state.con
    lib = add_library(con)
    add_job_item(con, lib, "The Long Weekend", lane=None, state="indexed", source="sidecar")
    html = (await site.get("/status")).text
    assert "Everything is searchable." in html and ">Pause</button>" not in html and "<ul class=\"facts\">" not in html


async def test_status_says_paused_and_offers_resume_after_pause(site):
    con = site.app.state.con
    lib = add_library(con)
    add_job_item(con, lib, "Waiting", lane=None, state="pending")
    r = await site.post("/status/pause")
    assert r.status_code == 303 and r.headers["location"] == "/status?done=paused"
    page = await site.get("/status?done=paused")
    assert "Paused." in page.text and ">Resume</button>" in page.text and 'data-announce="Paused."' in page.text
    r = await site.post("/status/resume", headers={"hx-request": "true"})
    assert r.status_code == 200 and 'data-announce="Reading again."' in r.text and "<html" not in r.text
    assert "Still reading subtitles." in r.text and ">Pause</button>" in r.text
    assert site.crawler.calls == ["pause", "resume"]


async def test_sync_works_as_a_plain_form_and_as_htmx(site):
    r = await site.post("/status/sync")        # Plex is not set up: a plain message, not a crash
    assert r.status_code in (303, 400)
    from plexiac.plex import connection
    connection.save(site.app.state.con, "http://192.0.2.10:32400", SERVER, {"name": "My Server"})
    r = await site.post("/status/sync", headers={"hx-request": "true"})
    assert r.status_code == 200 and ("Syncing with Plex." in r.text or "Already syncing." in r.text)


async def test_empty_the_cache_needs_no_confirmation(site):
    page = (await site.get("/status")).text
    assert "<dialog" not in page and 'id="btn-clear"' in page and "Clear cache" in page
    r = await site.post("/status/cache/clear")
    assert r.status_code == 303 and r.headers["location"].endswith("done=cleared")
    assert "Cache cleared." in (await site.get(r.headers["location"])).text


async def test_find_a_title_says_why_each_title_is_or_is_not_searchable(site):
    con = site.app.state.con
    films = add_library(con)
    shows = add_library(con, "Second Shift", "show")
    add_job_item(con, films, "The Long Weekend", lane=None, state="indexed", source="sidecar")
    add_job_item(con, films, "Long Island Story", lane=None, state="pending")
    add_job_item(con, films, "Long Silence", lane=None, state="bitmap")
    add_job_item(con, shows, "Pilot", lane=None, state="foreign", show="The Long Night")
    add_job_item(con, films, "Gone Long", lane=None, state="none", gone=1)
    add_job_item(con, films, "Longest", lane=None, state="failed")
    add_job_item(con, films, "Unrelated", lane=None, state="none")
    r = await site.get("/status/title", params={"q": "long"})
    assert r.status_code == 200 and "<html" not in r.text and "<h1" not in r.text
    for name, why in (("The Long Weekend", "Searchable"), ("Long Island Story", "Not read yet"),
                      ("Long Silence", "Picture subtitles only"), ("The Long Night", "Other language only"),
                      ("Longest", "Could not be read")):
        assert name in r.text and why in r.text, name
    assert "Gone Long" not in r.text and "Unrelated" not in r.text
    assert r.text.index("Long Island Story") < r.text.index("The Long Weekend")      # names that start with it come first
    assert (await site.get("/status/title", params={"q": "zzz"})).text.count("No match.") == 2
    assert (await site.get("/status/title", params={"q": "  "})).text.strip() == ""
    # without script the same box is a form that comes back to the page
    page = await site.get("/status", params={"q": "silence"})
    assert "Long Silence" in page.text and 'value="silence"' in page.text and "Picture subtitles only" in page.text


async def test_find_a_title_lists_eight_at_most_and_treats_wildcards_as_text(site):
    con = site.app.state.con
    lib = add_library(con)
    for n in range(12):
        add_job_item(con, lib, f"Episode {n:02d}", lane=None, state="pending")
    add_job_item(con, lib, "100% Real", lane=None, state="pending")
    assert (await site.get("/status/title", params={"q": "episode"})).text.count("Not read yet") == 8
    only = await site.get("/status/title", params={"q": "100%"})
    assert "100% Real" in only.text and "Episode" not in only.text
    assert "Episode" not in (await site.get("/status/title", params={"q": "_"})).text


async def test_find_a_title_skips_a_library_that_is_turned_off(site):
    """Search, the counts and the coverage list leave a turned-off library out; so does Find a title."""
    con = site.app.state.con
    on, off = add_library(con), add_library(con, "Concerts")
    add_job_item(con, on, "Lights Out", lane=None, state="indexed")
    add_job_item(con, off, "Lights Down", lane=None, state="indexed")
    with transaction(con):
        con.execute("UPDATE library SET enabled = 0 WHERE id = ?", (off,))
    r = await site.get("/status/title", params={"q": "lights"})
    assert "Lights Out" in r.text and "Lights Down" not in r.text


async def test_find_a_title_reads_the_item_table_only(site):
    """No scan of the lines: the query touches no table but item."""
    from plexiac.web import pages_admin
    con = site.app.state.con
    add_job_item(con, add_library(con), "The Long Weekend", lane=None, state="indexed")
    touched: set[str] = set()

    def authorizer(action, table, *_):
        if action == 20 and table:      # SQLITE_READ
            touched.add(table)
        return 0
    con.set_authorizer(authorizer)
    try:
        found = pages_admin._find_titles(con, "weekend")
    finally:
        con.set_authorizer(None)
    assert [f["name"] for f in found] == ["The Long Weekend"]
    assert touched == {"item", "library"}


async def test_coverage_list_pages(site):
    con = site.app.state.con
    lib = add_library(con, "Second Shift", "show")
    for i in range(55):
        add_job_item(con, lib, f"Episode {i:02d}", lane=None, state="none", show="Second Shift")
    for path in (f"/status/coverage?library={lib}&state=none", "/status/coverage?state=none"):
        first = await site.get(path)
        assert first.status_code == 200
        page_ok(first.text)
        assert "No subtitles" in first.text and "Episode 00" in first.text and 'href="/status"' in first.text
        assert "page=2" in first.text and 'rel="prev"' not in first.text
        second = await site.get(path + "&page=2")
        assert "Episode 54" in second.text and 'rel="next"' not in second.text and 'rel="prev"' in second.text
    assert (await site.get(f"/status/coverage?library={lib}&state=bogus")).status_code == 404
    assert (await site.get("/status/coverage?library=999&state=none")).status_code == 404
    assert (await site.get("/status/coverage?state=indexed")).status_code == 404
    assert (await site.get("/status/coverage?library=1")).headers["location"] == "/status"
    empty = await site.get(f"/status/coverage?library={lib}&state=failed")
    assert "Nothing here." in empty.text


async def test_coverage_of_all_libraries_skips_a_library_that_is_turned_off(site):
    con = site.app.state.con
    on, off = add_library(con), add_library(con, "Concerts")
    add_job_item(con, on, "Shown", lane=None, state="none")
    add_job_item(con, off, "Hidden", lane=None, state="none")
    with transaction(con):
        con.execute("UPDATE library SET enabled = 0 WHERE id = ?", (off,))
    html = (await site.get("/status/coverage?state=none")).text
    assert "Shown" in html and "Hidden" not in html
    assert "1 title has no subtitles" in (await site.get("/status")).text


# ---- settings ----------------------------------------------------------------------------------------------------

async def test_settings_holds_six_things_each_with_its_current_value(site):
    from plexiac.plex import connection
    from plexiac.subtitles.langs import NAMES
    from plexiac.web.themes import THEMES
    con = site.app.state.con
    add_library(con)
    add_library(con, "Second Shift", "show")
    connection.save(con, "http://192.0.2.10:32400", SERVER, {"name": "My Server", "version": "1.2.3"})
    html = clean(await site.get("/settings"))
    page_ok(html)
    for name in ("Plex", "Libraries", "Reading subtitles", "Languages", "More ways to read", "Storage", "Look", "Web address"):
        assert f">{name}</h2>" in html
    assert html.count("<h2") == 8
    assert "My Server" in html and ">Change</button>" in html
    assert html.count('role="switch"') == 2 + len(NAMES) + 3 and html.count(" checked") == 3   # two libraries and English; readers off
    assert re.search(r'id="pace-normal"[^>]*aria-pressed="true"', html)
    assert re.search(r'id="size-5000"[^>]*aria-pressed="true"', html) and 'id="size-other"' not in html   # the default is the first choice
    assert re.search(r"<p[^>]*>When Saved is full, the oldest pieces are removed\.</p>", html)
    assert len(THEMES) == 24 == html.count('class="sw"')
    assert re.search(r'id="theme-amber"[^>]*aria-pressed="true"', html)
    for t in THEMES:
        assert f'data-theme="{t.id}"' in html and f'<span class="nm">{t.name}</span>' in html
    assert "0 of 0 titles searchable" in html and 'href="/status"' in html
    assert "btn main" not in html and ">Save<" not in re.sub(r"<noscript>.*?</noscript>", "", html, flags=re.S)
    for old in ("Indexing", "Search", "Media", "Appearance", "Files", "restart"):
        assert old not in html


async def test_every_control_on_settings_and_status_has_a_name(site):
    """Each switch sits in a label that names it; the find box has a label; icon-free buttons carry their words."""
    con = site.app.state.con
    add_job_item(con, add_library(con, "Harbor Films"), "A", lane=None, state="pending")
    settings_html = (await site.get("/settings")).text
    assert re.search(r'<label for="slib-\d+"><span>Harbor Films</span>', settings_html)
    assert settings_html.count('role="switch"') == settings_html.count('<label for="slib-') + settings_html.count('<label for="rd-') + settings_html.count('<label for="lang-')
    status_html = (await site.get("/status")).text
    assert re.search(r'<label class="field"><span class="vh">Find a title</span>\s*<input[^>]*id="find-q"', status_html)
    assert '<progress max=' in status_html and 'aria-label="Searchable"' in status_html


@pytest.mark.parametrize(("path", "data", "stored"), [
    ("/settings/libraries", {"lib_1": "1"}, None), ("/settings/reading", {"pace": "gentle"}, ("reading_pace", "gentle")),
    ("/settings/storage", {"size": "10000"}, ("saved_cap_mb", 10000)), ("/settings/look", {"theme": "mint"}, ("default_theme", "mint")),
    ("/status/pause", {}, None),
])
async def test_a_post_from_another_site_is_refused_and_a_same_site_one_is_kept(site, path, data, stored):
    con = site.app.state.con
    assert add_library(con, "Harbor Films") == 1
    con.execute("UPDATE library SET enabled = 0 WHERE id = 1")
    con.commit()
    before = settings.all(con)
    r = await site.post(path, data=data, headers={"origin": "http://evil.example"})
    assert r.status_code == 403
    assert settings.all(con) == before and site.crawler.calls == []
    assert con.execute("SELECT enabled FROM library WHERE id = 1").fetchone()[0] == 0
    r = await site.post(path, data=data, headers={"hx-request": "true"})                  # the control: the same post from this site
    assert r.status_code == 200
    if stored:
        assert settings.all(con)[stored[0]] == stored[1]
    elif path == "/settings/libraries":
        assert con.execute("SELECT enabled FROM library WHERE id = 1").fetchone()[0] == 1
    else:
        assert site.crawler.calls == ["pause"]


async def _sign_in(c):
    await c.post("/setup/connect/pin")
    for _ in range(2):
        await c.post("/setup/connect/check", data={"pin": "5", "code": "ABCD"})


async def test_the_other_status_posts_refuse_another_site_and_work_from_this_one(site):
    evil = {"origin": "http://evil.example"}
    same = {"hx-request": "true"}
    # resume
    assert (await site.post("/status/resume", headers=evil)).status_code == 403 and site.crawler.calls == []
    assert (await site.post("/status/resume", headers=same)).status_code == 200 and site.crawler.calls == ["resume"]
    # sync
    assert (await site.post("/status/sync", headers=evil)).status_code == 403 and not site.app.state.sync["running"]
    assert (await site.post("/status/sync", headers=same)).status_code == 200
    # empty the cache
    assert (await site.post("/status/cache/clear", headers=evil)).status_code == 403
    assert (await site.post("/status/cache/clear", headers=same)).status_code == 200


async def test_disconnect_and_choosing_a_server_refuse_another_site_and_work_from_this_one(site):
    from plexiac.plex import connection
    con = site.app.state.con
    evil = {"origin": "http://evil.example"}
    connection.save(con, "http://192.0.2.10:32400", SERVER, {"name": "My Server"})
    assert (await site.post("/settings/plex/disconnect", headers=evil)).status_code == 403
    assert connection.resolve(site.cfg, con) is not None
    assert (await site.post("/settings/plex/disconnect")).status_code == 303
    assert connection.resolve(site.cfg, con) is None
    await _sign_in(site)
    await site.get("/setup/server")                                     # lists the servers the choice is checked against
    uri = {"uri": "http://192.0.2.10:32400"}
    assert (await site.post("/setup/server", data=uri, headers=evil)).status_code == 403
    assert connection.resolve(site.cfg, con) is None and con.execute("SELECT COUNT(*) FROM library").fetchone()[0] == 0
    r = await site.post("/setup/server", data=uri)
    assert r.status_code == 303 and r.headers["location"] == "/setup/libraries"
    assert con.execute("SELECT COUNT(*) FROM library").fetchone()[0] == 2


def _one_server(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/v2/resources":
        return httpx.Response(200, json=[{"name": "My Server", "provides": "server", "owned": True, "clientIdentifier": "m1",
                                          "accessToken": SERVER, "connections": [{"uri": "http://192.0.2.10:32400", "local": True}]}])
    return FakePlexTv()(request)


async def test_a_single_server_with_one_address_skips_the_server_step(site):
    await _sign_in(site)
    site.app.state.plextv_transport = httpx.MockTransport(_one_server)
    back = await site.get("/setup/server?pick=1")                       # the arrow on the next step comes back here
    assert back.status_code == 200 and "My Server" in back.text
    r = await site.get("/setup/server")
    assert r.status_code == 303 and r.headers["location"] == "/setup/libraries"
    assert (await site.get("/api/setup")).json() == {"step": "libraries"}


async def test_several_servers_keep_the_server_step_and_an_unreachable_one_shows_its_error(site):
    await _sign_in(site)
    r = await site.get("/setup/server")
    assert r.status_code == 200 and "Shared Box" in r.text
    site.app.state.plextv_transport = httpx.MockTransport(_one_server)
    site.app.state.plex_transport = httpx.MockTransport(unreachable)
    r = await site.get("/setup/server")
    assert r.status_code == 200 and "Could not reach a Plex server" in r.text


async def test_the_find_a_title_answer_is_read_only(site):
    assert (await site.post("/status/title", data={"q": "a"})).status_code == 405
    assert (await site.get("/status/title", params={"q": "a"})).status_code == 200


async def test_the_details_hold_the_cache_the_saved_store_the_workers_and_the_versions(site):
    from types import SimpleNamespace

    class Cache:
        def usage(self):
            return {"bytes": 1_048_576, "cap": 5_000_000_000, "entries": 3}

    class Runner:
        def stats(self):
            return {"running": 2, "waiting": 4}
    site.app.state.media = SimpleNamespace(cache=Cache(), runner=Runner(), hw=HwDecode())
    add_job_item(site.app.state.con, add_library(site.app.state.con), "Waiting", lane=None, state="pending")
    try:
        details = (await site.get("/status/details")).text
    finally:
        site.app.state.media = None                         # the fake has no shutdown to run
    assert re.search(r"<dt>Cache</dt><dd[^>]*>1\.0 MB of 5\.0 GB, 3 frames</dd>", details), details
    assert re.search(r"<dt>Saved</dt><dd[^>]*>[^<]* of [^<]*, \d+ saved</dd>", details), details
    assert re.search(r"<dt>Making</dt><dd[^>]*>2 running, 4 waiting</dd>", details), details
    assert 'id="btn-sync"' in details and 'id="btn-clear"' in details and "Clear cache" in details
    for row in ("Plexiac", "Python", "SQLite", "FFmpeg"):
        assert f"<dt>{row}</dt>" in details
    for banned in ("Pictures", "picture", "items"):
        assert banned not in details


@pytest.mark.parametrize(("usable", "words"), [(True, "Vulkan tone mapping"),
                                                (False, "Basic conversion, colours may be off")])
async def test_the_details_say_which_path_dolby_vision_5_takes(site, usable, words):
    from types import SimpleNamespace

    class Cache:
        def usage(self):
            return {"bytes": 0, "cap": 1, "entries": 0}

    class Runner:
        def stats(self):
            return {}
    site.app.state.media = SimpleNamespace(cache=Cache(), runner=Runner(), dv5_placebo=usable, hw=HwDecode())
    try:
        details = (await site.get("/status/details")).text
    finally:
        site.app.state.media = None
    assert f"<dt>Dolby colour</dt><dd>{words}</dd>" in details


@pytest.mark.parametrize(("hw", "words"), [
    (HwDecode(), "Processor"),
    (HwDecode("/dev/dri/renderD128", present=True), "Graphics card, with the processor for files it cannot read"),
    (HwDecode(present=True), "Processor, because the graphics card did not work"),
    (HwDecode(present=True, failed=True), "Processor, because the graphics card failed and was switched off")])
async def test_the_details_say_what_decodes_video(site, hw, words):
    from types import SimpleNamespace

    class Cache:
        def usage(self):
            return {"bytes": 0, "cap": 1, "entries": 0}

    class Runner:
        def stats(self):
            return {}
    site.app.state.media = SimpleNamespace(cache=Cache(), runner=Runner(), dv5_placebo=False, hw=hw)
    try:
        details = (await site.get("/status/details")).text
    finally:
        site.app.state.media = None
    assert f"<dt>Decoding</dt><dd>{words}</dd>" in details


async def test_settings_count_links_to_status(site):
    con = site.app.state.con
    lib = add_library(con)
    add_job_item(con, lib, "A", lane=None, state="indexed")
    add_job_item(con, lib, "B", lane=None, state="pending")
    assert '<a href="/status">1 of 2 titles searchable</a>' in (await site.get("/settings")).text


async def test_reading_subtitles_is_gentle_normal_or_fast(site):
    con = site.app.state.con
    html = (await site.get("/settings")).text
    assert [m for m in re.findall(r'id="pace-(\w+)"[^>]*aria-pressed="(\w+)"', html)] == [
        ("gentle", "false"), ("normal", "true"), ("fast", "false")]
    assert ">Gentle</button>" in html and ">Normal</button>" in html and ">Fast</button>" in html
    for gone in ("Any time", "At night", "when-night", "Reading starts again"):
        assert gone not in html
    r = await site.post("/settings/reading", data={"pace": "fast"})
    assert r.status_code == 303 and r.headers["location"] == "/settings?saved=reading#sec-reading"
    assert settings.get(con, "reading_pace") == "fast"
    page = await site.get(r.headers["location"].split("#")[0])
    assert re.search(r'id="pace-fast"[^>]*aria-pressed="true"', page.text) and "Reading pace saved." in page.text
    assert page.text.count('<p class="note">Reading pace saved.</p>') == 1        # said once, beside the heading it belongs to
    htmx = await site.post("/settings/reading", data={"pace": "gentle"}, headers={"hx-request": "true"})
    assert 'data-announce="Reading pace saved."' in htmx.text and re.search(r'id="pace-gentle"[^>]*aria-pressed="true"', htmx.text)
    assert '<p class="note">Reading pace saved.</p>' in htmx.text
    assert "<html" not in htmx.text and settings.get(con, "reading_pace") == "gentle"


async def test_the_pace_section_has_no_sentence_under_the_control(site):
    html = (await site.get("/settings")).text
    section = html[html.index('id="sec-reading"'):html.index("</section>", html.index('id="sec-reading"'))]
    assert len(re.findall(r"<p[ >]", section)) == 1 and "titles searchable" in section      # only the count link


async def test_a_stored_pace_from_the_api_shows_as_pressed(site):
    await site.put("/api/settings", json={"reading_pace": "fast"})
    assert re.search(r'id="pace-fast"[^>]*aria-pressed="true"', (await site.get("/settings")).text)


async def test_storage_is_five_ten_or_twenty_gb_and_another_stored_size_is_kept(site):
    con = site.app.state.con
    for mb in (5000, 10000, 20000):
        r = await site.post("/settings/storage", data={"size": str(mb)})
        assert r.status_code == 303 and settings.get(con, "saved_cap_mb") == mb
    html = (await site.get("/settings")).text
    assert re.search(r'id="size-20000"[^>]*aria-pressed="true"', html) and "size-other" not in html
    await site.put("/api/settings", json={"saved_cap_mb": 7500})
    html = (await site.get("/settings")).text
    assert re.search(r'id="size-other"[^>]*aria-pressed="true"[^>]*>7.5 GB<', html)
    await site.post("/settings/storage", data={"size": "other"})
    assert settings.get(con, "saved_cap_mb") == 7500


async def test_look_saves_the_household_theme_and_the_page_wears_it(site):
    r = await site.post("/settings/look", data={"theme": "cobalt"})
    assert r.status_code == 303
    assert settings.get(site.app.state.con, "default_theme") == "cobalt"
    html = (await site.get("/settings")).text
    assert '<html lang="en" data-theme="cobalt">' in html and re.search(r'id="theme-cobalt"[^>]*aria-pressed="true"', html)
    assert '<html lang="en" data-theme="cobalt">' in (await site.get("/status")).text


@pytest.mark.parametrize(("section", "field", "value"), [
    ("reading", "pace", "weekends"), ("reading", "pace", ""), ("reading", "pace", "any"), ("storage", "size", "123"), ("storage", "size", "abc"),
    ("look", "theme", "neon"), ("look", "theme", ""),
])
async def test_a_choice_that_is_not_offered_is_refused_and_nothing_is_stored(site, section, field, value):
    before = settings.all(site.app.state.con)
    r = await site.post(f"/settings/{section}", data={field: value})
    assert r.status_code == 200 and "Choose one of the buttons." in r.text
    page_ok(r.text)
    assert settings.all(site.app.state.con) == before
    htmx = await site.post(f"/settings/{section}", data={field: value}, headers={"hx-request": "true"})
    assert htmx.status_code == 200 and "Choose one of the buttons." in htmx.text and "<html" not in htmx.text
    assert settings.all(site.app.state.con) == before


async def test_a_change_made_by_htmx_returns_its_section_and_is_announced(site):
    r = await site.post("/settings/storage", data={"size": "5000"}, headers={"hx-request": "true"})
    assert r.status_code == 200 and "<html" not in r.text and r.text.lstrip().startswith('<section id="sec-storage"')
    assert 'data-announce="Storage saved."' in r.text and re.search(r'id="size-5000"[^>]*aria-pressed="true"', r.text)
    r = await site.post("/settings/look", data={"theme": "mint"}, headers={"hx-request": "true"})
    assert 'data-announce="Look saved."' in r.text and "<html" not in r.text
    assert 'class="note"' not in r.text          # the new look is on screen at once, so it needs no line; it is still spoken
    page = await site.get((await site.post("/settings/look", data={"theme": "cobalt"})).headers["location"].split("#")[0])
    assert 'class="note"' not in page.text and 'data-announce="Look saved."' in page.text


async def test_libraries_switch_when_changed(site):
    con = site.app.state.con
    a, b = add_library(con), add_library(con, "Second Shift", "show")
    page = (await site.get("/settings")).text
    assert "Harbor Films" in page and page.count('<label for="slib-') == 2 and 'hx-trigger="change"' in page
    assert "<noscript>" in page          # the form saves by itself with script, and has a button without it
    r = await site.post("/settings/libraries", data={f"lib_{b}": "1"})
    assert r.status_code == 303
    assert [row[0] for row in con.execute("SELECT enabled FROM library ORDER BY id")] == [0, 1]
    r = await site.post("/settings/libraries", data={f"lib_{a}": "1"}, headers={"hx-request": "true"})
    assert 'data-announce="Libraries saved."' in r.text and [row[0] for row in con.execute("SELECT enabled FROM library ORDER BY id")] == [1, 0]


async def test_other_settings_keep_their_values_and_the_api_still_takes_them(site):
    before = settings.all(site.app.state.con)
    await site.post("/settings/storage", data={"size": "10000"})
    await site.post("/settings/reading", data={"pace": "fast"})
    changed = {k for k, v in settings.all(site.app.state.con).items() if before[k] != v}
    assert changed == {"saved_cap_mb", "reading_pace"}
    r = await site.put("/api/settings", json={"max_cue_span": 4, "ffmpeg_threads": 2, "tonemap": "mobius"})
    assert r.status_code == 200 and settings.get(site.app.state.con, "max_cue_span") == 4


async def test_plex_section_and_change(site):
    from plexiac.plex import connection
    assert "Not connected" in (await site.get("/settings")).text
    connection.save(site.app.state.con, "http://192.0.2.10:32400", SERVER, {"name": "My Server", "version": "1.2.3"})
    html = clean(await site.get("/settings"))
    assert "My Server" in html and "1.2.3" not in html and 'id="change-plex"' in html
    r = await site.post("/settings/plex/disconnect")
    assert r.status_code == 303 and r.headers["location"] == "/setup/connect"
    assert (await site.get("/api/plex/state")).json()["configured"] is False
    assert "Not connected" in (await site.get("/settings")).text


async def test_unknown_section_is_404_and_pages_leak_no_token(site):
    assert (await site.post("/settings/nonsense", data={})).status_code == 404
    assert (await site.post("/settings/plex", data={})).status_code == 404
    assert (await site.post("/settings/indexing", data={"max_cue_span": "2"})).status_code == 404       # left the page
    site.app.state.plex_transport = httpx.MockTransport(FakePlexServer(ACCOUNT))
    await site.post("/setup/connect/manual", data={"url": "http://192.0.2.10:32400", "token": ACCOUNT})
    for path in ("/setup", "/setup/connect", "/setup/libraries", "/setup/files", "/setup/start", "/status", "/status/live",
                 "/status/details", "/status/title?q=a", "/settings"):
        r = await site.get(path)
        assert ACCOUNT not in r.text


# ---- first run: the folder mapping and the files check -----------------------------------------------------------

async def test_mapping_rows_are_removable_and_a_half_row_is_refused(site):
    await site.post("/setup/files", data={"map_plex_0": "/a", "map_local_0": "/b", "map_plex_1": "/c", "map_local_1": "/d"})
    assert settings.get(site.app.state.con, "path_mappings") == [["/a", "/b"], ["/c", "/d"]]
    await site.post("/setup/files", data={"map_plex_0": "/a", "map_local_0": "/b", "map_remove_0": "1", "map_plex_1": "/c", "map_local_1": "/d"})
    assert settings.get(site.app.state.con, "path_mappings") == [["/c", "/d"]]
    ok = await site.post("/setup/files", data={"map_plex_0": "/c", "map_local_0": "/d", "map_plex_1": "", "map_local_1": ""})
    assert ok.status_code == 303      # an empty extra row is not an error
    half = await site.post("/setup/files", data={"map_plex_0": "", "map_local_0": "/d"})
    assert half.status_code == 200 and "Enter the folder Plex reports" in half.text and 'value="/d"' in half.text


async def test_files_test_reports_a_sample_name_only(site):
    from plexiac.plex import connection
    c = site
    site.app.state.sync = {"running": False, "error": None, "stats": None}
    con = c.app.state.con
    connection.save(con, "http://192.0.2.10:32400", SERVER, {"name": "My Server"})
    with transaction(con):
        lib = con.execute("INSERT INTO library(plex_key, title, kind, locations) VALUES ('1', 'Harbor Films', 'movie', ?)",
                          ('["' + PLEX_FILES + '"]',)).lastrowid
    add_job_item(con, lib, "The Long Weekend", lane=None, file=f"{PLEX_FILES}/weekend.mkv")
    r = await c.post("/setup/files/test")
    assert r.status_code == 303 and r.headers["location"] == "/setup/files"
    html = (await c.get("/setup/files")).text
    assert "weekend.mkv" in html and PLEX_FILES + "/weekend" not in html and "Cannot open" in html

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
    assert empty.status_code == 200 and "Refresh libraries" in empty.text
    assert con.execute("SELECT COUNT(*) FROM library").fetchone()[0] == 0     # a GET did not rewrite the table
    c.app.state.client_factory = real_factory
    r = await c.post("/setup/libraries/refresh")
    assert r.status_code == 303 and r.headers["location"] == "/setup/libraries"
    assert con.execute("SELECT COUNT(*) FROM library").fetchone()[0] == 2
    shown = await c.get("/setup/libraries")
    assert "Refresh libraries" in shown.text and shown.text.count('name="lib_') == 2
    con.execute("UPDATE library SET enabled = 1, path_ok = NULL")
    before = con.execute("SELECT id, path_ok FROM library ORDER BY id").fetchall()
    from plexiac.plex import pathreport
    real_report = pathreport.report
    pathreport.report = forbidden
    try:
        page = await c.get("/setup/files")
        assert page.status_code == 200 and "Test files" in page.text
    finally:
        pathreport.report = real_report
    assert con.execute("SELECT id, path_ok FROM library ORDER BY id").fetchall() == before
    for path in ("/setup/libraries/refresh", "/setup/files/test"):
        assert (await c.get(path)).status_code == 405


# ---- read all again (rebuild the index) ---------------------------------------------------------------------------

async def test_status_offers_read_all_again_and_the_question_says_what_stays(site):
    html = clean(await site.get("/status"))
    assert 'id="btn-rebuild"' in html and "Read all again" in html
    asked = clean(await site.get("/status/rebuild"))
    page_ok(asked)
    assert "Search finds nothing until reading catches up." in asked and "Everything in Saved, Options and Settings stays." in asked
    assert 'action="/status/rebuild"' in asked and 'href="/status"' in asked       # Cancel goes back


async def test_read_all_again_starts_once_and_hides_the_sync_while_it_runs(site):
    import asyncio
    gate = asyncio.Event()
    from plexiac.web import pages_admin

    def slow(app):
        app.state.rebuild["done"], app.state.rebuild["total"] = 3, 9
        pages_admin_wait(app)

    def pages_admin_wait(app):
        while not app.state.rebuild["stop"] and not gate.is_set():
            import time
            time.sleep(0.01)
        app.state.rebuild["running"] = False

    real = pages_admin._run_rebuild
    pages_admin._run_rebuild = slow
    try:
        r = await site.post("/status/rebuild")
        assert r.status_code == 303 and r.headers["location"] == "/status?done=rebuilding"
        assert site.app.state.rebuild["running"]
        again = await site.post("/status/rebuild")
        assert again.headers["location"] == "/status?done=rebuild_busy"
        details = clean(await site.get("/status/details"))
        assert "3 of 9" in details and 'id="btn-sync"' not in details and 'id="btn-rebuild"' not in details
        refused = await site.post("/api/sync")
        assert refused.status_code == 409 and refused.json()["code"] == "conflict"
    finally:
        gate.set()
        await site.app.state.rebuild_task
        pages_admin._run_rebuild = real
    assert not site.app.state.rebuild["running"]


async def test_read_all_again_resets_the_index_for_real(site):
    r = await site.post("/status/rebuild")
    assert r.status_code == 303
    await site.app.state.rebuild_task
    assert site.app.state.rebuild["error"] is None and not site.app.state.rebuild["running"]
    assert "Reading all titles again." in clean(await site.get("/status?done=rebuilding"))


async def test_read_all_again_refuses_another_site(site):
    r = await site.post("/status/rebuild", headers={"origin": "http://evil.example"})
    assert r.status_code == 403 and not site.app.state.rebuild["running"]


@pytest.fixture(autouse=True)
def readers_not_built_here(monkeypatch):
    """Settings is tested with only the embedded reader in the table; each real reader has its own test file."""
    from plexiac.crawler import readers
    for lane in [lane for lane in readers.READERS if lane != "embedded"]:
        monkeypatch.delitem(readers.READERS, lane)


# ---- the optional readers ----------------------------------------------------------------------------------------

def _readers_html(html: str) -> str:
    start = html.index('id="sec-readers"')
    return html[start:html.index("</section>", start)]


async def test_readers_section_has_three_switches_off_and_disabled_while_this_version_has_no_reader(site, monkeypatch):
    from plexiac.crawler import readers
    for lane in ("ocr", "captions", "speech"):
        monkeypatch.delitem(readers.READERS, lane, raising=False)
    html = clean(await site.get("/settings"))
    page_ok(html)
    section = _readers_html(html)
    assert section.count('role="switch"') == 3 and section.count(" checked") == 0 and section.count(" disabled") == 3
    for label in ("Picture subtitles", "Closed captions", "Speech"):
        assert f"<span>{label}</span>" in section
    assert section.count("Not in this version yet.") == 3
    for lane in ("ocr", "captions", "speech"):          # each switch is named by its label and described by its sentence
        assert re.search(rf'<label for="rd-{lane}">.*?id="rd-{lane}"[^>]*aria-describedby="rd-{lane}-d"', section)
        assert f'<p id="rd-{lane}-d"' in section
    assert "wrong" in section and "lag speech" in section and "Music hides speech" in section      # each names its mistakes


async def test_a_reader_this_version_has_can_be_switched_on_and_the_waiting_count_shows_only_here(site, monkeypatch):
    from plexiac.crawler import readers
    monkeypatch.setitem(readers.READERS, "ocr", readers.read_embedded)
    con = site.app.state.con
    lib = add_library(con, "Harbor Films")
    for n in range(3):
        add_job_item(con, lib, f"Pictures {n}", lane="ocr", state="bitmap")
    add_job_item(con, lib, "Spoken", lane="speech", state="none")
    section = _readers_html(clean(await site.get("/settings")))
    assert re.search(r'id="rd-ocr"[^>]*aria-describedby="rd-ocr-d">', section) and 'id="rd-ocr"' in section
    assert not re.search(r'id="rd-ocr"[^>]*disabled', section) and re.search(r'id="rd-captions"[^>]*disabled', section)
    assert "3 titles waiting" in section and "1 title waiting" in section
    r = await site.post("/settings/readers", data={"ocr": "1"}, headers={"hx-request": "true"})
    assert r.status_code == 200 and '<p class="note">Choices saved.</p>' in r.text and "problem" not in r.text
    assert settings.get(con, "read_pictures") is True and settings.get(con, "read_captions") is False
    assert re.search(r'id="rd-ocr"[^>]*checked', _readers_html(r.text))
    status = clean(await site.get("/status"))                 # a finished library is not made to look unfinished
    assert "title waiting" not in status and "titles waiting" not in status and "Not read yet" not in status


async def test_switching_off_needs_no_reader_and_a_forged_switch_on_is_refused_plainly(site):
    con = site.app.state.con
    r = await site.post("/settings/readers", data={"ocr": "1", "speech": "1"}, headers={"hx-request": "true"})
    assert r.status_code == 200 and 'role="alert"' in r.text and "This version cannot read titles this way yet." in r.text
    assert settings.get(con, "read_pictures") is False and settings.get(con, "read_speech") is False
    ok = await site.post("/settings/readers", data={}, headers={"hx-request": "true"})
    assert ok.status_code == 200 and "Choices saved." in ok.text
    api = await site.put("/api/settings", json={"read_captions": True})
    assert api.status_code == 422 and api.json()["code"] == "invalid_value"
    assert (await site.put("/api/settings", json={"read_captions": False})).status_code == 200
    assert (await site.put("/api/settings", json={"read_captions": "yes"})).status_code in (400, 422)


async def test_a_saved_language_choice_says_so_beside_its_heading(site):
    r = await site.post("/settings/languages", data={"lang_en": "1", "lang_es": "1"}, headers={"hx-request": "true"})
    assert r.status_code == 200 and '<p class="note">Languages saved.</p>' in r.text
