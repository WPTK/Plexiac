"""Security contract, share links (T19): the app uploads a file the owner chose to share and never serves it.

With nothing configured nothing leaves the machine. With links set up the app still has no public route: the only
route about links is one POST that the owner's browser makes, checked for origin like every state change."""
from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest
from test_contract_web import _fill, _routes

import plexiac
from plexiac import settings
from plexiac.config import Config
from plexiac.media import links
from plexiac.web.app import create_app
from plexiac.web.security import UNSAFE_METHODS
from test_links import ENDPOINT, KEY_ID, PUBLIC, SECRET, FakeBucket, gif_bytes, keep_gif, turn_on
from test_web_api import FakeCrawler, FakeSearcher

PACKAGE = Path(plexiac.__file__).parent


@pytest.fixture
async def site(tmp_path):
    cfg = Config(tmp_path / "data", tmp_path, "127.0.0.1", 0)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    bucket = FakeBucket()
    app.state.links_transport = bucket.transport()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers={"Accept": "text/html"}) as client:
            yield client, app, bucket, cfg


@pytest.fixture
def no_request_leaves(monkeypatch):
    """Any attempt to send a request through the share-link client fails the test that made it."""
    def refuse(*args, **kw):
        raise AssertionError("a share-link request was sent")
    monkeypatch.setattr(links, "_send", refuse)
    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.Client, "request", refuse)


async def test_with_nothing_set_up_no_request_leaves_the_app(site, no_request_leaves):
    client, app, _, cfg = site
    saved = keep_gif(app.state.con, cfg)
    assert (await client.post(f"/api/saved/{saved}/link")).status_code == 409
    assert (await client.post("/api/saved", data={"kind": "clip", "title": "x", "params": "{}"},
                              files={"file": ("a.gif", gif_bytes(), "image/gif")})).status_code in (200, 201)
    assert (await client.delete(f"/api/saved/{saved}")).status_code == 204
    for page in ("/", "/saved", "/settings", "/settings/web", "/status"):
        await client.get(page)
    assert links.flush_deletes(app.state.con) == 0


async def test_with_links_on_saving_and_viewing_still_send_nothing(site):
    client, app, bucket, _ = site
    turn_on(app.state.con)
    await client.post("/api/saved", data={"kind": "clip", "title": "x", "params": "{}"},
                      files={"file": ("a.gif", gif_bytes(), "image/gif")})
    for page in ("/saved", "/settings/web", "/api/saved"):
        await client.get(page)
    assert bucket.requests == []                        # a file is uploaded only when a link is asked for


async def test_there_is_exactly_one_route_about_links_and_it_is_a_post(site):
    _, app, _, _ = site
    found = [(path, methods) for path, methods in _routes(app.routes) if "link" in path.lower()]
    assert found == [("/api/saved/{saved_id}/link", ["POST"])], found


async def test_no_route_serves_the_shared_files_or_the_bucket(site):
    client, app, _, cfg = site
    turn_on(app.state.con)
    saved = keep_gif(app.state.con, cfg)
    answer = await client.post(f"/api/saved/{saved}/link")
    name = answer.json()["url"].rsplit("/", 1)[1]
    for path in (f"/{name}", f"/{name.lower()}", f"/l/{name}", f"/links/{name}", f"/static/{name}", f"/api/links/{name}"):
        assert (await client.get(path)).status_code == 404, path
    for path, _methods in _routes(app.routes):
        assert "{name}" not in path and "{key}" not in path, path          # no route takes a link name


async def test_the_link_route_refuses_a_cross_site_request_like_every_state_change(site):
    client, app, bucket, cfg = site
    assert "POST" in UNSAFE_METHODS
    turn_on(app.state.con)
    saved = keep_gif(app.state.con, cfg)
    for headers in ({"Origin": "https://elsewhere.example"}, {"Sec-Fetch-Site": "cross-site"}):
        r = await client.post(_fill("/api/saved/{id}/link", saved), headers=headers)
        assert r.status_code == 403, headers
    assert bucket.requests == []


