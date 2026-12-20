"""HTML pages: search and the scene view.

The pages call the same functions the JSON API uses (`web/api.py`), in the threadpool, never over HTTP. Each page is
a plain document first (links and GET forms); htmx swaps the results fragment and the facet fragment on top of it.
"""
from __future__ import annotations

import logging
import sqlite3
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from plexiac import models
from plexiac.crawler.worker import WAITING
from plexiac.index import timing
from plexiac.web import api
from plexiac.web.params import Whole
from plexiac.web.render import env, render, url

log = logging.getLogger(__name__)
router = APIRouter()

PAGE_SIZE = 20
SHOW_TOP = 8            # values listed before "Show all"
FILTER_BOX_FROM = 12    # facets with more values than this get a type-to-filter box
CUE_RADIUS = 6

FACET_LABELS = {
    "library": "Library", "kind": "Type", "show": "Show", "season": "Season", "decade": "Decade", "year": "Year",
    "genre": "Genre", "actor": "Cast", "director": "Director", "collection": "Collection", "studio": "Studio",
    "resolution": "Picture size", "hdr": "Dynamic range", "watched": "Watched", "sub_source": "Subtitles from",
}
VALUE_LABELS = {
    "kind": {"episode": "Episodes", "movie": "Films"},
    "watched": {"watched": "Watched", "unwatched": "Not watched"},
}
OPEN_BY_DEFAULT = frozenset({"library", "kind"})


# ---- small helpers used by the templates ----------------------------------------------------------------------

def timecode(ms: int | None) -> str:
    """m:ss, or h:mm:ss from one hour."""
    seconds = max(0, int(ms or 0)) // 1000
    h, m, s = seconds // 3600, seconds // 60 % 60, seconds % 60
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def offset_words(ms: int | None) -> str:
    """The subtitle timing in words: "No adjustment", "Subtitles shown 300 ms later", "Subtitles shown 1.5 s earlier".
    Whole seconds and tenths from one second up; scene.js builds the same words when a press succeeds."""
    n = int(ms or 0)
    if n == 0:
        return "No adjustment"
    size = abs(n)
    amount = f"{size} ms" if size < 1000 else f"{size / 1000:g} s"
    return f"Subtitles shown {amount} {'later' if n > 0 else 'earlier'}"


def segments(text: str, marks: Any) -> list[tuple[str, bool]]:
    """Split `text` into (piece, is_match) from [start, end) offsets counted in UTF-16 code units (what the index
    reports). The pieces are plain text; the template wraps matches in <mark>, so nothing is ever built as HTML."""
    if not marks:
        return [(text, False)]
    raw = text.encode("utf-16-le")
    units = len(raw) // 2
    out: list[tuple[str, bool]] = []
    pos = 0
    for a, b in sorted((int(a), int(b)) for a, b in marks):
        a, b = max(a, pos), min(b, units)
        if a >= b:
            continue
        if a > pos:
            out.append((raw[2 * pos:2 * a].decode("utf-16-le", "replace"), False))
        out.append((raw[2 * a:2 * b].decode("utf-16-le", "replace"), True))
        pos = b
    if pos < units:
        out.append((raw[2 * pos:].decode("utf-16-le", "replace"), False))
    return out or [(text, False)]


env.filters["tc"] = timecode
env.filters["offset_words"] = offset_words
env.filters["segs"] = segments


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def _query_string(q: str, filters: dict[str, list[str]], **extra: Any) -> str:
    pairs: list[tuple[str, str]] = []
    if q:
        pairs.append(("q", q))
    for facet, values in filters.items():
        pairs.extend((f"f.{facet}", v) for v in values)
    pairs.extend((k, str(v)) for k, v in extra.items() if v not in (None, "", False))
    return urlencode(pairs)


def _link(request: Request, q: str, filters: dict[str, list[str]], **extra: Any) -> str:
    qs = _query_string(q, filters, **extra)
    return url(request, "/search") + (f"?{qs}" if qs else "")


def _label(facet: str, value: str) -> str:
    mapped = VALUE_LABELS.get(facet, {}).get(value)
    if mapped:
        return mapped
    return value.replace("_", " ").capitalize() if facet == "sub_source" else value


# ---- state of the index ------------------------------------------------------------------------------------------

