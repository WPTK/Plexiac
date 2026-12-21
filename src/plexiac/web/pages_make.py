"""HTML pages: the editor, and the saved gallery.

The editor (`/edit/{item}`) renders its frame and the data its script needs on the server: the item, the moment, the
caption and the lines round it. The scripts in `static/js/editor*.js` take over from there; the page needs script.
The old maker addresses (`/make/meme`, `/make/strip`, `/make/clip`) answer 308 to the editor.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from plexiac.index import timing
from plexiac.media import history
from plexiac.web import api, api_media
from plexiac.web.params import MAX_CAPTION, MAX_PANELS, POSITIONS, SIZES, Whole, scene_time
from plexiac.web.params import is_ms as _is_ms
from plexiac.web.render import env, error_page, render, url

router = APIRouter()

CUE_WINDOW = 12             # lines kept on each side of the moment when the page opens
LINES_PAGE = 20             # lines a "more lines" request answers with
PAGE_SIZE = 24              # saved items per page
GRACE_MS = 2000             # a moment this close after a line ends still counts as that line
KINDS = {"meme": "Meme", "strip": "Strip", "clip": "Clip"}
MODES = ("meme", "strip", "gif")
KIND_MODE = {"meme": "meme", "strip": "strip", "clip": "gif"}    # the mode a saved piece reopens in
STRIP_WIDTHS = {"small": 480, "medium": 720, "large": 1080}      # the strip's width for each Size
PRESET_SIZE = {"small": "small", "universal": "medium", "discord": "large", "full": "large"}   # the Size each clip preset stands for
BUILT_MODES = MODES         # the modes the editor can open; an unknown word falls back to the first
HEIGHTS = {"small": 480, "medium": 720, "large": 1080}
NOT_FOUND = "That title could not be found. It may have been removed from the library."


# --- moments and lines -------------------------------------------------------------------------------------------

def clock(ms: int) -> str:
    """12:41 or 1:02:15."""
    s = max(0, int(ms)) // 1000
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _mmss(ms: int, tenths: bool = False) -> str:
    """The time as the editor shows it: 19:37, or 19:37.8 with tenths."""
    ms = max(0, int(ms))
    return f"{clock(ms)}.{ms % 1000 // 100}" if tenths else clock(ms)


env.filters["mmss"] = _mmss


def current_cue(cues: list[dict], t: int) -> dict | None:
    """The line spoken at `t`, or the last one that ended just before it."""
    best = None
    for cue in cues:
        if cue["start_ms"] <= t < cue["end_ms"]:
            return cue
        if cue["end_ms"] <= t < cue["end_ms"] + GRACE_MS:
            best = cue
    return best


_DASH = r"[-\u2013\u2014]"


def caption_from_line(text: str) -> str:
    """The words of a line as a caption: speaker dashes removed, each speaker's part on its own row.

    "- I support you. - How?" becomes two rows. A dash inside a line that does not begin with one is left alone.
    shortcut: a hyphen between spaces inside a dialogue line also splits; real lines rarely have one, revisit if they do.
    """
    rows: list[str] = []
    for row in str(text).replace("\r", "").split("\n"):
        row = row.strip()
        if re.match(rf"{_DASH}\s*\S", row):
            parts = re.split(rf"\s+{_DASH}\s+", re.sub(rf"^{_DASH}\s*", "", row))
            rows.extend(p.strip() for p in parts if p.strip())
        elif row:
            rows.append(row)
    return "\n".join(rows)


def _clamp(t: int, duration: int) -> int:
    return max(0, min(t, duration - 1)) if duration else max(0, t)


def _describe(info: dict[str, Any]) -> dict[str, Any]:
    episode = info["kind"] == "episode"
    short_se = f"S{info['season']} E{info['episode']}" if episode and info["season"] is not None \
        and info["episode"] is not None else None
    title = (info["show_title"] or info["title"]) if episode else info["title"]
    year = None if episode else info["year"]
    return {"id": info["id"], "kind": info["kind"], "duration_ms": info["duration_ms"] or 0, "title": title,
            "where": " \u00b7 ".join(str(p) for p in (title, short_se or year) if p)}


def _lines(con: sqlite3.Connection, item_id: int, offset: int, *, around_t: int | None = None, after: int | None = None,
           before: int | None = None, limit: int = LINES_PAGE) -> dict[str, Any]:
    """Lines as the script shows them (offset applied) and whether more exist on either side."""
    if after is not None:
        rows = con.execute("SELECT seq, start_ms, end_ms, text FROM cue WHERE item_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                           (item_id, after, limit)).fetchall()
    elif before is not None:
        rows = con.execute("SELECT seq, start_ms, end_ms, text FROM cue WHERE item_id = ? AND seq < ? "
                           "ORDER BY seq DESC LIMIT ?", (item_id, before, limit)).fetchall()[::-1]
    else:
        centre = timing.seq_at(con, item_id, around_t or 0, offset)
        if centre is None:
            first = con.execute("SELECT MIN(seq) FROM cue WHERE item_id = ?", (item_id,)).fetchone()[0]
            centre = first if first is not None else 0
        rows = con.execute("SELECT seq, start_ms, end_ms, text FROM cue WHERE item_id = ? AND seq BETWEEN ? AND ? "
                           "ORDER BY seq", (item_id, centre - CUE_WINDOW, centre + CUE_WINDOW)).fetchall()
    lines = [{"seq": r["seq"], "start_ms": timing.shown(r["start_ms"], offset), "end_ms": timing.shown(r["end_ms"], offset),
              "text": r["text"]} for r in rows]
    if not lines:
        return {"lines": [], "more_before": False, "more_after": False}
    low, high = con.execute("SELECT MIN(seq), MAX(seq) FROM cue WHERE item_id = ?", (item_id,)).fetchone()
    return {"lines": lines, "more_before": lines[0]["seq"] > low, "more_after": lines[-1]["seq"] < high}


# --- what a saved piece remembers ------------------------------------------------------------------------------------

def _box_text(boxes: Any) -> tuple[str, str | None]:
    """The words and the position of the first caption box of a render body ("", None when it has none)."""
    box = boxes[0] if isinstance(boxes, list) and boxes and isinstance(boxes[0], dict) else None
    if box is None:
        return "", None
    return str(box.get("text", ""))[:MAX_CAPTION], box.get("position") if box.get("position") in POSITIONS else None


def restore_from_params(params: Any) -> dict[str, Any]:
    """The editor state a saved entry reopens with: t, caption, position, size (each only when the entry has it), and
    for a strip its `frames` ({t, caption} each), for a GIF its `end` and `file` ("gif" or "video").

    Entries come in two shapes: the editor's own (the render body: boxes, height, panels, preset) and the plain keys of
    an upload (caption, position, size, panels with a caption each). Rows from before any of it existed give less, never
    an error."""
    out: dict[str, Any] = {}
    if not isinstance(params, dict):
        return out
    t = scene_time(params)
    if t is not None:
        out["t"] = t
    boxes = params.get("boxes")
    if isinstance(boxes, list):
        out["caption"], position = _box_text(boxes)
        if position:
            out["position"] = position
    panels = params.get("panels")
    if isinstance(panels, list):
        frames = []
        for panel in panels[:MAX_PANELS]:
            if not isinstance(panel, dict) or not _is_ms(panel.get("t")):
                continue
            text, position = _box_text(panel.get("boxes"))
            if not text and isinstance(panel.get("caption"), str):
                text = panel["caption"][:MAX_CAPTION]
            frames.append({"t": panel["t"], "caption": text})
            if position and "position" not in out:
                out["position"] = position
        if len(frames) >= 2:
            out["frames"] = frames
            out["t"] = frames[0]["t"]
            out["caption"] = frames[0]["caption"]
    if isinstance(params.get("caption"), str):
        out["caption"] = params["caption"][:MAX_CAPTION]
    if params.get("position") in POSITIONS:
        out["position"] = params["position"]
    if params.get("size") in SIZES:
        out["size"] = params["size"]
    elif isinstance(params.get("height"), int):
        out["size"] = min(HEIGHTS, key=lambda name: abs(HEIGHTS[name] - params["height"]))
    elif isinstance(params.get("width"), int):
        out["size"] = min(STRIP_WIDTHS, key=lambda name: abs(STRIP_WIDTHS[name] - params["width"]))
    elif params.get("preset") in PRESET_SIZE:
        out["size"] = PRESET_SIZE[params["preset"]]
    if _is_ms(params.get("start")) and _is_ms(params.get("end")) and params["end"] > params["start"]:
        out["end"] = params["end"]
    if params.get("format") in ("gif", "webp", "mp4"):
        out["file"] = "video" if params["format"] == "mp4" and params.get("sound") is True else "gif"
    return out


def _edit_load(request: Request, item_id: int, t: int | None, saved_id: int | None) -> dict[str, Any]:
    """Everything the editor opens with. Runs in a worker thread. Raises api.ApiError(404) for an unknown item."""
    info = api.item(request, item_id)
    con = api._read(request)
    offset = info["sub_offset_ms"] or 0
    restored: dict[str, Any] = {}
    if saved_id is not None:
        own = request.app.state.con_factory()
        try:
            entry, _ = history.get(own, request.app.state.media.cfg, saved_id)
            if entry.get("item_id") == item_id:
                restored = restore_from_params(entry["params"])
                restored["mode"] = KIND_MODE.get(entry.get("kind"), "meme")
        except KeyError:
            pass
        finally:
            own.close()
    if t is None:
        t = restored.get("t", 0)
    t = _clamp(t, info["duration_ms"] or 0)
    around = _lines(con, item_id, offset, around_t=t)
    caption = restored.get("caption")
    if caption is None:
        cue = current_cue(around["lines"], t)
        caption = caption_from_line(cue["text"]) if cue else ""
    return {"info": info, "t": t, "around": around, "caption": caption, "restored": restored, "offset": offset}


def _clamp_frames(frames: list[dict[str, Any]] | None, duration: int) -> list[dict[str, Any]] | None:
    """A saved strip's frame times stay inside the file, as the main moment and the GIF end do."""
    if not frames:
        return frames
    return [{**f, "t": _clamp(f["t"], duration)} for f in frames]


