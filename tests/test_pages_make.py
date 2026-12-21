"""The editor page, its lines route, the old maker addresses and the saved gallery: no browser needed."""
from __future__ import annotations

import io
import json
import re

import httpx
import pytest
from PIL import Image

from plexiac.config import Config
from plexiac.media import history
from plexiac.web import pages_make
from plexiac.web.app import create_app
from test_web_api import FakeCrawler, FakeSearcher

HTML = {"Accept": "text/html"}
LINE = 'Never trust a <b>robot</b> & "friends"'
CUES = [(1000, 3000, "Where did the ships go?"), (3200, 5000, LINE), (5500, 6500, "Nobody knows."),
        (7000, 9000, "Count them again."), (30000, 33000, "A long way off.")]


def _add_item(con, title, *, show=None, season=None, episode=None, cues=CUES, year=None) -> int:
    con.execute("INSERT OR IGNORE INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Library', 'movie')")
    item = con.execute(
        "INSERT INTO item(rating_key, library_id, kind, title, show_title, season, episode, year, duration_ms, media) "
        "VALUES (?, 1, ?, ?, ?, ?, ?, ?, 60000, ?)",
        (f"rk-{title}", "episode" if show else "movie", title, show, season, episode, year,
         json.dumps({"file": "/nowhere/x.mkv"}))).lastrowid
    for seq, (a, b, text) in enumerate(cues):
        con.execute("INSERT INTO cue(item_id, seq, start_ms, end_ms, text) VALUES (?, ?, ?, ?, ?)", (item, seq, a, b, text))
    return item


def _jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (320, 180), (20, 90, 160)).save(out, "JPEG")
    return out.getvalue()


@pytest.fixture
async def env(tmp_path):
    cfg = Config(tmp_path / "data", tmp_path, "127.0.0.1", 0, None, None)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    async with app.router.lifespan_context(app):
        con = app.state.con
        ids = {"episode": _add_item(con, "Harbor Lights", show="Harbor Lights", season=2, episode=5),
               "film": _add_item(con, "The Long Weekend", year=1999),
               "silent": _add_item(con, "Second Shift", cues=[])}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=HTML) as client:
            yield client, app, ids, cfg


def _landmarks(html: str) -> None:
    assert len(re.findall(r"<h1[ >]", html)) == 1
    assert "<main " in html
    assert not re.search(r"\sstyle=", html), "inline style attribute"
    assert not re.search(r"\son[a-z]+=", html), "inline event handler"
    assert "<style" not in html
    # every text field, range and select has a label
    for tag in re.findall(r"<(?:input|select|textarea)\b[^>]*>", html):
        kind = re.search(r'type="(\w+)"', tag)
        if kind and kind.group(1) in ("hidden", "radio", "checkbox"):
            continue
        ident = re.search(r'\bid="([^"]+)"', tag)
        assert ident, tag
        assert f'for="{ident.group(1)}"' in html or "aria-label" in tag, f"no label for {ident.group(1)}"


# --- the editor -------------------------------------------------------------------------------------------------

def _edit_data(html: str) -> dict:
    return json.loads(re.search(r'id="edit-data">(.*?)</script>', html, re.S).group(1))


async def test_the_editor_learns_from_sec_fetch_site_whether_it_was_opened_from_this_site(env):
    client, _, ids, _ = env
    path = f"/edit/{ids['episode']}?t=3300"
    same = await client.get(path, headers={"Sec-Fetch-Site": "same-origin"})
    direct = await client.get(path, headers={"Sec-Fetch-Site": "none"})
    bare = await client.get(path)
    assert [_edit_data(r.text)["fromSite"] for r in (same, direct, bare)] == [True, False, False]
    assert "Sec-Fetch-Site" in same.headers["vary"]


