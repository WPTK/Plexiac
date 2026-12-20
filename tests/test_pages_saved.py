# ruff: noqa: F811
"""The saved gallery (`/saved`) and one saved piece (`/saved/{id}`): no browser needed."""
from __future__ import annotations

import re

from plexiac.media import history
from plexiac.web import pages_make
from test_pages_make import _jpeg, _landmarks, env  # noqa: F401  (env is a fixture)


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


async def test_a_saved_item_names_show_season_episode_and_moment(env):
    client, app, _, cfg = env
    ids = _keep(app, cfg, 1)
    grid = (await client.get("/saved")).text
    assert "S02 E05" in grid and '<span class="tc">0:03</span>' in grid
    page = (await client.get(f"/saved/{ids[0]}")).text
    assert "S02 E05" in page and '<span class="tc">0:03</span>' in page