def _edit_data(request: Request, loaded: dict[str, Any], mode: str, end: int | None = None) -> dict[str, Any]:
    desc = _describe(loaded["info"])
    restored = loaded["restored"]
    t = loaded["t"]
    duration = loaded["info"]["duration_ms"] or 0
    end = end if end is not None else restored.get("end")
    if mode != "gif" or end is None or end <= t:
        end = None
    elif duration:
        end = min(end, duration)
    return {"item": desc, "t": t, "mode": mode, "modes": list(BUILT_MODES),
            "caption": loaded["caption"], "captionAuto": "caption" not in restored,
            "position": restored.get("position"), "size": restored.get("size"), "file": restored.get("file"),
            "frames": _clamp_frames(restored.get("frames"), duration) if mode == "strip" else None, "end": end,
            "restored": bool(restored), "offsetMs": loaded["offset"], "heights": HEIGHTS, **loaded["around"]}


@router.get("/edit/{item}", response_class=HTMLResponse)
async def editor_page(request: Request, item: Whole, t: Whole | None = None, mode: str | None = None,
                      end: Whole | None = None, saved: Whole | None = None) -> HTMLResponse:
    try:
        loaded = await run_in_threadpool(_edit_load, request, item, t, saved)
    except api.ApiError as e:
        if e.status == 404:
            return error_page(request, 404, NOT_FOUND)
        raise
    if mode not in BUILT_MODES:                      # no word, or one we do not know: a saved piece's own mode, else Meme
        mode = loaded["restored"].get("mode", BUILT_MODES[0])
    data = _edit_data(request, loaded, mode, end)
    # The app sends Referrer-Policy: no-referrer, so the page before is not readable here. The browser still says,
    # in Sec-Fetch-Site, whether this navigation came from a page of this site; the back arrow uses that.
    data["fromSite"] = request.headers.get("sec-fetch-site") == "same-origin"
    response = render(request, "edit.html", title=data["item"]["title"], nav="search", data=data,
                      caption=data["caption"],
                      frame_src=f"{url(request, '/api/frame')}?item={item}&t={data['t']}&h=720",
                      hold_label="Press and hold the picture to share or copy it.")
    response.headers["Vary"] = "Sec-Fetch-Site"
    return response