async def test_the_scrubber_has_room_when_the_duration_is_unknown(env):
    client, app, ids, _ = env
    app.state.con.execute("UPDATE item SET duration_ms = 0 WHERE id = ?", (ids["episode"],))
    app.state.con.commit()
    html = (await client.get(f"/edit/{ids['episode']}?t=5000")).text
    tag = re.search(r'<input class="under"[^>]*>', html).group(0)
    assert 'min="0" max="17000" step="1" value="5000"' in tag


async def test_editor_page_for_an_episode(env):
    client, _, ids, _ = env
    r = await client.get(f"/edit/{ids['episode']}?t=3300")
    assert r.status_code == 200
    html = r.text
    _landmarks(html)
    data = _edit_data(html)
    assert (data["t"], data["mode"], data["modes"]) == (3300, "meme", ["meme", "strip", "gif"])
    assert data["item"]["where"] == "Harbor Lights \u00b7 S2 E5"
    assert data["caption"] == 'Never trust a <b>robot</b> & "friends"' and data["captionAuto"] is True
    assert [c["seq"] for c in data["lines"]][:2] == [0, 1] and data["more_after"] is False and data["more_before"] is False
    box = re.search(r'<textarea[^>]*id="caption"[^>]*>(.*?)</textarea>', html, re.S).group(1)
    assert box == "Never trust a &lt;b&gt;robot&lt;/b&gt; &amp; &#34;friends&#34;"        # escaped in the box itself
    block = re.search(r'<script type="application/json" id="edit-data">(.*?)</script>', html, re.S).group(1)
    assert "<b>" not in block and "\\u003cb\\u003erobot" in block                        # and in the data block
    assert re.search(rf'<noscript><img src="/api/frame\?item={ids["episode"]}&amp;t=3300&amp;h=720" alt="Frame at [^"]+"', html)
    assert 'data-act="share"' in html and 'data-act="copy"' in html and 'data-act="save"' in html
    assert html.count('class="btn main"') == 1 and ">Options<" in html and ">Random<" in html
    assert 'href="/random"' in html and "The editor needs JavaScript." in html
    assert "data-modes" in html and not re.search(r"data-modes[^>]*hidden", html)     # three modes: the switch is shown
    assert re.findall(r'data-mode="(\w+)" aria-pressed="(\w+)"( aria-current="true")?', html) == [
        ("meme", "true", ' aria-current="true"'), ("strip", "false", ""), ("gif", "false", "")]


async def test_editor_page_for_a_film_names_the_year(env):
    client, _, ids, _ = env
    data = _edit_data((await client.get(f"/edit/{ids['film']}")).text)
    assert data["item"]["where"] == "The Long Weekend \u00b7 1999" and data["t"] == 0


async def test_editor_page_clamps_the_time_and_an_unknown_mode_is_meme(env):
    client, _, ids, _ = env
    data = _edit_data((await client.get(f"/edit/{ids['episode']}?t=999999&mode=gif")).text)
    assert data["t"] == 59999 and data["mode"] == "gif"
    assert _edit_data((await client.get(f"/edit/{ids['episode']}?mode=comic")).text)["mode"] == "meme"
    assert _edit_data((await client.get(f"/edit/{ids['episode']}?mode=strip")).text)["mode"] == "strip"


async def test_the_gif_span_comes_from_the_address_and_is_kept_inside_the_file(env):
    client, _, ids, _ = env
    path = f"/edit/{ids['episode']}"
    assert _edit_data((await client.get(f"{path}?mode=gif&t=3200&end=5000")).text)["end"] == 5000
    assert _edit_data((await client.get(f"{path}?mode=gif&t=3200&end=999999")).text)["end"] == 60000
    assert _edit_data((await client.get(f"{path}?mode=gif&t=3200&end=3200")).text)["end"] is None      # not after the start
    assert _edit_data((await client.get(f"{path}?mode=gif&t=3200")).text)["end"] is None              # the line decides
    assert _edit_data((await client.get(f"{path}?mode=meme&t=3200&end=5000")).text)["end"] is None    # only GIF has a span


