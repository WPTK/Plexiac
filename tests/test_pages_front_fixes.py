# ruff: noqa: F811
"""Route-level checks for the front-end fixes of milestone 3 that belong to the maker and saved pages: the saved gallery's
source line, the no-script Save link and the button wording. The
search page's own checks (history headers, page numbers, empty states, wording) live in test_pages_search.py."""
from __future__ import annotations

from test_pages_make import _add_item, _keep, env  # noqa: F401  (env is a fixture)

ARABIC = "مرحبا بالعالم"




# ---- D5: a saved item says where it came from --------------------------------------------------------------------

async def test_a_saved_item_names_show_season_episode_and_moment(env):
    client, app, _, cfg = env
    ids = _keep(app, cfg, 1)
    grid = (await client.get("/saved")).text
    assert "S02 E05" in grid and '<span class="tc">0:03</span>' in grid
    page = (await client.get(f"/saved/{ids[0]}")).text
    assert "S02 E05" in page and '<span class="tc">0:03</span>' in page


# ---- D4, D6: one wording ----------------------------------------------------------------------------------------

