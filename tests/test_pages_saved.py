# ruff: noqa: F811
"""The saved gallery (`/saved`) and one saved piece (`/saved/{id}`): no browser needed."""
from __future__ import annotations

import re

from plexiac.media import history
from plexiac.web import pages_saved
from test_pages_make import _jpeg, _landmarks, env  # noqa: F401  (env is a fixture)


def _keep(app, cfg, n=1, *, kind="meme", mime="image/jpeg", title="Harbor Lights", item_id=1, params=None) -> list[int]:
    return [history.save(app.state.con, cfg, kind=kind, title=f"{title} {i}", item_id=item_id,
                         params=params or {"t": 3200}, data=_jpeg(), mime=mime) for i in range(n)]


def _words(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<svg.*?</svg>", "", html, flags=re.S))).strip()


# --- /saved ----------------------------------------------------------------------------------------------------

async def test_saved_is_empty_at_first(env):
    client, *_ = env
    r = await client.get("/saved")
    assert r.status_code == 200
    _landmarks(r.text)
    assert _words(r.text).endswith("Nothing saved yet. Search") and 'id="wall"' not in r.text
    assert r.text.split("</header>")[1].count("class=\"btn") == 1             # one sentence and one way on: Search


async def test_the_grid_is_cells_that_link_to_the_piece_with_no_text_under_them(env):
    client, app, ids, cfg = env
    item = ids["episode"]
    (a, b) = _keep(app, cfg, 2, item_id=item, params={"t": 3200, "caption": "Hello there"})
    clip = history.save(app.state.con, cfg, kind="clip", title="x", item_id=item, params={"start": 0},
                        data=b"\x00\x00\x00\x18ftypmp42", mime="video/mp4", thumb=_jpeg())
    html = (await client.get("/saved")).text
    _landmarks(html)
    assert html.count('class="hit"') == 3 and re.search(r'<header class="bar edit">.*Saved</h1>', html, re.S)
    assert html.index(f'href="/saved/{clip}"') < html.index(f'href="/saved/{b}"') < html.index(f'href="/saved/{a}"')   # newest first
    assert re.search(rf'href="/saved/{b}"><span class="pic"><span class="fit"><img src="/api/saved/{b}/thumb" alt="Hello there" '
                     r'width="320" height="180" loading="lazy"', html)       # space reserved, lazy, named by the caption
    assert 'alt="Harbor Lights · S2 E5"' in html                                # no caption: named by its title
    assert html.count('class="kind">GIF<') == 1                                 # only the moving piece carries the mark
    assert "Hello there" not in _words(html) and "Harbor" not in _words(html)    # no words under the thumbnails


async def test_a_piece_without_a_thumbnail_still_has_a_name_and_a_box(env):
    client, app, _, cfg = env
    saved = history.save(app.state.con, cfg, kind="clip", title="A short one", item_id=None, params={"start": 0},
                         data=b"\x00\x00\x00\x18ftypmp42", mime="video/mp4")
    html = (await client.get("/saved")).text
    assert f'href="/saved/{saved}"' in html and '<span class="vh">A short one</span>' in html


async def test_show_more_is_a_real_link_with_the_before_cursor(env):
    client, app, _, cfg = env
    ids = _keep(app, cfg, pages_saved.PAGE_SIZE + 3)
    html = (await client.get("/saved")).text
    assert pages_saved.PAGE_SIZE == 36 and html.count('class="hit"') == 36
    assert f'<a class="btn" id="more" href="/saved?before={ids[-36]}">Show more</a>' in html
    second = await client.get(f"/saved?before={ids[-36]}")
    assert second.text.count('class="hit"') == 3 and 'id="more"' not in second.text


async def test_an_exact_page_has_no_show_more_and_a_nameless_gif_is_called_GIF(env):
    client, app, _, cfg = env
    _keep(app, cfg, pages_saved.PAGE_SIZE)
    html = (await client.get("/saved")).text
    assert html.count('class="hit"') == 36 and 'id="more"' not in html     # nothing follows, so no link to an empty page
    clip = history.save(app.state.con, cfg, kind="clip", title="", item_id=None, params={"start": 0},
                        data=b"\x00\x00\x00\x18ftypmp42", mime="video/mp4", thumb=_jpeg())
    assert 'alt="GIF"' in (await client.get("/saved")).text
    assert "Gif" not in (await client.get(f"/saved/{clip}")).text


async def test_the_page_after_a_removal_says_removed_in_one_plain_line(env):
    client, *_ = env
    html = (await client.get("/saved?deleted=1")).text
    assert html.count('<p class="note">Removed</p>') == 1
    assert "notice" not in html          # a quiet line, no banner and no Undo; script also says it through the live region
    assert "Removed" not in (await client.get("/saved")).text


# --- /saved/{id} -----------------------------------------------------------------------------------------------

async def test_the_page_of_one_picture(env):
    client, app, ids, cfg = env
    (saved,) = _keep(app, cfg, item_id=ids["episode"], params={"t": 3200, "caption": "A <b>bold</b> claim"})
    r = await client.get(f"/saved/{saved}")
    html = r.text
    assert r.status_code == 200
    _landmarks(html)
    assert f'<img src="/api/saved/{saved}/file" alt="A &lt;b&gt;bold&lt;/b&gt; claim">' in html
    assert f'data-url="/api/saved/{saved}/file?download=1"' in html and 'data-mime="image/jpeg"' in html
    assert f'<a class="btn" href="/edit/{ids["episode"]}?t=3200&amp;saved={saved}">Edit</a>' in html
    assert f'href="/saved/{saved}?confirm=1" data-open-sheet="remove">Remove</a>' in html
    assert 'class="where" dir="auto">Harbor Lights · S2 E5<' in html          # the title line
    assert re.search(r'<dialog class="sheet" id="remove" aria-labelledby="remove-q">\s*<h2 id="remove-q">Remove this meme\?</h2>', html)
    assert html.count("<button") == 4 and 'data-act="keep"' not in html     # share, copy, and the sheet's cancel and remove
    assert "Press and hold" not in html                                         # script adds that line where it applies


async def test_a_film_names_its_year_and_a_moving_piece_is_a_video_with_sound(env):
    client, app, ids, cfg = env
    saved = history.save(app.state.con, cfg, kind="clip", title="x", item_id=ids["film"], params={"start": 3200},
                         data=b"\x00\x00\x00\x18ftypmp42", mime="video/mp4", thumb=_jpeg())
    html = (await client.get(f"/saved/{saved}")).text
    assert "<video " in html and " controls loop playsinline" in html and " muted" not in html
    assert f'poster="/api/saved/{saved}/thumb"' in html and "The Long Weekend · 1999" in html
    assert "Remove this GIF?" in html


async def test_a_piece_whose_title_left_the_index_has_no_edit_and_still_removes(env):
    client, app, ids, cfg = env
    (saved,) = _keep(app, cfg, item_id=None)
    html = (await client.get(f"/saved/{saved}")).text
    assert ">Edit<" not in html and 'class="where" dir="auto">Harbor Lights 0<' in html
    (odd,) = _keep(app, cfg, item_id=ids["episode"], params={"t": "soon"})      # a row that never knew its moment
    assert ">Edit<" not in (await client.get(f"/saved/{odd}")).text
    (gone,) = _keep(app, cfg, item_id=ids["episode"])
    app.state.con.execute("DELETE FROM item WHERE id = ?", (ids["episode"],))
    app.state.con.commit()
    assert ">Edit<" not in (await client.get(f"/saved/{gone}")).text
    assert (await client.post(f"/saved/{gone}/delete", data={"confirm": "yes"}, follow_redirects=False)).status_code == 303


async def test_a_piece_whose_file_is_missing_still_lists_and_removes(env):
    client, app, _, cfg = env
    (saved,) = _keep(app, cfg)
    for path in cfg.data_dir.rglob(f"{saved}.*"):
        path.unlink()
    assert f'href="/saved/{saved}"' in (await client.get("/saved")).text
    assert (await client.get(f"/saved/{saved}")).status_code == 200
    done = await client.post(f"/saved/{saved}/delete", data={"confirm": "yes"}, follow_redirects=False)
    assert done.status_code == 303 and (await client.get(f"/saved/{saved}")).status_code == 404


async def test_removing_without_script_asks_once_then_removes(env):
    client, app, _, cfg = env
    (saved,) = _keep(app, cfg)
    asked = (await client.get(f"/saved/{saved}?confirm=1")).text
    assert 'name="confirm" value="yes"' in asked and "Remove this meme?" in asked
    assert 'data-send' not in asked and ">Edit<" not in asked and f'href="/saved/{saved}">Cancel</a>' in asked
    first = await client.post(f"/saved/{saved}/delete", data={}, follow_redirects=False)
    assert first.status_code == 303 and first.headers["location"].endswith(f"/saved/{saved}?confirm=1")
    assert (await client.get(f"/saved/{saved}")).status_code == 200
    done = await client.post(f"/saved/{saved}/delete", data={"confirm": "yes"}, follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"].endswith("/saved?deleted=1")
    assert (await client.get(f"/saved/{saved}")).status_code == 404
    assert (await client.get("/saved")).text.count('class="hit"') == 0


async def test_the_remove_post_keeps_its_origin_check(env):
    client, app, _, cfg = env
    (saved,) = _keep(app, cfg)
    r = await client.post(f"/saved/{saved}/delete", data={"confirm": "yes"}, headers={"Origin": "http://evil.example"},
                          follow_redirects=False)
    assert r.status_code == 403
    assert (await client.get(f"/saved/{saved}")).status_code == 200


async def test_an_unknown_piece_is_the_404_page(env):
    client, *_ = env
    r = await client.get("/saved/99999")
    assert r.status_code == 404 and "That is not in Saved any more." in r.text


async def test_hostile_names_and_captions_show_only_escaped(env):
    client, app, _, cfg = env
    hostile = '<img src=x onerror=alert(1)>'
    (saved,) = _keep(app, cfg, item_id=None, title=hostile, params={"t": 1, "caption": hostile})
    for path in ("/saved", f"/saved/{saved}"):
        html = (await client.get(path)).text
        assert hostile not in html and "&lt;img src=x onerror=alert(1)&gt;" in html, path


async def test_a_numbered_address_draws_every_load_up_to_it_and_before_wins(env):
    client, app, _, cfg = env
    _keep(app, cfg, 80)
    two = await client.get("/saved?page=2")
    assert two.text.count('class="hit"') == 72 and 'data-loads="2"' in two.text and 'id="more"' in two.text
    assert (await client.get("/saved?page=3")).text.count('class="hit"') == 80
    assert (await client.get("/saved?page=0")).text.count('class="hit"') == 36
    assert (await client.get("/saved?page=999")).text.count('class="hit"') == 80      # clamped, not refused
    cursor = (await client.get("/saved")).text.split("?before=")[1].split('"')[0]
    assert (await client.get(f"/saved?before={cursor}&page=2")).text.count('class="hit"') == 36   # the cursor wins