async def test_editor_page_for_an_item_without_lines(env):
    client, _, ids, _ = env
    r = await client.get(f"/edit/{ids['silent']}?t=100")
    assert r.status_code == 200
    data = _edit_data(r.text)
    assert data["lines"] == [] and data["caption"] == ""


async def test_editor_page_unknown_item_is_the_404_page(env):
    client, *_ = env
    r = await client.get("/edit/999999")
    assert r.status_code == 404 and "could not be found" in r.text
    assert (await client.get(f"/edit/{10**30}")).status_code == 422


async def test_editor_opens_a_saved_piece_as_it_was(env):
    client, app, ids, cfg = env
    params = {"item": ids["episode"], "t": 5600, "boxes": [{"text": "mine\nagain", "position": "top", "size": 1.0,
                                                            "align": "center", "x": 0.5, "y": 0.9}],
              "style": {"font": "noto"}, "height": 1080}
    saved = history.save(app.state.con, cfg, kind="meme", title="x", item_id=ids["episode"], params=params,
                         data=_jpeg(), mime="image/jpeg")
    data = _edit_data((await client.get(f"/edit/{ids['episode']}?saved={saved}")).text)
    assert (data["t"], data["caption"], data["position"], data["size"], data["captionAuto"]) == (5600, "mine\nagain", "top", "large", False)
    other = _edit_data((await client.get(f"/edit/{ids['film']}?saved={saved}")).text)       # a piece of another title
    assert other["t"] == 0 and other["position"] is None
    assert _edit_data((await client.get(f"/edit/{ids['episode']}?saved=999")).text)["captionAuto"] is True
    assert _edit_data((await client.get(f"/edit/{ids['episode']}?saved={saved}&t=1200")).text)["t"] == 1200


def _gif() -> bytes:
    out = io.BytesIO()
    Image.new("P", (32, 18), 1).save(out, "GIF")
    return out.getvalue()


async def test_a_saved_strip_and_a_saved_gif_reopen_in_their_own_mode(env):
    client, app, ids, cfg = env
    item = ids["episode"]
    box = lambda text: [{"text": text, "position": "top", "size": 1.0, "align": "center", "x": 0.5, "y": 0.9}]  # noqa: E731
    strip = {"panels": [{"item": item, "t": 3300, "boxes": box("first")}, {"item": item, "t": 5700, "boxes": box("second")}],
             "style": {"font": "noto"}, "width": 480}
    saved = history.save(app.state.con, cfg, kind="strip", title="x", item_id=item, params=strip, data=_jpeg(), mime="image/jpeg")
    data = _edit_data((await client.get(f"/edit/{item}?saved={saved}")).text)
    assert (data["mode"], data["t"], data["caption"], data["captionAuto"], data["size"], data["position"]) ==         ("strip", 3300, "first", False, "small", "top")
    assert data["frames"] == [{"t": 3300, "caption": "first"}, {"t": 5700, "caption": "second"}] and data["end"] is None
    other = [_edit_data((await client.get(f"/edit/{item}?saved={saved}&mode={m}")).text) for m in ("meme", "gif")]
    assert [d["mode"] for d in other] == ["meme", "gif"] and [d["frames"] for d in other] == [None, None]      # the address wins; frames belong to Strip
    clip = {"item": item, "start": 3200, "end": 5000, "format": "mp4", "preset": "discord", "boxes": box("words"),
            "style": {"font": "noto"}, "sound": True}
    saved = history.save(app.state.con, cfg, kind="clip", title="x", item_id=item, params=clip, data=_gif(), mime="image/gif")
    data = _edit_data((await client.get(f"/edit/{item}?saved={saved}")).text)
    assert (data["mode"], data["t"], data["end"], data["file"], data["caption"], data["size"]) ==         ("gif", 3200, 5000, "video", "words", "large")
    assert data["frames"] is None
    plain = _edit_data((await client.get(f"/edit/{item}?t=100")).text)
    assert (plain["mode"], plain["frames"], plain["file"], plain["end"]) == ("meme", None, None, None)