def _index_stats(request: Request) -> dict[str, int]:
    con: sqlite3.Connection = request.app.state.readers.get()
    rows = con.execute(
        "SELECT i.kind, COUNT(*) AS total, SUM(i.indexed_at IS NOT NULL) AS done FROM item i "
        "JOIN library l ON l.id = i.library_id WHERE i.gone = 0 AND l.enabled = 1 GROUP BY i.kind").fetchall()
    by = {r["kind"]: (r["total"], r["done"] or 0) for r in rows}
    pending = con.execute("SELECT COUNT(*) " + WAITING).fetchone()[0]
    return {"total": sum(t for t, _ in by.values()), "indexed": sum(d for _, d in by.values()), "pending": pending,
            "episodes": by.get("episode", (0, 0))[1], "films": by.get("movie", (0, 0))[1]}


def _count_line(res: dict, filters: dict[str, list[str]]) -> str:
    """"38 lines in 21 episodes and 3 films", in plain words."""
    kinds = {v: n for v, n in res.get("facets", {}).get("kind", [])}
    wanted = filters.get("kind")
    if wanted:
        kinds = {v: n for v, n in kinds.items() if v in wanted}
    eps, films = kinds.get("episode", 0), kinds.get("movie", 0)
    where = [p for p in (_plural(eps, "episode") if eps else "", _plural(films, "film") if films else "") if p]
    place = " and ".join(where) or _plural(res["total_items"], "episode or film", "episodes and films")
    occ = res.get("total_occurrences")
    if occ is None:
        return f"{place} with these words close together"
    if res.get("_browse"):
        return f"{place}"
    return f"{_plural(occ, 'line')} in {place}"


def _facet_groups(facets: dict, filters: dict[str, list[str]]) -> list[dict]:
    groups = []
    for key in models.FACETS:
        values = [(str(v), int(n)) for v, n in facets.get(key, [])]
        chosen = set(filters.get(key, []))
        if not values and not chosen:
            continue
        have = {v for v, _ in values}
        values += [(v, 0) for v in filters.get(key, []) if v not in have]
        options = [{"id": f"fx-{key}-{i}", "value": v, "label": _label(key, v), "count": n, "checked": v in chosen}
                   for i, (v, n) in enumerate(values)]
        top = [o for i, o in enumerate(options) if i < SHOW_TOP or o["checked"]]
        rest = [o for o in options if o not in top]
        groups.append({"key": key, "label": FACET_LABELS.get(key, key), "options": options, "top": top, "rest": rest,
                       "selected": len(chosen), "open": key in OPEN_BY_DEFAULT or bool(chosen),
                       "filterable": len(options) > FILTER_BOX_FROM})
    return groups


def _occurrence(o: dict) -> dict:
    return {"start": o["start_ms"], "end": o["end_ms"], "mid": (o["start_ms"] + o["end_ms"]) // 2,
            "text": o["text"], "marks": o.get("marks") or []}


def _hit(h: dict) -> dict | None:
    item, best = h.get("item"), h.get("best")
    if not item or not best:
        return None
    occ = _occurrence(best)
    more = [_occurrence(m) for m in h.get("more") or []]
    n_more = max(len(more), int(h.get("occurrences") or 1) - 1) if more else 0
    return {"id": item["id"], "kind": item["kind"], "title": item["title"], "show_title": item.get("show_title"),
            "season": item.get("season"), "episode": item.get("episode"), "year": item.get("year"),
            "best": occ, "more": more, "n_more": n_more}


