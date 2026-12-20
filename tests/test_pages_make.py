"""The builder pages (meme, strip, clip) and the saved gallery: server-rendered first states, no browser needed."""
from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
from pathlib import Path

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
    cfg = Config(tmp_path / "data", tmp_path, "127.0.0.1", 0)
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


# --- meme -------------------------------------------------------------------------------------------------------

async def test_meme_page_for_an_episode(env):
    client, _, ids, _ = env
    r = await client.get(f"/make/meme?item={ids['episode']}&t=3300")
    assert r.status_code == 200
    html = r.text
    _landmarks(html)
    assert "<b>robot</b>" not in html                       # escaped
    assert "Never trust a &lt;b&gt;robot&lt;/b&gt; &amp; &#34;friends&#34;" in html
    assert f'/api/frame?item={ids["episode"]}&amp;t=3300' in html or f'/api/frame?item={ids["episode"]}&t=3300' in html
    assert "S02 E05" in html and "Harbor Lights" in html
    assert 'id="add-box"' in html and 'id="box-template"' in html
    assert 'data-act="save"' in html and "Copy needs HTTPS. Use Save, or press and hold the picture." in html
    data = json.loads(re.search(r'id="make-data">(.*?)</script>', html, re.S).group(1))
    assert data["current_seq"] == 1 and data["t"] == 3300
    assert [b["position"] for b in data["boxes"]] == ["top", "bottom"]
    assert data["boxes"][1]["text"] == LINE and data["boxes"][0]["text"] == ""


async def test_meme_page_for_a_film(env):
    client, _, ids, _ = env
    r = await client.get(f"/make/meme?item={ids['film']}&t=1000")
    assert r.status_code == 200
    assert "The Long Weekend" in r.text and "S02" not in r.text
    assert "Where did the ships go?" in r.text


async def test_meme_page_without_lines_has_an_empty_caption(env):
    client, _, ids, _ = env
    r = await client.get(f"/make/meme?item={ids['silent']}&t=500")
    assert r.status_code == 200
    data = json.loads(re.search(r'id="make-data">(.*?)</script>', r.text, re.S).group(1))
    assert data["cues"] == [] and data["boxes"][1]["text"] == ""


@pytest.mark.parametrize("path", ["/make/meme", "/make/strip", "/make/clip"])
async def test_unknown_item_is_a_clean_not_found_page_and_no_item_asks_for_one(env, path):
    client, *_ = env
    r = await client.get(path + "?item=9999&t=0")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("text/html")
    assert len(re.findall(r"<h1[ >]", r.text)) == 1 and "Go to search" in r.text
    r = await client.get(path)
    assert r.status_code == 200 and "Choose a scene first" in r.text and len(re.findall(r"<h1[ >]", r.text)) == 1


async def test_meme_form_post_without_scripts_answers_a_page(env):
    client, _, ids, _ = env
    r = await client.post("/make/meme", data={"item": ids["episode"], "t": "3300", "text-0": "", "text-1": "hello",
                                              "pos-0": "top", "pos-1": "bottom", "uppercase": "1", "outline": "7",
                                              "font": "anton"})
    assert r.status_code == 200
    assert 'value="hello"' in r.text                          # the words stay in the form
    assert 'id="make-notice"' in r.text                       # a picture or a plain error notice


# --- strip ------------------------------------------------------------------------------------------------------

async def test_strip_page_starts_with_the_line_and_the_lines_after_it(env):
    client, _, ids, _ = env
    r = await client.get(f"/make/strip?item={ids['episode']}&t=3200")
    assert r.status_code == 200
    html = r.text
    _landmarks(html)
    assert html.count("data-panel") >= 3 + 1                  # three panels and the template
    data = json.loads(re.search(r'id="make-data">(.*?)</script>', html, re.S).group(1))
    assert [p["text"] for p in data["panels"]] == [LINE, "Nobody knows.", "Count them again."]
    assert data["panels"][0]["t"] == 3200
    assert "Add the line before" in html and "Add the line after" in html and "Move up" in html and "Move down" in html


async def test_strip_page_has_two_panels_at_least(env):
    client, _, ids, _ = env
    r = await client.get(f"/make/strip?item={ids['silent']}&t=100")
    data = json.loads(re.search(r'id="make-data">(.*?)</script>', r.text, re.S).group(1))
    assert len(data["panels"]) == 2


# --- clip -------------------------------------------------------------------------------------------------------

async def test_clip_defaults_to_the_line_and_lists_what_it_covers(env):
    client, _, ids, _ = env
    r = await client.get(f"/make/clip?item={ids['episode']}&t=3300")
    assert r.status_code == 200
    html = r.text
    _landmarks(html)
    data = json.loads(re.search(r'id="make-data">(.*?)</script>', html, re.S).group(1))
    assert (data["start"], data["end"]) == (3200, 5000)
    assert "Never trust a &lt;b&gt;robot" in html
    assert html.count('<li><span class="tc">') == 1          # one line covered
    assert 'value="mp4" checked' in html and "Add line before" in html and "Remove last line" in html
    assert "Discord (18 MB)" in html and "Universal (8 MB)" in html and "Small (2 MB)" in html and ">Full size<" in html
    assert "1.8 of 20 seconds" in html
    assert 'id="cancel-clip"' in html and 'id="make-clip"' in html and "disabled" not in re.search(r'<button[^>]*id="make-clip"[^>]*>', html).group(0)


async def test_clip_range_snaps_to_line_boundaries(env):
    client, _, ids, _ = env
    r = await client.get(f"/make/clip?item={ids['episode']}&start=3500&end=6000")
    data = json.loads(re.search(r'id="make-data">(.*?)</script>', r.text, re.S).group(1))
    assert (data["start"], data["end"]) == (3200, 6500)
    assert r.text.count('<li><span class="tc">') == 2