def test_restore_from_params_reads_both_shapes_and_old_rows():
    assert pages_make.restore_from_params({"t": 5}) == {"t": 5}
    assert pages_make.restore_from_params({"t": 5, "caption": "hi", "position": "top", "size": "small"}) == \
        {"t": 5, "caption": "hi", "position": "top", "size": "small"}
    assert pages_make.restore_from_params({"t": 1, "boxes": [], "height": 700})["caption"] == ""
    long = {"boxes": [{"text": "x" * (pages_make.MAX_CAPTION + 50), "position": "top"}]}
    assert pages_make.restore_from_params(long)["caption"] == "x" * pages_make.MAX_CAPTION
    assert pages_make.restore_from_params({"t": 1, "height": 700})["size"] == "medium"
    assert pages_make.restore_from_params("junk") == {} and pages_make.restore_from_params({"t": "x"}) == {}


def test_restore_from_params_reads_a_strip_and_a_gif():
    box = lambda text, position="bottom": [{"text": text, "position": position, "size": 1.0, "align": "center"}]  # noqa: E731
    strip = {"panels": [{"item": 1, "t": 3300, "boxes": box("one", "top")}, {"item": 1, "t": 5700, "boxes": []},
                        {"item": 1, "t": 7100, "boxes": box("three")}], "style": {"font": "noto"}, "width": 1080}
    got = pages_make.restore_from_params(strip)
    assert got["frames"] == [{"t": 3300, "caption": "one"}, {"t": 5700, "caption": ""}, {"t": 7100, "caption": "three"}]
    assert (got["t"], got["caption"], got["position"], got["size"]) == (3300, "one", "top", "large")
    upload = {"panels": [{"t": 100, "caption": "a"}, {"t": 900, "caption": "b"}], "size": "small"}      # the plain upload shape
    assert pages_make.restore_from_params(upload)["frames"] == [{"t": 100, "caption": "a"}, {"t": 900, "caption": "b"}]
    assert "frames" not in pages_make.restore_from_params({"panels": [{"t": 100}]})                       # a strip needs two
    clip = {"item": 1, "start": 3200, "end": 5000, "format": "mp4", "sound": True, "preset": "universal",
            "boxes": box("words"), "style": {"font": "noto"}}
    got = pages_make.restore_from_params(clip)
    assert (got["t"], got["end"], got["file"], got["caption"], got["size"]) == (3200, 5000, "video", "words", "medium")
    assert pages_make.restore_from_params({**clip, "format": "gif", "sound": False, "preset": "discord"})["file"] == "gif"
    assert pages_make.restore_from_params({**clip, "format": "webp", "sound": False})["file"] == "gif"   # WebP is not offered
    assert "end" not in pages_make.restore_from_params({"start": 500, "end": 400})
    assert pages_make.restore_from_params({"panels": [{"t": "x"}, "junk", {"t": 1}, {"t": 2}]})["frames"] == [
        {"t": 1, "caption": ""}, {"t": 2, "caption": ""}]


async def test_a_saved_strip_with_hostile_captions_opens_with_the_data_block_closed_and_escaped(env):
    client, app, ids, cfg = env
    item = ids["episode"]
    evil = '</script><img src=x onerror=alert(1)>'
    strip = {"panels": [{"item": item, "t": 3300, "boxes": [{"text": evil, "position": "bottom", "size": 1.0, "align": "center"}]},
                        {"item": item, "t": 5700, "boxes": []}], "style": {"font": "noto"}, "width": 720}
    saved = history.save(app.state.con, cfg, kind="strip", title="x", item_id=item, params=strip, data=_jpeg(), mime="image/jpeg")
    html = (await client.get(f"/edit/{item}?saved={saved}")).text
    block = re.search(r'<script type="application/json" id="edit-data">(.*?)</script>', html, re.S).group(1)
    assert "</script" not in block and "<img" not in block and "\\u003c/script" in block
    assert "<img src=x" not in html.replace(block, "")
    box = re.search(r'<textarea[^>]*id="caption"[^>]*>(.*?)</textarea>', html, re.S).group(1)
    assert "<" not in box and "&lt;/script&gt;" in box


