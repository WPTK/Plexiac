"""HTML pages: the meme, strip and clip builders, and the saved gallery.

Every page renders a complete first state on the server (the picture is a plain `<img>` pointing at `/api/frame`, the
caption is prefilled with the line). The scripts in `static/js/make.js` and `clip.js` take over from there. The meme
and strip forms also post to their own page, so they work as a plain document: the server renders the picture and
puts it in the page as a data URI.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import sqlite3
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from plexiac import settings
from plexiac.media import clip as clips
from plexiac.media import history
from plexiac.web import api, api_media
from plexiac.web.render import error_page, render, url

router = APIRouter()

CUE_WINDOW = 12             # lines kept on each side of the moment for the meme and strip pages
CLIP_WINDOW = 50            # lines kept on each side for the clip page (the API allows 50)
GRACE_MS = 2000             # a moment this close after a line ends still counts as that line
MIN_CLIP_MS = 1000          # the shortest clip the page proposes
PAGE_SIZE = 24              # saved items per page
STRIP_DEFAULT = 3           # panels a new strip starts with
PRESET_LABELS = {"discord": "Discord", "universal": "Universal", "small": "Small", "full": "Full size"}
KINDS = {"meme": "Meme", "strip": "Strip", "clip": "Clip"}
FORMAT_HELP = {
    "mp4": "Smallest and sharpest. Plays almost everywhere, with no sound.",
    "webp": "Loops like a picture in most chat apps. Larger than MP4.",
    "gif": "Works everywhere, including old apps. The largest and roughest.",
}
NOT_FOUND = "That scene could not be found. It may have been removed from the library."
NO_ITEM = "Choose a scene first. Search for a line, then pick Meme, Strip or Clip."


# --- moments and lines -------------------------------------------------------------------------------------------

def clock(ms: int) -> str:
    """12:41 or 1:02:15."""
    s = max(0, int(ms)) // 1000
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def current_cue(cues: list[dict], t: int) -> dict | None:
    """The line spoken at `t`, or the last one that ended just before it."""
    best = None
    for cue in cues:
        if cue["start_ms"] <= t < cue["end_ms"]:
            return cue
        if cue["end_ms"] <= t < cue["end_ms"] + GRACE_MS:
            best = cue
    return best


def snap_start(cues: list[dict], ms: int) -> int:
    """Move a start time to the beginning of the line it falls in, or of the next line when it falls in a gap."""
    for cue in cues:
        if cue["start_ms"] <= ms < cue["end_ms"]:
            return cue["start_ms"]
    for cue in cues:
        if cue["start_ms"] >= ms:
            return cue["start_ms"]
    return ms


def snap_end(cues: list[dict], ms: int) -> int:
    """Move an end time to the end of the line it falls in, or of the line before it when it falls in a gap."""
    previous = None
    for cue in cues:
        if cue["start_ms"] < ms <= cue["end_ms"]:
            return cue["end_ms"]
        if cue["end_ms"] <= ms:
            previous = cue
    return previous["end_ms"] if previous else ms


def neighbours(cues: list[dict], t: int, cue: dict | None) -> tuple[int, int]:
    """Start times of the line before and the line after the current one (`t` itself when there is none)."""
    before = [c for c in cues if c["start_ms"] < (cue["start_ms"] if cue else t)]
    after = [c for c in cues if c["start_ms"] > (cue["start_ms"] if cue else t)]
    return (before[-1]["start_ms"] if before else t), (after[0]["start_ms"] if after else t)


def covered(cues: list[dict], start: int, end: int) -> list[dict]:
    return [c for c in cues if c["end_ms"] > start and c["start_ms"] < end]


def _load(request: Request, item_id: int, t: int, radius: int) -> dict[str, Any]:
    """The item and the lines around `t`, through the same functions the JSON API uses. Runs in a worker thread."""
    info = api.item(request, item_id)
    con = api._read(request)
    offset = info["sub_offset_ms"] or 0
    row = con.execute("SELECT seq FROM cue WHERE item_id = ? AND start_ms + ? <= ? ORDER BY seq DESC LIMIT 1",
                      (item_id, offset, t)).fetchone()
    if row is None:
        row = con.execute("SELECT MIN(seq) AS seq FROM cue WHERE item_id = ?", (item_id,)).fetchone()
    around = row["seq"] if row is not None and row["seq"] is not None else None
    lines = api.cues(request, item_id, around=around, radius=radius)["cues"] if around is not None else []
    return {"info": info, "cues": lines, "limits": _limits(con)}


def _limits(con: sqlite3.Connection) -> dict[str, Any]:
    """The same facts `/api/media/limits` answers, read in process."""
    return {
        "presets": [{"name": p.name, "label": PRESET_LABELS.get(p.name, p.name.title()),
                     "budget_bytes": p.budget_bytes, "width": p.width, "fps": p.fps}
                    for p in clips.PRESETS.values()],
        "clip_max_s": settings.get(con, "clip_max_s"),
        "max_boxes": api_media.MAX_BOXES,
        "max_text": api_media.MAX_TEXT,
        "strip_panels": {"min": 2, "max": 4},
    }


def _describe(info: dict[str, Any]) -> dict[str, Any]:
    episode = info["kind"] == "episode"
    se = f"Season {info['season']}, episode {info['episode']}" if episode and info["season"] is not None else None
    return {
        "id": info["id"], "kind": info["kind"], "duration_ms": info["duration_ms"] or 0,
        "title": (info["show_title"] or info["title"]) if episode else info["title"],
        "se": se,
        "short_se": f"S{info['season']:02d} E{info['episode']:02d}" if se and info["episode"] is not None else None,
        "year": None if episode else info["year"],
    }


async def _moment(request: Request, item: int | None, t: int, radius: int):
    """(data, None) for a found item, or (None, page). No item is a friendly page (200); an unknown one is a 404."""
    if item is None or item < 1:
        return None, render(request, "error.html", title="Choose a scene", nav="search", heading="Choose a scene first",
                            message=NO_ITEM)
    try:
        data = await run_in_threadpool(_load, request, item, max(0, t), radius)
    except api.ApiError as e:
        if e.status == 404:
            return None, error_page(request, 404, NOT_FOUND)
        raise
    return data, None


def _clamp(t: int, info: dict[str, Any]) -> int:
    duration = info["duration_ms"] or 0
    return max(0, min(t, duration - 1)) if duration else max(0, t)


def _page_data(item: dict, t: int, cues: list[dict], current: dict | None, limits: dict, **extra: Any) -> dict:
    return {"item": item, "t": t, "cues": cues, "current_seq": current["seq"] if current else None,
            "limits": limits, **extra}


def _frame_url(request: Request, item: int, t: int) -> str:
    return f"{url(request, '/api/frame')}?item={item}&t={t}"


# --- meme ---------------------------------------------------------------------------------------------------------

DEFAULT_STYLE = {"font": "anton", "uppercase": True, "outline": 7}


def _meme_boxes(line: str) -> list[dict]:
    return [{"position": "top", "text": "", "size": 1.0, "align": "center", "x": 0.5, "y": 0.1},
            {"position": "bottom", "text": line, "size": 1.0, "align": "center", "x": 0.5, "y": 0.9}]


async def _meme_response(request: Request, item: int | None, t: int, form: dict[str, Any] | None = None):
    data, failure = await _moment(request, item, t, CUE_WINDOW)
    if failure:
        return failure
    info = data["info"]
    t = _clamp(t, info)
    cue = current_cue(data["cues"], t)
    line = cue["text"] if cue else ""
    boxes, style, result = _meme_boxes(line), dict(DEFAULT_STYLE), None
    if form is not None:
        boxes, style = _boxes_from_form(form), _style_from_form(form)
        result = await _render_posted(request, "meme", item, t, boxes, style, form)
    desc = _describe(info)
    prev_line_t, next_line_t = neighbours(data["cues"], t, cue)
    return render(request, "meme.html", title="Make a meme", nav="search", item=desc, t=t, tc=clock(t), line=line,
                  boxes=boxes, style=style, result=result, frame_src=_frame_url(request, desc["id"], t),
                  prev_line_t=prev_line_t, next_line_t=next_line_t, max_boxes=api_media.MAX_BOXES,
                  data=_page_data(desc, t, data["cues"], cue, data["limits"], boxes=boxes, style=style))


@router.get("/make/meme", response_class=HTMLResponse)
async def meme_page(request: Request, item: int | None = None, t: int = 0) -> HTMLResponse:
    return await _meme_response(request, item, t)


@router.post("/make/meme", response_class=HTMLResponse)
async def meme_post(request: Request) -> HTMLResponse:
    form = dict((await request.form()).multi_items())
    return await _meme_response(request, _int(form.get("item")), _int(form.get("t")) or 0, form)


# --- form fields (the page without scripts) -----------------------------------------------------------------------

def _int(value: Any) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _float(value: Any, default: float, low: float, high: float) -> float:
    try:
        return max(low, min(high, float(str(value))))
    except (TypeError, ValueError):
        return default


def _boxes_from_form(form: dict[str, Any], prefix: str = "") -> list[dict]:
    """Boxes are numbered: text-0, size-0, align-0, pos-0, x-0, y-0, text-1, ..."""
    indexes = sorted({int(m.group(1)) for k in form if (m := re.fullmatch(rf"{prefix}text-(\d+)", k))})
    boxes = []
    for i in indexes[:api_media.MAX_BOXES]:
        position = form.get(f"{prefix}pos-{i}")
        align = form.get(f"{prefix}align-{i}")
        boxes.append({
            "position": position if position in ("top", "bottom", "custom") else "bottom",
            "text": str(form.get(f"{prefix}text-{i}", ""))[:api_media.MAX_TEXT],
            "size": _float(form.get(f"{prefix}size-{i}"), 1.0, 0.3, 3.0),
            "align": align if align in ("left", "center", "right") else "center",
            "x": _float(form.get(f"{prefix}x-{i}"), 0.5, 0, 1),
            "y": _float(form.get(f"{prefix}y-{i}"), 0.9, 0, 1),
        })
    return boxes


def _style_from_form(form: dict[str, Any]) -> dict[str, Any]:
    return {"font": form.get("font") if form.get("font") in ("anton", "noto") else "anton",
            "uppercase": "uppercase" in form,
            "outline": int(_float(form.get("outline"), 7, 0, 20))}


def _api_style(style: dict[str, Any]) -> dict[str, Any]:
    return {"font": style["font"], "uppercase": style["uppercase"], "stroke_ratio": style["outline"] / 100}


def _api_boxes(boxes: list[dict]) -> list[dict]:
    return [b for b in boxes if b["text"].strip()]


async def _render_posted(request: Request, kind: str, item: int | None, t: int, boxes: list[dict],
                         style: dict[str, Any], form: dict[str, Any], panels: list[dict] | None = None) -> dict:
    """Render a posted form in process. The answer is a data URI the page shows, or a message for a notice."""
    try:
        if kind == "meme":
            body = api_media.MemeIn.model_validate({"item": item, "t": t, "boxes": _api_boxes(boxes),
                                                    "style": _api_style(style)})
            data, _ = await api_media._meme(request.app.state.media, body, asyncio.Event())
        else:
            body = api_media.StripIn.model_validate({
                "panels": [{"item": item, "t": p["t"], "boxes": _api_boxes(p["boxes"])} for p in panels or []],
                "style": _api_style(style)})
            data, _ = await api_media._strip(request.app.state.media, body, asyncio.Event())
    except ValidationError as e:
        return {"error": api_media._describe(list(e.errors()))}
    except Exception as e:  # shortcut: any render failure becomes the API's own plain message; revisit if it hides bugs
        failure = api_media._translate(e)
        try:
            message = json.loads(failure.body)["error"]
        except (ValueError, KeyError):
            message = "The picture could not be made. Try again."
        return {"error": message}
    uri = "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
    return {"src": uri, "name": f"{kind}.jpg"}


# --- strip --------------------------------------------------------------------------------------------------------

def _strip_panels(cues: list[dict], cue: dict | None, t: int) -> list[dict]:
    """The matched line and the lines after it (up to three), at least two panels."""
    index = cues.index(cue) if cue in cues else -1
    chosen = cues[index:index + STRIP_DEFAULT] if index >= 0 else []
    panels = []
    for n, c in enumerate(chosen):
        at = t if n == 0 else c["start_ms"] + (c["end_ms"] - c["start_ms"]) // 3
        panels.append({"t": at, "seq": c["seq"], "text": c["text"]})
    if index > 0 and len(panels) < 2:
        before = cues[index - 1]
        panels.insert(0, {"t": before["start_ms"] + (before["end_ms"] - before["start_ms"]) // 3,
                          "seq": before["seq"], "text": before["text"]})
    while len(panels) < 2:
        last = panels[-1]["t"] if panels else t
        panels.append({"t": last + 1500, "seq": None, "text": ""})
    return panels


def _panels_from_form(form: dict[str, Any], limit: int) -> list[dict]:
    indexes = sorted({int(m.group(1)) for k in form if (m := re.fullmatch(r"ptext-(\d+)", k))})
    out = []
    for i in indexes[:limit]:
        t = _int(form.get(f"pt-{i}")) or 0
        out.append({"t": max(0, t), "seq": _int(form.get(f"pseq-{i}")), "text": str(form.get(f"ptext-{i}", ""))})
    return out


async def _strip_response(request: Request, item: int | None, t: int, form: dict[str, Any] | None = None):
    data, failure = await _moment(request, item, t, CUE_WINDOW)
    if failure:
        return failure
    info = data["info"]
    t = _clamp(t, info)
    cue = current_cue(data["cues"], t)
    style, result = dict(DEFAULT_STYLE), None
    panels = _strip_panels(data["cues"], cue, t)
    if form is not None:
        style = _style_from_form(form)
        panels = _panels_from_form(form, 4) or panels
        result = await _render_posted(
            request, "strip", item, t, [], style, form,
            [{"t": p["t"], "boxes": [{"position": "bottom", "text": p["text"], "size": 1.0, "align": "center",
                                       "x": 0.5, "y": 0.9}]} for p in panels])
    desc = _describe(info)
    for p in panels:
        p["frame_src"] = _frame_url(request, desc["id"], p["t"])
        p["tc"] = clock(p["t"])
    return render(request, "strip.html", title="Make a strip", nav="search", item=desc, t=t, tc=clock(t),
                  panels=panels, style=style, result=result, max_panels=4,
                  data=_page_data(desc, t, data["cues"], cue, data["limits"], panels=panels, style=style))


@router.get("/make/strip", response_class=HTMLResponse)
async def strip_page(request: Request, item: int | None = None, t: int = 0) -> HTMLResponse:
    return await _strip_response(request, item, t)


@router.post("/make/strip", response_class=HTMLResponse)
async def strip_post(request: Request) -> HTMLResponse:
    form = dict((await request.form()).multi_items())
    return await _strip_response(request, _int(form.get("item")), _int(form.get("t")) or 0, form)


# --- clip ---------------------------------------------------------------------------------------------------------

def clip_defaults(cues: list[dict], t: int, start: int | None, end: int | None, duration: int) -> tuple[int, int]:
    """Start and end snapped to line boundaries. Without a start the clip begins at the line at `t`; without an end
    it runs to the end of that line (at least a second long)."""
    if start is None:
        cue = current_cue(cues, t)
        start = cue["start_ms"] if cue else t
    else:
        start = snap_start(cues, start)
    if end is None:
        end = snap_end(cues, start + 1)
        end = max(end, start + MIN_CLIP_MS)
    else:
        end = snap_end(cues, end)
        if end <= start:
            end = start + MIN_CLIP_MS
    if duration:
        end = min(end, duration)
        start = min(start, max(0, end - 100))
    return start, end


@router.get("/make/clip", response_class=HTMLResponse)
async def clip_page(request: Request, item: int | None = None, start: int | None = None, end: int | None = None,
                    t: int | None = None) -> HTMLResponse:
    anchor = start if start is not None else (t or 0)
    data, failure = await _moment(request, item, anchor, CLIP_WINDOW)
    if failure:
        return failure
    info, limits = data["info"], data["limits"]
    desc = _describe(info)
    s, e = clip_defaults(data["cues"], anchor, start, end, desc["duration_ms"])
    lines = covered(data["cues"], s, e)
    first = lines[0]["text"] if lines else ""
    caps = limits["clip_max_s"]
    cap_s = caps["mp4"]
    length_ms = e - s
    boxes = [{"position": "top", "text": "", "size": 1.0, "align": "center", "x": 0.5, "y": 0.1},
             {"position": "bottom", "text": first, "size": 1.0, "align": "center", "x": 0.5, "y": 0.9}]
    return render(request, "clip.html", title="Make a clip", nav="search", item=desc, start=s, end=e, tc=clock(s),
                  start_clock=clock(s), end_clock=clock(e), length_s=length_ms / 1000, cap_s=cap_s,
                  over_cap=length_ms > cap_s * 1000, lines=lines, caps=caps, presets=limits["presets"],
                  format_help=FORMAT_HELP, boxes=boxes, style=dict(DEFAULT_STYLE),
                  frame_src=_frame_url(request, desc["id"], s), clock=clock,
                  data=_page_data(desc, s, data["cues"], current_cue(data["cues"], s), limits, start=s, end=e,
                                  boxes=boxes, style=dict(DEFAULT_STYLE)))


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


def _moment_ms(params: dict | None) -> int:
    """The moment a saved item was made from: a meme's `t`, a clip's `start`, a strip's first panel."""
    params = params or {}
    panels = params.get("panels")
    return int(params.get("t", params.get("start", panels[0].get("t") if panels else 0)) or 0)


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
            "tc": clock(_moment_ms(entry.get("params")))}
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
async def saved_page(request: Request, before: int | None = None, deleted: int = 0) -> HTMLResponse:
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
    return f"{url(request, '/scene/' + str(entry['item']))}?t={_moment_ms(entry.get('params'))}"


@router.get("/saved/{saved_id}", response_class=HTMLResponse)
async def saved_item_page(request: Request, saved_id: int, confirm: int = 0) -> HTMLResponse:
    entry = await run_in_threadpool(_saved_one, request, saved_id)
    if entry is None:
        return error_page(request, 404, "That saved item is gone. It may have been deleted.")
    return render(request, "saved_item.html", title=entry["title"], nav="saved", entry=entry, confirm=bool(confirm),
                  scene_link=_scene_link(request, entry), size_text=_size_text(entry["bytes"]),
                  mime_name=entry["mime"].split("/")[1].upper())


@router.post("/saved/{saved_id}/delete")
async def saved_delete_page(request: Request, saved_id: int) -> Response:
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

