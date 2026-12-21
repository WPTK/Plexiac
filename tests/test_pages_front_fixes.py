# ruff: noqa: F811
"""Route-level checks for the front-end fixes of milestone 3 that belong to the maker and saved pages: the saved gallery's
source line, the no-script Save link and the button wording. The
search page's own checks (history headers, page numbers, empty states, wording) live in test_pages_search.py."""
from __future__ import annotations

import re

from plexiac.web import pages_make
from test_pages_make import _add_item, _keep, env  # noqa: F401  (env is a fixture)

ARABIC = "مرحبا بالعالم"


async def test_an_arabic_line_is_marked_in_the_clip_lines(env):
    client, app, _, _ = env
    item = _add_item(app.state.con, "Arabic Harbor", cues=[(1000, 3000, ARABIC)])
    clip = (await client.get(f"/make/clip?item={item}&start=1000&end=3000")).text
    assert f'<span dir="auto">{ARABIC}</span>' in clip


# ---- F6: Save without script -------------------------------------------------------------------------------------

async def test_save_without_script_downloads_the_captioned_picture(env, monkeypatch):
    client, _, ids, _ = env

    async def fake(request, kind, *args, **kwargs):
        return {"src": "data:image/jpeg;base64,AAAA", "name": f"{kind}.jpg"}
    monkeypatch.setattr(pages_make, "_render_posted", fake)
    meme = await client.post("/make/meme", data={"item": ids["episode"], "t": "3300", "text-1": "hello", "pos-1": "bottom"})
    assert re.search(r'data-act="save" href="data:image/jpeg;base64,AAAA" download="meme.jpg"', meme.text)
    strip = await client.post("/make/strip", data={"item": ids["episode"], "t": "3300", "pt-0": "3300", "ptext-0": "hi",
                                                    "pt-1": "5600", "ptext-1": "there"})
    assert re.search(r'data-act="save" href="data:image/jpeg;base64,AAAA" download="strip.jpg"', strip.text)


# ---- D5: a saved item says where it came from --------------------------------------------------------------------

async def test_a_saved_item_names_show_season_episode_and_moment(env):
    client, app, _, cfg = env
    ids = _keep(app, cfg, 1)
    grid = (await client.get("/saved")).text
    assert "S02 E05" in grid and '<span class="tc">0:03</span>' in grid
    page = (await client.get(f"/saved/{ids[0]}")).text
    assert "S02 E05" in page and '<span class="tc">0:03</span>' in page


# ---- D4, D6: one wording ----------------------------------------------------------------------------------------

async def test_the_make_buttons_are_named_the_same_way(env):
    client, _, ids, _ = env
    meme = (await client.get(f"/make/meme?item={ids['episode']}&t=3300")).text
    strip = (await client.get(f"/make/strip?item={ids['episode']}&t=3300")).text
    clip = (await client.get(f"/make/clip?item={ids['episode']}&start=3200&end=5000")).text
    assert ">Make meme</button>" in meme and ">Make strip</button>" in strip and "<span>Make clip</span>" in clip
    assert "Make the picture" not in meme + strip and "Make the clip" not in clip.split('id="make-status">')[0]