def _view(request: Request, q: str, filters: dict[str, list[str]], page: int, exact: bool, through: bool = False) -> dict:
    """Everything the results and facet templates draw. Runs in the threadpool. `through`: a whole page was asked for
    with `?page=N`, so it shows pages 1 to N (at most 100 results) instead of page N alone."""
    prefix = request.query_params.get("prefix") in ("1", "true")
    size, first = PAGE_SIZE, page
    if through and page > 1:
        size, first = min(100, PAGE_SIZE * page), 1
        page = size // PAGE_SIZE
    view: dict[str, Any] = {"q": q, "filters": filters, "page": page, "state": "results", "hits": [], "groups": [],
                            "notices": [], "chips": [], "has_more": False, "count_line": "", "active": 0,
                            "self_url": _link(request, q, filters, page=page if page > 1 else None, exact=exact),
                            "clear_filters_url": _link(request, q, {}), "clear_q_url": _link(request, "", filters)}
    view["active"] = sum(len(v) for v in filters.values())
    try:
        index = _index_stats(request)
    except Exception:
        log.exception("could not read the index state")
        view.update(state="error", message="Plexiac could not read its index.")
        return view
    view["index"] = index
    if not request.app.state.search_ready.is_set():
        view["state"] = "warming"
        return view
    if index["total"] == 0:
        view["state"] = "empty"
        return view
    try:
        res = api.search(request, q, prefix, first, size, exact=exact)
    except api.ApiError as e:
        view.update(state="error", message=e.message)
        return view
    except Exception:
        log.exception("search failed")
        view.update(state="error", message="The search did not work. Wait a moment and try again.")
        return view

    view["groups"] = _facet_groups(res["facets"], filters)
    for facet, values in filters.items():
        for v in values:
            rest = {k: [x for x in vs if not (k == facet and x == v)] for k, vs in filters.items()}
            view["chips"].append({"label": f"{FACET_LABELS.get(facet, facet)}: {_label(facet, v)}",
                                  "remove": _link(request, q, {k: vs for k, vs in rest.items() if vs})})
    if not q and not filters:
        view["state"] = "building" if index["indexed"] == 0 and index["pending"] else "invite"
        return view
    if exact and q and not res["hits"]:
        view["corrected_url"] = _link(request, q, filters)
        view["exact_miss"] = True      # the empty state says it once and carries the link back to close matches
    elif res["mode"] == "corrected":
        view["notices"].append({"kind": "info", "title": f"Showing results for \"{res['used_text']}\"",
                                "text": f"Nothing found for \"{q}\".",
                                "link": _link(request, q, filters, exact=1), "link_text": f"Search for \"{q}\" exactly"})
    elif res["mode"] == "near":
        view["notices"].append({"kind": "info", "title": "These words are close together, not a phrase",
                                "text": "No line has them in this exact order, so these scenes use them near each other."})
    suggestion = res.get("suggestion")
    if suggestion and not exact:
        view["suggestion"] = {"text": suggestion["text"], "url": _link(request, suggestion["text"], filters),
                              "count": _plural(suggestion["total_items"], "episode or film", "episodes and films")}
    if res.get("truncated"):
        view["notices"].append({"kind": "warn", "title": "Your search was cut short",
                                "text": "Only the first words of a very long search are used."})
    view["mode"] = res["mode"] if view.get("state") != "none" else "none"
    view["hits"] = [h for h in (_hit(x) for x in res["hits"]) if h]
    if not q:
        res["_browse"] = True
    view["total_items"] = res["total_items"]
    if view["hits"] or res["total_items"]:
        view["count_line"] = _count_line(res, filters)
        view["state"] = "results"
    else:
        view["state"] = "none"
    view["has_more"] = (first - 1) * PAGE_SIZE + size < res["total_items"]
    view["next_url"] = _link(request, q, filters, page=page + 1)
    view["prev_url"] = _link(request, q, filters, page=page - 1 if page > 2 else None) if first > 1 else ""
    if index["pending"]:
        view["notices"].append({"kind": "info", "title": "Still indexing",
                                "text": f"{index['indexed']:,} of {index['indexed'] + index['pending']:,} are searchable so far, so more "
                                        "results may appear.", "link": url(request, "/status"), "link_text": "Open Status"})
    return view


def _is_fragment(request: Request) -> bool:
    return bool(request.headers.get("hx-request")) and not request.headers.get("hx-history-restore-request")


def _parse(request: Request) -> tuple[str, int, bool]:
    q = request.query_params.get("q", "").strip()
    try:
        page = max(1, int(request.query_params.get("page", "1")))
    except ValueError:
        page = 1
    return q, page, request.query_params.get("exact") in ("1", "true")


async def _setup_step(request: Request) -> str:
    try:
        return (await api.setup_step(request)).get("step", "done")
    except Exception:
        log.exception("could not read the setup step")
        return "done"


def _vary(response: Response) -> Response:
    response.headers["Vary"] = "HX-Request"
    return response


def _same_search(a: str, b: str) -> bool:
    """Two addresses show the same search: same path and the same parameters in any order or encoding, ignoring
    `page` and `prefix`, with "/" and "/search" being one page."""
    def key(address: str) -> tuple[str, list[tuple[str, str]]]:
        parts = urlsplit(address)
        path = parts.path.rstrip("/") or "/"
        pairs = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("page", "prefix")]
        return ("/search" if path == "/" else path, sorted(pairs))
    return key(a) == key(b)