async def test_the_lines_route_answers_round_a_moment_and_after_and_before_a_line(env):
    client, _, ids, _ = env
    around = (await client.get(f"/edit/{ids['episode']}/lines?t=7200")).json()
    assert [c["seq"] for c in around["lines"]] == [0, 1, 2, 3, 4]
    after = (await client.get(f"/edit/{ids['episode']}/lines?after=1")).json()
    assert [c["seq"] for c in after["lines"]] == [2, 3, 4] and after["more_after"] is False and after["more_before"] is True
    before = (await client.get(f"/edit/{ids['episode']}/lines?before=3")).json()
    assert [c["seq"] for c in before["lines"]] == [0, 1, 2] and before["more_before"] is False
    assert (await client.get("/edit/999999/lines")).status_code == 404


async def test_the_lines_follow_the_subtitle_timing(env):
    client, _, ids, _ = env
    put = await client.put(f"/api/items/{ids['episode']}/offset", json={"sub_offset_ms": 500})
    assert put.status_code == 200
    lines = (await client.get(f"/edit/{ids['episode']}/lines?t=0")).json()["lines"]
    assert lines[0]["start_ms"] == 1500
    assert _edit_data((await client.get(f"/edit/{ids['episode']}?t=1500")).text)["offsetMs"] == 500


def test_caption_from_line_removes_speaker_dashes():
    f = pages_make.caption_from_line
    assert f("- I support you, Latrice. - How?") == "I support you, Latrice.\nHow?"
    assert f("- What do you mean, \"How?\"\n- Where?") == "What do you mean, \"How?\"\nWhere?"
    assert f("It was a long - long road") == "It was a long - long road"
    assert f("\u2014 Yes.") == "Yes." and f("-") == "-" and f("") == ""


def test_the_time_and_the_helpers():
    cues = [{"seq": i, "start_ms": a, "end_ms": b, "text": t} for i, (a, b, t) in enumerate(CUES)]
    assert pages_make.current_cue(cues, 4000)["seq"] == 1
    assert pages_make.current_cue(cues, 5200)["seq"] == 1     # just after the line ended
    assert pages_make.current_cue(cues, 20000) is None
    assert pages_make.clock(3725000) == "1:02:05" and pages_make.clock(761000) == "12:41"
    assert pages_make._mmss(1177813, tenths=True) == "19:37.8"


HOSTILE = ["<script>alert(1)</script>", "</script><img src=x onerror=alert(1)>", 'x" onmouseover="alert(1)', "{{ 7 * 7 }}"]


async def test_the_editor_shows_hostile_lines_and_titles_only_escaped(env):
    client, app, _, _ = env
    cues = [(1000 + 3000 * i, 3000 + 3000 * i, line) for i, line in enumerate(HOSTILE)]
    item = _add_item(app.state.con, HOSTILE[0], show=HOSTILE[1], season=1, episode=1, cues=cues)
    for i, line in enumerate(HOSTILE):
        r = await client.get(f"/edit/{item}?t={1500 + 3000 * i}")
        assert r.status_code == 200
        html = r.text
        assert "<script>alert" not in html and "<img src=x" not in html and 'onmouseover="alert' not in html
        assert "49" not in html.split("<textarea")[1].split("</textarea>")[0]               # a template tag is text, not code
        block = re.search(r'id="edit-data">(.*?)</script>', html, re.S).group(1)
        assert "</" not in block and "<script" not in block.lower()
        assert json.loads(block)["lines"][i]["text"] == line                    # the data keeps the exact text
        assert json.loads(block)["caption"] == line.strip()
        assert "<" not in block                                                   # every "<" in the data is escaped