async def test_the_secret_appears_in_no_page_and_no_answer(site):
    client, app, _, _ = site
    form = {"hosts": "", "proxies": "", "path": "", "endpoint": ENDPOINT, "bucket": "links-bucket", "key_id": KEY_ID,
            "secret": SECRET, "public_url": PUBLIC}
    saved = await client.post("/settings/web", data=form)
    assert saved.status_code == 303
    seen = [await client.get("/settings/web"), await client.get("/api/settings"),
            await client.put("/api/settings", json={"links_bucket": "links-bucket"}), await client.get("/settings"),
            await client.post("/settings/web", data={**form, "bucket": "BAD BUCKET"})]       # the page that shows an error
    for r in seen:
        assert SECRET not in r.text and SECRET not in str(r.headers), r.request.url
    assert settings.get(app.state.con, "links_secret") == SECRET
    page = seen[0].text
    assert 'name="secret"' in page and 'type="password"' in page and "Secret key (stored)" in page
    assert KEY_ID in page


async def test_an_empty_secret_box_leaves_the_stored_secret_alone_and_forgetting_clears_it(site):
    client, app, _, _ = site
    form = {"hosts": "", "proxies": "", "path": "", "endpoint": ENDPOINT, "bucket": "links-bucket", "key_id": KEY_ID,
            "secret": SECRET, "public_url": PUBLIC}
    await client.post("/settings/web", data=form)
    await client.post("/settings/web", data={**form, "secret": "", "bucket": "other-bucket"})
    assert settings.get(app.state.con, "links_secret") == SECRET and settings.get(app.state.con, "links_bucket") == "other-bucket"
    await client.post("/settings/web", data={**form, "secret": "", "forget_secret": "1"})
    assert settings.get(app.state.con, "links_secret") == "" and not links.enabled(app.state.con)


async def test_a_form_that_does_not_mention_links_leaves_them_alone(site):
    client, app, _, _ = site
    turn_on(app.state.con)
    r = await client.post("/settings/web", data={"hosts": "", "proxies": "", "path": ""})
    assert r.status_code == 303 and links.enabled(app.state.con)


async def test_the_page_refuses_an_http_address_and_keeps_what_was_typed(site):
    client, app, _, _ = site
    r = await client.post("/settings/web", data={"hosts": "", "proxies": "", "path": "", "endpoint": "http://storage.example",
                                                 "bucket": "links-bucket", "key_id": KEY_ID, "secret": SECRET,
                                                 "public_url": PUBLIC})
    assert r.status_code == 200 and "https://" in r.text and "http://storage.example" in r.text
    assert SECRET not in r.text and settings.get(app.state.con, "links_endpoint") == ""


async def test_the_web_address_page_says_whether_a_secret_is_stored_and_never_shows_it(site):
    client, app, _, _ = site
    assert "(stored)" not in (await client.get("/settings/web")).text
    turn_on(app.state.con)
    page = (await client.get("/settings/web")).text
    assert "Secret key (stored)" in page and SECRET not in page


async def test_links_on_is_false_until_all_five_are_set_and_never_raises_without_a_connection(site):
    from types import SimpleNamespace

    from plexiac.web import render as web_render
    _, app, _, _ = site
    template = web_render.env.from_string("{% if links_on() %}ON{% else %}OFF{% endif %}")
    assert template.render(request=SimpleNamespace(app=app)) == "OFF"
    settings.set(app.state.con, "links_endpoint", ENDPOINT)              # four of five is still off
    assert template.render(request=SimpleNamespace(app=app)) == "OFF"
    turn_on(app.state.con)
    assert template.render(request=SimpleNamespace(app=app)) == "ON"
    assert template.render(request=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))) == "OFF"


def test_what_leaves_the_machine_is_the_file_and_its_type_only():
    source = (PACKAGE / "media" / "links.py").read_text(encoding="utf-8")
    assert "def upload(cfg: LinkConfig, key: str, data: bytes, content_type: str" in source      # no title, caption or id parameter
    assert not re.search(r"x-amz-meta|x-amz-tagging|x-amz-acl", source, re.I)
    assert "log." in source and not re.search(r"log\.\w+\([^)]*(secret|key_id|headers|authorization)", source, re.I)


def test_the_worker_has_no_write_path():
    worker = (Path(__file__).resolve().parents[2] / "deploy" / "links-worker.js").read_text(encoding="utf-8")
    assert not re.search(r"\.(put|delete|list|createMultipartUpload)\(", worker)