@router.get("/edit/{item}/lines")
async def editor_lines(request: Request, item: Whole, t: Whole | None = None, after: Whole | None = None,
                       before: Whole | None = None) -> Response:
    """Lines for the script: round a moment (`t`), after a line (`after`) or before one (`before`), by seq."""
    def work() -> dict[str, Any]:
        info = api.item(request, item)
        return _lines(api._read(request), item, info["sub_offset_ms"] or 0, around_t=max(0, t or 0), after=after,
                      before=before)
    try:
        return JSONResponse(await run_in_threadpool(work))
    except api.ApiError as e:
        return JSONResponse({"error": e.message}, status_code=e.status)


# --- the old addresses ---------------------------------------------------------------------------------------------

def _to_editor(request: Request, mode: str, item: int | None, t: int | None, start: int | None = None,
               end: int | None = None) -> Response:
    if item is None or item < 1:
        return RedirectResponse(url(request, "/"), status_code=303)
    at = start if start is not None else t
    query = urlencode({k: v for k, v in (("t", at), ("end", end if start is not None else None), ("mode", mode))
                       if v is not None})
    return RedirectResponse(f"{url(request, '/edit/' + str(item))}?{query}", status_code=308)


@router.get("/make/meme")
async def old_meme(request: Request, item: Whole | None = None, t: Whole | None = None) -> Response:
    return _to_editor(request, "meme", item, t)


@router.get("/make/strip")
async def old_strip(request: Request, item: Whole | None = None, t: Whole | None = None) -> Response:
    return _to_editor(request, "strip", item, t)


@router.get("/make/clip")
async def old_clip(request: Request, item: Whole | None = None, t: Whole | None = None,
                   start: Whole | None = None, end: Whole | None = None) -> Response:
    return _to_editor(request, "gif", item, t, start, end)


# --- saved --------------------------------------------------------------------------------------------------------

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