def _history_header(request: Request, address: str, more: bool) -> str:
    """Which htmx history header carries `address`. Every search the person settled on is one entry, so Back never
    lands on a copy of the entry it left. The address the page is already on is never pushed again (the warming
    poll, "Try again" and any other redraw replace it). The browser sends whether its current entry is settled
    (`Plexiac-Entry`, anything but "open" counts as settled) and whether this request is Enter (`Plexiac-Submit`):
      - "More results" adds nothing: it rewrites the entry it is on;
      - typing adds one entry when the current one is settled and edits that entry afterwards;
      - Enter settles the entry it is on, or adds one when it is settled and shows another search;
      - a filter or chip change adds one entry."""
    push, replace = "HX-Push-Url", "HX-Replace-Url"
    if more:
        return replace
    current = request.headers.get("hx-current-url", "")
    if current and _same_search(current, address):
        return replace
    settled = request.headers.get("plexiac-entry") != "open"
    if request.query_params.get("prefix") in ("1", "true"):
        return push if settled else replace
    if request.headers.get("plexiac-submit"):
        return push if settled else replace
    return push


@router.get("/", response_class=HTMLResponse)
@router.get("/search", response_class=HTMLResponse)
async def search_page(request: Request) -> Response:
    fragment = _is_fragment(request)
    step = await _setup_step(request)
    if not fragment and step in ("connect", "libraries"):
        return RedirectResponse(url(request, "/setup"), status_code=302)
    q, page, exact = _parse(request)
    try:
        filters = api.parse_filters(request)
    except api.ApiError as e:
        filters, bad = {}, e.message
    else:
        bad = ""
    # Only the "More results" button (hx-target="#more") appends a page; every other request, with or without `page`
    # (the warming poll, "Try again", a full load), draws pages 1 to N again.
    more = fragment and request.headers.get("hx-target") == "more"
    view = await run_in_threadpool(_view, request, q, filters, page, exact, not more)
    if bad:
        view.update(state="error", message=bad)
    ctx = {"view": view, "step": step, "nav": "search", "title": "Search"}
    if fragment:
        response = render(request, "_results.html", oob=True, append=more, **ctx)
        address = _link(request, q, filters, exact=1 if exact else None, page=page if page > 1 else None)
        response.headers[_history_header(request, address, page > 1)] = address
        return _vary(response)
    return _vary(render(request, "search.html", **ctx))


@router.get("/search/facets", response_class=HTMLResponse)
async def facets_fragment(request: Request) -> Response:
    q, _page, exact = _parse(request)
    try:
        filters = api.parse_filters(request)
    except api.ApiError:
        filters = {}
    view = await run_in_threadpool(_view, request, q, filters, 1, exact)
    return render(request, "_facets.html", view=view, oob=False)


# ---- scene ---------------------------------------------------------------------------------------------------------

def _scene_data(request: Request, item_id: int, t: int) -> dict:
    try:
        item = api.item(request, item_id)
    except api.ApiError:
        raise HTTPException(404, "That episode or film is not in the index.") from None
    con: sqlite3.Connection = request.app.state.readers.get()
    off = item["sub_offset_ms"] or 0
    around = timing.seq_at(con, item_id, t, off)
    if around is None:
        first = con.execute("SELECT seq FROM cue WHERE item_id = ? ORDER BY seq LIMIT 1", (item_id,)).fetchone()
        around = first["seq"] if first else None
    cues = api.cues(request, item_id, around, CUE_RADIUS)["cues"] if around is not None else []
    around = around or 0
    current = next((c["seq"] for c in cues if c["seq"] == around), None)
    for c in cues:
        c["mid"] = (c["start_ms"] + c["end_ms"]) // 2
        c["current"] = c["seq"] == current
    return {"item": item, "cues": cues, "t": t}


@router.get("/scene/{item}", response_class=HTMLResponse)
async def scene_page(request: Request, item: Whole, t: Whole = 0) -> HTMLResponse:
    t = max(0, t)
    data = await run_in_threadpool(_scene_data, request, item, t)
    return render(request, "scene.html", title=data["item"]["title"], nav="search", **data)


@router.get("/scene/{item}/cues", response_class=HTMLResponse)
async def scene_cues(request: Request, item: Whole, t: Whole = 0) -> HTMLResponse:
    data = await run_in_threadpool(_scene_data, request, item, max(0, t))
    return render(request, "_cues.html", **data)