async def test_clip_over_the_cap_disables_make_and_says_why(env):
    client, _, ids, _ = env
    r = await client.get(f"/make/clip?item={ids['episode']}&start=1000&end=33000")
    html = r.text
    assert "MP4 clips can be at most 20 seconds" in html
    assert re.search(r'<button[^>]*id="make-clip"[^>]*disabled', html)
    assert 'id="cap-notice" hidden' not in html


# --- the pure helpers ---------------------------------------------------------------------------------------------

def test_snapping_and_current_cue():
    cues = [{"seq": i, "start_ms": a, "end_ms": b, "text": t} for i, (a, b, t) in enumerate(CUES)]
    assert pages_make.snap_start(cues, 3500) == 3200 and pages_make.snap_start(cues, 6700) == 7000
    assert pages_make.snap_end(cues, 6000) == 6500 and pages_make.snap_end(cues, 6800) == 6500
    assert pages_make.current_cue(cues, 4000)["seq"] == 1
    assert pages_make.current_cue(cues, 5200)["seq"] == 1     # just after the line ended
    assert pages_make.current_cue(cues, 20000) is None
    assert pages_make.clip_defaults(cues, 3300, None, None, 60000) == (3200, 5000)
    assert pages_make.clip_defaults(cues, 5600, None, None, 60000) == (5500, 6500)
    assert pages_make.clock(3725000) == "1:02:05" and pages_make.clock(761000) == "12:41"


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


async def test_saved_dates_carry_an_offset_and_load_the_local_time_script(env):
    """The server clock is UTC, so each date is written as an instant and the reader's browser shows it in their zone."""
    import re
    client, app, _, cfg = env
    ids = _keep(app, cfg, 1)
    for url in ("/saved", f"/saved/{ids[0]}"):
        text = (await client.get(url)).text
        assert re.search(r'<time datetime="[^"]+\+00:00" data-local', text), url
        assert "/static/js/local-time.js" in text, url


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


# --- the JS helpers, under Node when it is installed ------------------------------------------------------------

NODE_CHECK = """
import * as c from "%s";
import assert from "node:assert/strict";
const cues = [
  { seq: 0, start_ms: 1000, end_ms: 3000, text: "a" }, { seq: 1, start_ms: 3200, end_ms: 5000, text: "b" },
  { seq: 2, start_ms: 5500, end_ms: 6500, text: "c" }, { seq: 3, start_ms: 30000, end_ms: 33000, text: "d" }];
assert.equal(c.formatClock(761000), "12:41");
assert.equal(c.formatClock(3725000), "1:02:05");
assert.equal(c.formatClock(61500, true), "1:01.5");
assert.equal(c.formatLength(3500), "3.5 seconds");
assert.equal(c.formatLength(1000), "1 second");
assert.equal(c.formatBytes(2_500_000), "2.5 MB");
assert.equal(c.snapStart(cues, 3500), 3200);
assert.equal(c.snapStart(cues, 5200), 5500);
assert.equal(c.snapEnd(cues, 6000), 6500);
assert.equal(c.snapEnd(cues, 5200), 5000);
assert.equal(c.cueIndexAt(cues, 4000), 1);
assert.equal(c.cueIndexAt(cues, 20000), -1);
assert.deepEqual(c.coveredLines(cues, 3200, 6000).map((x) => x.seq), [1, 2]);
let check = c.capCheck(0, 9000, 8, "gif");
assert.equal(check.over, true); assert.match(check.message, /GIF clips can be at most 8 seconds/);
assert.equal(c.capCheck(0, 8000, 8, "gif").over, false);
assert.equal(c.capCheck(5000, 5000, 8, "gif").over, true);
assert.deepEqual(c.moveItem([1, 2, 3], 0, 1), [2, 1, 3]);
assert.deepEqual(c.moveItem([1, 2, 3], 0, -1), [1, 2, 3]);
assert.equal(c.clampT(-5, 1000), 0); assert.equal(c.clampT(5000, 1000), 999);
const boxes = c.apiBoxes([{ text: "  ", position: "top" }, { text: "hi", position: "bottom", x: 2, y: -1, size: 9, align: "left" }]);
assert.equal(boxes.length, 1); assert.deepEqual([boxes[0].x, boxes[0].y, boxes[0].size], [1, 0, 3]);
assert.deepEqual(c.apiStyle({ font: "noto", uppercase: false, outline: 10 }), { font: "noto", uppercase: false, stroke_ratio: 0.1 });
const body = c.stripBody(4, [{ t: 1, text: "x" }, { t: 2, text: "" }], { font: "anton", uppercase: true, outline: 7 });
assert.equal(body.panels.length, 2); assert.equal(body.panels[1].boxes.length, 0); assert.equal(body.panels[0].item, 4);
assert.equal(c.clipBody(1, 0, 1000, "gif", "small", [{ text: "x", position: "bottom", x: .5, y: .9, size: 1, align: "center" }], { font: "anton", uppercase: true, outline: 7 }, false).boxes.length, 0);
assert.deepEqual(c.nudgeBox({ x: 0.995, y: 0.5 }, 1, 0), { x: 1, y: 0.5 });
assert.equal(c.followsLine("", "old"), true); assert.equal(c.followsLine("mine", "old"), false);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_make_core_under_node(tmp_path: Path):
    core = Path(pages_make.__file__).parent / "static" / "js" / "make-core.js"
    script = tmp_path / "check.mjs"
    script.write_text(NODE_CHECK % core.as_uri(), encoding="utf-8")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr

