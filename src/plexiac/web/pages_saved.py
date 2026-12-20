"""HTML pages: the saved gallery (`/saved`) and one saved piece (`/saved/{id}`)."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from plexiac.media import history
from plexiac.web import api_media
from plexiac.web.pages_make import KINDS, PAGE_SIZE, clock
from plexiac.web.params import Whole, scene_time
from plexiac.web.render import error_page, render, url

router = APIRouter()


def _when(epoch: int) -> str:
    d = datetime.fromtimestamp(epoch)
    return f"{d:%b} {d.day}, {d.year}"


def _size_text(n: int) -> str:
    return f"{n / 1_000_000:.1f} MB" if n >= 1_000_000 else f"{max(1, round(n / 1000))} KB"


def _saved_view(row: dict) -> dict[str, Any]:
    entry = api_media._entry(row)
    entry["kind_label"] = KINDS.get(row["kind"], row["kind"].title())
    entry["when"] = _when(row["created_at"])
    entry["iso"] = datetime.fromtimestamp(row["created_at"]).isoformat(timespec="minutes")
    entry["animated"] = row["mime"] in ("video/mp4", "image/gif", "image/webp") and row["kind"] == "clip"
    entry["video"] = row["mime"] == "video/mp4"
    return entry


def _with_source(con: sqlite3.Connection, entry: dict) -> dict:
    """Say which show, season and episode (or film and year) and moment a saved item came from, as a search result
    does, so two memes from one show can be told apart. `entry["source"]` is None when the item left the library."""
    row = con.execute("SELECT kind, title, show_title, season, episode, year FROM item WHERE id = ?",
                      (entry["item"],)).fetchone() if entry.get("item") else None
    entry["source"] = None
    if row is not None:
        episode = row["kind"] == "episode"
        has_se = episode and row["season"] is not None and row["episode"] is not None
        entry["source"] = {
            "title": (row["show_title"] or row["title"]) if episode else row["title"],
            "se": f"S{row['season']:02d} E{row['episode']:02d}" if has_se else None,
            "year": None if episode else row["year"],
            "tc": clock(scene_time(entry.get("params") or {}) or 0)}
    return entry


def _saved_page(request: Request, before: int | None) -> tuple[list[dict], int | None]:
    con = request.app.state.con_factory()
    try:
        rows = history.listing(con, limit=PAGE_SIZE, before_id=before)
        entries = [_with_source(con, _saved_view(r)) for r in rows]
    finally:
        con.close()
    more = rows[-1]["id"] if len(rows) == PAGE_SIZE else None
    return entries, more


@router.get("/saved", response_class=HTMLResponse)
async def saved_page(request: Request, before: Whole | None = None, deleted: Whole = 0) -> HTMLResponse:
    entries, more = await run_in_threadpool(_saved_page, request, before)
    return render(request, "saved.html", title="Saved", nav="saved", entries=entries, more=more,
                  page_size=PAGE_SIZE, deleted=bool(deleted))


def _saved_one(request: Request, saved_id: int) -> dict | None:
    con = request.app.state.con_factory()
    try:
        try:
            entry, _ = history.get(con, request.app.state.media.cfg, saved_id)
        except KeyError:
            return None
        view = _with_source(con, _saved_view(entry))
        view["params"] = entry["params"]
        return view
    finally:
        con.close()


def _scene_link(request: Request, entry: dict) -> str | None:
    if not entry.get("item"):
        return None
    t = scene_time(entry.get("params") or {})
    if t is None:                       # a row saved before params were checked; no link beats a 500 page
        return None
    return f"{url(request, '/edit/' + str(entry['item']))}?t={t}&saved={entry['id']}"


@router.get("/saved/{saved_id}", response_class=HTMLResponse)
async def saved_item_page(request: Request, saved_id: Whole, confirm: Whole = 0) -> HTMLResponse:
    entry = await run_in_threadpool(_saved_one, request, saved_id)
    if entry is None:
        return error_page(request, 404, "That saved item is gone. It may have been deleted.")
    return render(request, "saved_item.html", title=entry["title"], nav="saved", entry=entry, confirm=bool(confirm),
                  scene_link=_scene_link(request, entry), size_text=_size_text(entry["bytes"]),
                  mime_name=entry["mime"].split("/")[1].upper())


@router.post("/saved/{saved_id}/delete")
async def saved_delete_page(request: Request, saved_id: Whole) -> Response:
    """The delete form without scripts. It asks for `confirm=yes`; the page shows that form after Delete is pressed."""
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
    return RedirectResponse(url(request, "/saved?deleted=1"), status_code=303)

