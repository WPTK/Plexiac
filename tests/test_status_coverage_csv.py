"""The list of titles without usable subtitles, saved as a spreadsheet file for a separate downloader."""
from __future__ import annotations

import csv
import io

from plexiac.db import transaction
from test_crawler_support import add_item
from test_pages_admin import add_library, cfg  # noqa: F401
from test_pages_admin import site as _site

site = _site        # the page tests' app fixture, under the name pytest looks for


def mf(site, rel: str) -> str:
    """A Plex path that is under the media folder this app was started with."""
    return f"{site.app.state.cfg.media_root.as_posix()}/{rel}"


def parse(response) -> list[list[str]]:
    text = response.content.decode("utf-8")
    assert text.startswith("﻿")
    return list(csv.reader(io.StringIO(text[1:])))


async def test_the_list_of_titles_without_subtitles_can_be_saved(site):
    con = site.app.state.con
    lib = add_library(con)
    add_item(con, lib, "The Long Weekend", lane=None, state="none", file=mf(site, "Films/The Long Weekend (1999).mkv"))
    add_item(con, lib, "Has Subtitles", lane=None, state="indexed")
    r = await site.get("/status/coverage.csv?state=none")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = parse(r)
    assert rows[0] == ["file", "sidecar", "show", "title", "season", "episode"]
    assert len(rows) == 2 and rows[1][3] == "The Long Weekend"


async def test_the_list_matches_the_bucket_the_page_shows(site):
    con = site.app.state.con
    a, b = add_library(con), add_library(con, "Second Shift", "show")
    for n in range(3):
        add_item(con, a, f"Film {n}", lane=None, state="bitmap", file=mf(site, f"f{n}.mkv"))
        add_item(con, b, f"Episode {n}", lane=None, state="bitmap", show="Second Shift", file=mf(site, f"e{n}.mkv"))
    page = (await site.get("/status/coverage?state=bitmap")).text
    every = parse(await site.get("/status/coverage.csv?state=bitmap"))[1:]
    assert len(every) == 6 and all(r[3] in page or r[2] in page for r in every)
    one = parse(await site.get(f"/status/coverage.csv?state=bitmap&library={b}"))[1:]
    assert [r[3] for r in one] == ["Episode 0", "Episode 1", "Episode 2"]


async def test_the_sidecar_name_is_the_video_name_with_en_srt(site):
    con = site.app.state.con
    add_item(con, add_library(con), "Weekend", lane=None, state="none", file=mf(site, "Films/The Long Weekend (1999).mkv"))
    row = parse(await site.get("/status/coverage.csv?state=none"))[1]
    assert row[0].endswith("The Long Weekend (1999).mkv")
    assert row[1] == row[0].rsplit(".", 1)[0] + ".en.srt"


async def test_the_list_has_paths_below_the_media_folder_never_the_folder_itself(site):
    con = site.app.state.con
    add_item(con, add_library(con), "Weekend", lane=None, state="none", file=mf(site, "Films/weekend.mkv"))
    row = parse(await site.get("/status/coverage.csv?state=none"))[1]
    assert row[0] == "Films/weekend.mkv" and row[1] == "Films/weekend.en.srt"


async def test_a_file_outside_the_media_folders_is_not_listed(site):
    con = site.app.state.con
    add_item(con, add_library(con), "Elsewhere", lane=None, state="none", file="/elsewhere/x.mkv")
    assert len(parse(await site.get("/status/coverage.csv?state=none"))) == 1


async def test_a_title_starting_with_an_equals_sign_is_quoted_in_the_csv(site):
    con = site.app.state.con
    for title in ("=HYPERLINK(\"x\")", "+1", "-1", "@SUM(A1)"):
        add_item(con, add_library(con, title), title, lane=None, state="none", file=mf(site, "a.mkv"))
    titles = [r[3] for r in parse(await site.get("/status/coverage.csv?state=none"))[1:]]
    assert sorted(titles) == sorted("'" + t for t in ("=HYPERLINK(\"x\")", "+1", "-1", "@SUM(A1)"))


async def test_unknown_state_is_404(site):
    con = site.app.state.con
    lib = add_library(con)
    for query in ("state=bogus", "state=indexed", "state=pending", f"state=none&library={lib + 99}"):
        assert (await site.get(f"/status/coverage.csv?{query}")).status_code == 404


async def test_a_disabled_library_is_not_listed(site):
    con = site.app.state.con
    on, off = add_library(con), add_library(con, "Concerts")
    add_item(con, on, "Shown", lane=None, state="none", file=mf(site, "a.mkv"))
    add_item(con, off, "Hidden", lane=None, state="none", file=mf(site, "b.mkv"))
    with transaction(con):
        con.execute("UPDATE library SET enabled = 0 WHERE id = ?", (off,))
    assert [r[3] for r in parse(await site.get("/status/coverage.csv?state=none"))[1:]] == ["Shown"]


async def test_a_foreign_host_is_refused_like_every_page(site):
    r = await site.get("/status/coverage.csv?state=none", headers={"host": "evil.example"})
    assert r.status_code == 421


async def test_the_page_links_the_list_for_a_state_that_has_one(site):
    con = site.app.state.con
    lib = add_library(con)
    add_item(con, lib, "A", lane=None, state="none", file=mf(site, "a.mkv"))
    add_item(con, lib, "B", lane=None, state="pending", file=mf(site, "b.mkv"))
    assert 'href="/status/coverage.csv?state=none"' in (await site.get("/status/coverage?state=none")).text
    assert "Save list" not in (await site.get("/status/coverage?state=pending")).text


async def test_a_large_list_is_read_in_pieces(site, monkeypatch):
    """The test client joins the answer, so the pieces are counted where they are read: each read is at most 500 rows."""
    from plexiac.web import pages_admin
    con = site.app.state.con
    lib = add_library(con)
    with transaction(con):
        for n in range(1200):
            add_item(con, lib, f"T{n}", lane=None, state="none", file=mf(site, f"t{n}.mkv"))
    sizes: list[int] = []
    real = pages_admin.export_chunk

    def counting(*args, **kwargs):
        rows, last, more = real(*args, **kwargs)
        sizes.append(len(rows))
        return rows, last, more
    monkeypatch.setattr(pages_admin, "export_chunk", counting)
    assert len(parse(await site.get("/status/coverage.csv?state=none"))) == 1201
    assert sizes == [500, 500, 200]


async def test_the_list_is_not_reachable_through_the_share_link_host(site):
    """A share link names the bucket's public address. That name is not one the app answers to, so the list, which
    needs the same host check as every page, is refused there; and no answer lets another site read it."""
    from plexiac import settings
    con = site.app.state.con
    add_item(con, add_library(con), "Weekend", lane=None, state="none", file=mf(site, "a.mkv"))
    settings.set(con, "links_public_url", "https://links.example")
    r = await site.get("/status/coverage.csv?state=none", headers={"host": "links.example"})
    assert r.status_code == 421 and b"Weekend" not in r.content
    ok = await site.get("/status/coverage.csv?state=none", headers={"Sec-Fetch-Site": "cross-site"})
    assert not any(h.lower().startswith("access-control-") for h in ok.headers)
    assert ok.headers["cross-origin-resource-policy"] == "same-origin"     # what stops another site embedding the answer
