"""HTML pages: the saved gallery (`/saved`) and one saved piece (`/saved/{id}`)."""
from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from plexiac.media import history
from plexiac.web import api_media
from plexiac.web.pages_make import restore_from_params
from plexiac.web.params import Whole, scene_time
from plexiac.web.render import error_page, render, url

router = APIRouter()

PAGE_SIZE = 36              # pieces per load, as on the results wall
MAX_THROUGH_PAGES = 30      # loads a numbered address (`?page=N`) draws in one answer, as on the results page


# What a piece is called on screen. A moving piece is a GIF whatever its file type (the file type is an option).
KIND_WORDS = {"meme": "meme", "strip": "strip", "clip": "GIF"}
# The same words as a name, for a piece with no title and no source.
KIND_NAMES = {"meme": "Meme", "strip": "Strip", "clip": "GIF"}


def _saved_view(row: dict) -> dict[str, Any]:
    entry = api_media._entry(row)
    entry["kind_word"] = KIND_WORDS.get(row["kind"], "piece")
    entry["moving"] = row["kind"] == "clip" and row["mime"] in ("video/mp4", "image/gif", "image/webp")
    entry["video"] = row["mime"] == "video/mp4"
    return entry


def _with_source(con: sqlite3.Connection, entry: dict) -> dict:
    """Say which title (and year, or season and episode) a saved piece came from. `entry["source"]` is None when the
    title left the library; `entry["name"]` is the words that name the piece (alt text and the title line), and
    `entry["alt"]` the same, led by the caption when it kept one."""
    row = con.execute("SELECT kind, title, show_title, season, episode, year FROM item WHERE id = ?",
                      (entry["item"],)).fetchone() if entry.get("item") else None
    entry["source"] = None
    name = entry["title"]
    if row is not None:
        episode = row["kind"] == "episode"
        has_se = episode and row["season"] is not None and row["episode"] is not None
        title = (row["show_title"] or row["title"]) if episode else row["title"]
        extra = f"S{row['season']} E{row['episode']}" if has_se else (None if episode else row["year"])
        entry["source"] = {"title": title, "extra": extra}
        name = " · ".join(str(p) for p in (title, extra) if p)
    entry["name"] = name or KIND_NAMES.get(entry["kind"], "Piece")
    caption = restore_from_params(entry.get("params")).get("caption")
    entry["alt"] = caption or entry["name"]
    return entry


def _saved_page(request: Request, before: int | None, loads: int = 1) -> tuple[list[dict], int | None]:
    """The first `loads` loads in one go (a numbered address redraws what "Show more" had added), or one load after the
    cursor `before`."""
    size = PAGE_SIZE * loads
    con = request.app.state.con_factory()
    try:
        rows = history.listing(con, limit=size + 1, before_id=before)     # one extra row says whether more follow
        rows, extra = rows[:size], len(rows) > size
        entries = [_with_source(con, _saved_view(r)) for r in rows]
    finally:
        con.close()
    more = rows[-1]["id"] if extra else None
    return entries, more


@router.get("/saved", response_class=HTMLResponse)
async def saved_page(request: Request, before: Whole | None = None, page: Whole = 1) -> HTMLResponse:
    """`?before=` is the plain "Show more" link; `?page=N` is the address script puts on the page after N loads, so Back
    to it draws all N again (a cursor address would draw the last load alone)."""
    loads = 1 if before is not None else min(max(page, 1), MAX_THROUGH_PAGES)
    entries, more = await run_in_threadpool(_saved_page, request, before, loads)
    return render(request, "saved.html", title="Saved", nav="saved", entries=entries, more=more, loads=loads,
                  removed="deleted" in request.query_params)


def _saved_one(request: Request, saved_id: int) -> dict | None:
    con = request.app.state.con_factory()
    try:
        try:
            entry, _ = history.get(con, request.app.state.media.cfg, saved_id)
        except KeyError:
            return None
        return _with_source(con, _saved_view(entry))
    finally:
        con.close()


def _edit_link(request: Request, entry: dict) -> str | None:
    """Where Edit goes: the editor at the moment this piece was made. None when the title is gone from the index or
    the piece never knew its moment (a row from before params were checked)."""
    if not entry.get("item") or entry["source"] is None:
        return None
    t = scene_time(entry.get("params") or {})
    if t is None:
        return None
    return f"{url(request, '/edit/' + str(entry['item']))}?t={t}&saved={entry['id']}"


@router.get("/saved/{saved_id}", response_class=HTMLResponse)
async def saved_item_page(request: Request, saved_id: Whole, confirm: Whole = 0) -> HTMLResponse:
    entry = await run_in_threadpool(_saved_one, request, saved_id)
    if entry is None:
        return error_page(request, 404, "That is not in Saved any more.")
    return render(request, "saved_item.html", title=entry["title"] or "Saved", nav="saved", entry=entry, confirm=bool(confirm),
                  edit_link=_edit_link(request, entry))


@router.post("/saved/{saved_id}/delete")
async def saved_delete_page(request: Request, saved_id: Whole) -> Response:
    """Remove a piece. The form carries `confirm=yes`; without it the answer is the page that asks first."""
    form = await request.form()
    if form.get("confirm") != "yes":
        return RedirectResponse(url(request, f"/saved/{saved_id}?confirm=1"), status_code=303)

    def work() -> None:
        con = request.app.state.con_factory()
        try:
            history.delete(con, request.app.state.media.cfg, saved_id)
        finally:
            con.close()
    await run_in_threadpool(work)
    api_media._flush_links_later(request)         # the bucket is asked after the answer is ready
    return RedirectResponse(url(request, "/saved?deleted=1"), status_code=303)