async def test_a_hostile_item_id_or_time_is_an_error_page_never_echoed(env):
    client, *_ = env
    for path in ("/edit/<script>", "/edit/1?t=<script>", "/edit/1/lines?after=<b>"):
        r = await client.get(path)
        assert r.status_code == 422 and "<script>" not in r.text and "<b>" not in r.text


async def test_an_arabic_line_and_title_read_in_their_own_direction(env):
    client, app, _, _ = env
    arabic = "مرحبا بالعالم"
    item = _add_item(app.state.con, arabic, cues=[(1000, 3000, arabic)])
    html = (await client.get(f"/edit/{item}?t=1500")).text
    assert '<h1 class="where" dir="auto">' in html and arabic in html


# --- the old addresses ------------------------------------------------------------------------------------------

async def test_the_old_maker_addresses_answer_308_to_the_editor(env):
    client, _, ids, _ = env
    item = ids["episode"]
    for old, expected in ((f"/make/meme?item={item}&t=3300", f"/edit/{item}?t=3300&mode=meme"),
                          (f"/make/strip?item={item}&t=3300", f"/edit/{item}?t=3300&mode=strip"),
                          (f"/make/clip?item={item}&start=3200&end=5000", f"/edit/{item}?t=3200&end=5000&mode=gif"),
                          (f"/make/clip?item={item}&start=3200", f"/edit/{item}?t=3200&mode=gif"),
                          (f"/make/meme?item={item}", f"/edit/{item}?mode=meme")):
        r = await client.get(old, follow_redirects=False)
        assert r.status_code == 308 and r.headers["location"] == expected, old
    for path in ("/make/meme", "/make/strip?item=0", "/make/clip"):
        r = await client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/", path
    assert (await client.post("/make/meme", data={"item": item})).status_code == 405       # the forms are gone
    followed = await client.get(f"/make/strip?item={item}&t=3300", follow_redirects=True)
    assert followed.status_code == 200 and _edit_data(followed.text)["mode"] == "strip"
    clip = await client.get(f"/make/clip?item={item}&start=3200&end=5000", follow_redirects=True)
    assert (_edit_data(clip.text)["mode"], _edit_data(clip.text)["t"], _edit_data(clip.text)["end"]) == ("gif", 3200, 5000)


# --- saved ------------------------------------------------------------------------------------------------------

async def test_saved_is_empty_at_first(env):
    client, *_ = env
    r = await client.get("/saved")
    assert r.status_code == 200
    _landmarks(r.text)
    assert "Nothing kept yet" in r.text and "Find a line" in r.text and 'id="saved-grid"' not in r.text


def _keep(app, cfg, n=1, *, kind="meme", mime="image/jpeg", title="Harbor Lights") -> list[int]:
    return [history.save(app.state.con, cfg, kind=kind, title=f"{title} {i}", item_id=1, params={"t": 3200},
                         data=_jpeg(), mime=mime) for i in range(n)]


async def test_saved_grid_with_entries_and_more(env):
    client, app, _, cfg = env
    ids = _keep(app, cfg, pages_make.PAGE_SIZE + 3)
    r = await client.get("/saved")
    html = r.text
    _landmarks(html)
    assert html.count('class="saved-card"') == pages_make.PAGE_SIZE
    assert f'href="/saved/{ids[-1]}"' in html and f"/api/saved/{ids[-1]}/thumb" in html
    assert f"before={ids[-pages_make.PAGE_SIZE]}" in html and 'id="saved-more"' in html
    second = await client.get(f"/saved?before={ids[-pages_make.PAGE_SIZE]}")
    assert second.text.count('class="saved-card"') == 3 and 'id="saved-more"' not in second.text


async def test_saved_item_page_and_delete_confirmation(env):
    client, app, _, cfg = env
    (saved,) = _keep(app, cfg)
    r = await client.get(f"/saved/{saved}")
    html = r.text
    assert r.status_code == 200
    _landmarks(html)
    assert f'src="/api/saved/{saved}/file"' in html and f'/api/saved/{saved}/file?download=1' in html
    assert 'data-act="keep"' not in html                                   # no Keep on a kept item
    assert 'id="delete-dialog"' in html and 'class="modal"' in html
    assert re.search(r'<button[^>]*data-close-dialog autofocus[^>]*>\s*Keep it', html)   # the safe button has focus
    assert 'class="btn btn-danger btn-solid" type="button" id="delete-confirm"' in html
    # without scripts: Delete leads to a confirmation, and only a confirmed post deletes
    asked = await client.get(f"/saved/{saved}?confirm=1")
    assert 'name="confirm" value="yes"' in asked.text
    first = await client.post(f"/saved/{saved}/delete", data={}, follow_redirects=False)
    assert first.status_code == 303 and first.headers["location"].endswith(f"/saved/{saved}?confirm=1")
    assert (await client.get(f"/saved/{saved}")).status_code == 200
    done = await client.post(f"/saved/{saved}/delete", data={"confirm": "yes"}, follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"].endswith("/saved?deleted=1")
    assert (await client.get(f"/saved/{saved}")).status_code == 404
    again = await client.get("/saved?deleted=1")
    assert "Deleted" in again.text


async def test_saved_clip_entry_plays_inline(env, ):
    client, app, _, cfg = env
    saved = history.save(app.state.con, cfg, kind="clip", title="A clip", item_id=None, params={"start": 0},
                         data=b"\x00\x00\x00\x18ftypmp42", mime="video/mp4", thumb=_jpeg())
    html = (await client.get(f"/saved/{saved}")).text
    assert "<video " in html and "controls loop muted playsinline" in html
    assert "Copy needs HTTPS" not in html                                  # animated: no copy hint


# --- what a saved piece may remember ----------------------------------------------------------------------------

def test_saved_params_accept_the_editor_keys_and_refuse_bad_values():
    from plexiac.web.params import saved_params_problem as problem
    assert problem({"t": 5, "caption": "hi", "position": "top", "size": "large"}) is None
    assert problem({"t": 5}) is None and problem({}) is None                       # entries from before stay valid
    assert problem({"start": 1, "end": 9, "format": "mp4", "sound": True, "caption": "hi"}) is None
    assert problem({"panels": [{"t": 1, "caption": "a"}, {"t": 2}]}) is None
    assert "format" in problem({"format": "avi"}) and "sound" in problem({"sound": "yes"})
    assert problem({"panels": [{"t": 1, "boxes": []}]}) is None                    # other panel keys were never refused
    assert "caption" in problem({"panels": [{"t": 1, "caption": 5}]}) and "panel" in problem({"panels": [{"t": "x"}]})
    assert "position" in problem({"position": "middle"})
    assert "size" in problem({"size": "huge"})
    assert "caption" in problem({"caption": "x" * 301}) and "caption" in problem({"caption": 5})
    assert "not a setting" in problem({"colour": "red"})


async def test_a_saved_strips_frame_times_stay_inside_the_file(env):
    client, app, ids, cfg = env
    item = ids["episode"]
    strip = {"panels": [{"item": item, "t": 0}, {"item": item, "t": 2_000_000_000}], "style": {"font": "noto"}, "width": 480}
    saved = history.save(app.state.con, cfg, kind="strip", title="x", item_id=item, params=strip, data=_jpeg(), mime="image/jpeg")
    data = _edit_data((await client.get(f"/edit/{item}?saved={saved}")).text)
    duration = data["item"]["duration_ms"]
    assert [f["t"] for f in data["frames"]] == [0, duration - 1]
