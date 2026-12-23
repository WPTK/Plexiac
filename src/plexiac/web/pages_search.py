"""HTML pages: Start, results, the Filter sheet, Random and the old scene address.

The pages call the same functions the JSON API uses (`web/api.py`), in the threadpool, never over HTTP. Each page is
a plain document first (links and GET forms); htmx swaps the results fragment on top of it.
"""
from __future__ import annotations

import dataclasses
import logging
import random
import sqlite3
import threading
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from plexiac.crawler.worker import waiting_to_read
from plexiac.index import timing
from plexiac.index.engine import Stop
from plexiac.web import api
from plexiac.web.disconnect import run_unless_gone
from plexiac.web.params import Whole
from plexiac.web.render import env, render, url

log = logging.getLogger(__name__)
router = APIRouter()

PAGE_SIZE = 36
MAX_THROUGH_PAGES = 30   # pages a numbered address (`?page=N`) draws in one go; a higher number draws that page alone
KIND_WORDS = {"movie": "Films", "episode": "Shows"}
OPEN_QUOTES = "\"\u201c"
CLOSE_QUOTES = "\"\u201d"


# ---- small helpers used by the templates ----------------------------------------------------------------------

def timecode(ms: int | None) -> str:
    """m:ss, or h:mm:ss from one hour."""
    seconds = max(0, int(ms or 0)) // 1000
    h, m, s = seconds // 3600, seconds // 60 % 60, seconds % 60
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def offset_words(ms: int | None) -> str:
    """The subtitle timing in words: "No adjustment", "Subtitles shown 300 ms later", "Subtitles shown 1.5 s earlier".
    Whole seconds and tenths from one second up. The editor's Options sheet builds its own words in `shiftWords`
    (static/js/make-core.js)."""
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


def _quoted(q: str) -> bool:
    """A search wrapped in quotation marks means exactly these words, with no spelling correction."""
    return len(q) > 2 and q[0] in OPEN_QUOTES and q[-1] in CLOSE_QUOTES


def _query_string(q: str, filters: dict[str, list[str]], **extra: Any) -> str:
    pairs: list[tuple[str, str]] = []
    if q:
        pairs.append(("q", q))
    for facet, values in filters.items():
        pairs.extend((f"f.{facet}", v) for v in values)
    pairs.extend((k, str(v)) for k, v in extra.items() if v not in (None, "", False))
    return urlencode(pairs)


def _link(request: Request, q: str, filters: dict[str, list[str]], path: str = "/search", **extra: Any) -> str:
    qs = _query_string(q, filters, **extra)
    return url(request, path) + (f"?{qs}" if qs else "")


def _title_label(item: dict) -> str:
    """"The Show · S1 E6" for an episode, "A Film · 2019" for a film."""
    if item["kind"] == "episode":
        name = item.get("show_title") or item["title"]
        if item.get("season") is not None and item.get("episode") is not None:
            return f"{name} \u00b7 S{item['season']} E{item['episode']}"
        return name
    return f"{item['title']} \u00b7 {item['year']}" if item.get("year") else item["title"]


# ---- state of the index ------------------------------------------------------------------------------------------

def _index_stats(request: Request) -> dict[str, int]:
    con: sqlite3.Connection = request.app.state.readers.get()
    rows = con.execute(
        "SELECT i.kind, COUNT(*) AS total, SUM(i.indexed_at IS NOT NULL) AS done FROM item i "
        "JOIN library l ON l.id = i.library_id WHERE i.gone = 0 AND l.enabled = 1 GROUP BY i.kind").fetchall()
    by = {r["kind"]: (r["total"], r["done"] or 0) for r in rows}
    pending = waiting_to_read(con)
    return {"total": sum(t for t, _ in by.values()), "indexed": sum(d for _, d in by.values()), "pending": pending}


def _reading_note(request: Request, index: dict[str, int]) -> dict | None:
    """"Still reading subtitles: 8,195 of 35,569 titles", while any title is still waiting."""
    if not index["pending"]:
        return None
    done = index["indexed"]
    return {"text": f"Still reading subtitles: {done:,} of {done + index['pending']:,} titles",
            "url": url(request, "/status")}


def _occurrence(o: dict) -> dict:
    return {"start": o["start_ms"], "end": o["end_ms"], "mid": (o["start_ms"] + o["end_ms"]) // 2,
            "text": o["text"], "marks": o.get("marks") or []}


def _cell(request: Request, item: dict, occ: dict, *, n_lines: int = 1, line_url: str = "", time_label: bool = False) -> dict:
    return {"id": item["id"], "label": _title_label(item), "best": occ, "n_lines": n_lines, "lines_url": line_url,
            "tc": timecode(occ["start"]) if time_label else ""}


def _hit_cell(request: Request, h: dict, q: str, *, prefix: bool = False, exact_param: bool = False) -> dict | None:
    item, best = h.get("item"), h.get("best")
    if not item or not best:
        return None
    more = h.get("more") or []
    n_lines = max(1 + len(more), int(h.get("occurrences") or 1))
    # The lines page must resolve the words as the search that drew this cell did (stem, exact), or it finds nothing.
    line_url = (_link(request, q, {}, item=item["id"], prefix=1 if prefix else None, exact=1 if exact_param else None)
                if n_lines > 1 else "")
    return _cell(request, item, _occurrence(best), n_lines=n_lines, line_url=line_url)


def _chip(label: str, remove: str) -> dict:
    return {"label": label, "remove": remove}


def _filter_chips(request: Request, q: str, filters: dict[str, list[str]], exact_param: bool) -> list[dict]:
    chips = []
    for facet, values in filters.items():
        for v in values:
            rest = {k: [x for x in vs if not (k == facet and x == v)] for k, vs in filters.items()}
            label = KIND_WORDS.get(v, v) if facet == "kind" else v
            chips.append(_chip(label, _link(request, q, {k: vs for k, vs in rest.items() if vs},
                                            exact=1 if exact_param else None)))
    return chips


def _blank_view(request: Request, q: str, filters: dict[str, list[str]], state: str) -> dict:
    return {"q": q, "filters": filters, "state": state, "hits": [], "chips": [], "has_more": False, "mode": "results",
            "self_url": _link(request, q, filters), "filter_url": _filter_url(request, q, filters)}


def _filter_url(request: Request, q: str, filters: dict[str, list[str]]) -> str:
    return _link(request, q, filters, path="/search/filter")


def _stop_for(request: Request, cancel: threading.Event) -> Stop:
    """The time budget of this request, from how the search was asked: a key typed in the box (`prefix=1`, no
    `Plexiac-Submit`) is answered in a short time because the next key makes it stale; Enter, a link, a filter and a
    page load are asked for on purpose and get the long one."""
    typing = request.query_params.get("prefix") in ("1", "true") and not request.headers.get("plexiac-submit")
    return Stop.typing(cancel) if typing else Stop.submitted(cancel)


def _search(request: Request, q: str, prefix: bool, page: int, size: int, exact: bool, stop: Stop | None = None) -> dict:
    """The search API's answer for `size` results from `page`; unlike the public API it takes more than 100, so a
    numbered address can redraw every page loaded so far."""
    result = request.app.state.searcher.search(q, api.parse_filters(request), prefix=prefix, page=page, page_size=size,
                                               exact=exact, stop=stop)
    payload = dataclasses.asdict(result)
    items = api._item_summaries(api._read(request), [h["item_id"] for h in payload["hits"]])
    for hit in payload["hits"]:
        hit["item"] = items.get(hit["item_id"])
    return payload


def _view(request: Request, q: str, filters: dict[str, list[str]], page: int, exact_param: bool, item_id: int | None,
          through: bool = False, stop: Stop | None = None) -> dict:
    """Everything the results templates draw. Runs in the threadpool. `through`: a whole page was asked for with
    `?page=N`, so it shows pages 1 to N (N up to MAX_THROUGH_PAGES; above that, page N alone) instead of page N alone."""
    prefix = request.query_params.get("prefix") in ("1", "true")
    exact = exact_param or _quoted(q)
    size, first = PAGE_SIZE, page
    if through and 1 < page <= MAX_THROUGH_PAGES:
        size, first = PAGE_SIZE * page, 1
    view = _blank_view(request, q, filters, "results")
    view.update(page=page, item=item_id, hidden_filters=[(f"f.{k}", v) for k, vs in filters.items() for v in vs])
    view["self_url"] = _link(request, q, filters, page=page if page > 1 else None, exact=1 if exact_param else None,
                             item=item_id)
    try:
        index = _index_stats(request)
    except Exception:
        log.exception("could not read the index state")
        view.update(state="error", message="Could not read the search.")
        return view
    view["index"] = index
    view["note"] = _reading_note(request, index)
    if not request.app.state.search_ready.is_set():
        view["state"] = "warming"
        return view
    if index["total"] == 0:
        view["state"] = "empty"
        return view
    if item_id is not None and q:
        return _lines_view(request, view, q, item_id, page, size, first, prefix, exact, exact_param, stop)
    try:
        res = _search(request, q, prefix, first, size, exact, stop)
    except api.ApiError as e:
        view.update(state="error", message=e.message)
        return view
    except Exception:
        log.exception("search failed")
        view.update(state="error", message="The search failed.")
        return view
    view["chips"] = _filter_chips(request, q, filters, exact_param)
    view["incomplete"] = res["incomplete"]
    corrected = res["mode"] == "corrected"
    suggestion = res.get("suggestion")
    if suggestion and not exact:
        view["suggestion"] = {"text": suggestion["text"], "url": _link(request, suggestion["text"], filters)}
    cell_prefix, cell_exact = prefix, exact_param
    if not res["hits"] and q and first == 1:
        # Nothing for the words as typed: try a looser search, and say so on the page.
        for loose_exact, loose_prefix in ((False, prefix), (False, True)):
            if (loose_exact, loose_prefix) == (exact, prefix):
                continue
            try:
                loose = _search(request, q, loose_prefix, first, size, loose_exact, stop)
            except Exception:
                log.exception("looser search failed")
                break
            view["incomplete"] = view["incomplete"] or loose["incomplete"]
            if loose["hits"]:
                res, corrected = loose, loose["mode"] == "corrected"
                cell_prefix, cell_exact = loose_prefix, False
                break
        view["nothing"] = True
    if corrected and not view.get("nothing"):
        view["corrected"] = {"used": res["used_text"], "url": _link(request, '"' + q.replace('"', "") + '"', filters)}
    view["hits"] = [c for c in (_hit_cell(request, h, q, prefix=cell_prefix, exact_param=cell_exact) for h in res["hits"]) if c]
    total = res["total_items"] if view["hits"] else 0
    view["total"] = total
    view["shown"] = (first - 1) * PAGE_SIZE + len(view["hits"])
    view["has_more"] = bool(view["hits"]) and view["shown"] < total
    view["next_url"] = _link(request, q, filters, page=page + 1, exact=1 if exact_param else None)
    view["count"] = f"{view['shown']:,} of {total:,}"
    if not view["hits"]:
        view["nothing"] = True
        view["state"] = "none"
    return view


def _lines_view(request: Request, view: dict, q: str, item_id: int, page: int, size: int, first: int, prefix: bool,
                exact: bool, exact_param: bool, stop: Stop | None = None) -> dict:
    """Every matching line of one title, one cell per line."""
    try:
        item = api.item(request, item_id)
    except api.ApiError as e:
        view.update(state="error", message=e.message)
        return view
    start = (first - 1) * PAGE_SIZE
    try:
        found = request.app.state.searcher.lines(q, item_id, prefix=prefix, exact=exact, limit=start + size,
                                                     stop=stop)
    except Exception:
        log.exception("listing the lines failed")
        view.update(state="error", message="The search failed.")
        return view
    shown = found["lines"][start:]
    cells = [_cell(request, item, _occurrence({"start_ms": o.start_ms, "end_ms": o.end_ms, "text": o.text,
                                              "marks": o.marks}), time_label=True) for o in shown]
    label = _title_label(item)
    view.update(mode="lines", hits=cells, total=found["total"], shown=start + len(cells), item_label=label,
                chips=[_chip(label, _link(request, q, view["filters"], exact=1 if exact_param else None))])
    view["incomplete"] = found["incomplete"]
    view["has_more"] = bool(cells) and start + len(cells) < found["total"]
    view["next_url"] = _link(request, q, {}, page=page + 1, exact=1 if exact_param else None, item=item_id)
    view["count"] = f"{view['shown']:,} of {found['total']:,}"
    if found["mode"] == "corrected":
        view["corrected"] = {"used": found["used_text"], "url": _link(request, '"' + q.replace('"', "") + '"', {}, item=item_id)}
    if not cells:
        view.update(nothing=True, state="none")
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
    item_id = _item_param(request)
    if not q and not filters and not bad:
        if fragment:
            return _vary(render(request, "_results.html", view=_blank_view(request, q, filters, "blank"), append=False))
        return _vary(render(request, "start.html", title="Search", step=step,
                            view=await run_in_threadpool(_start_view, request)))
    # Only the "Show more" link (hx-target="#more") appends a page; every other request, with or without `page`
    # (the warming poll, "Try again", a full load), draws pages 1 to N again.
    more = fragment and request.headers.get("hx-target") == "more"
    cancel = threading.Event()
    view = await run_unless_gone(request, cancel, _view, request, q, filters, page, exact, item_id, not more,
                                 _stop_for(request, cancel))
    if bad:
        view.update(state="error", message=bad)
    ctx = {"view": view, "step": step, "title": q or "Search"}
    if fragment:
        response = render(request, "_results.html", append=more, **ctx)
        address = _link(request, q, filters, exact=1 if exact else None, page=page if page > 1 else None, item=item_id)
        response.headers[_history_header(request, address, page > 1)] = address
        return _vary(response)
    return _vary(render(request, "search.html", **ctx))


def _item_param(request: Request) -> int | None:
    raw = request.query_params.get("item", "")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 15:
        return None
    return int(raw) or None


def _start_view(request: Request) -> dict:
    view = _blank_view(request, "", {}, "start")
    try:
        view["note"] = _reading_note(request, _index_stats(request))
    except Exception:
        log.exception("could not read the index state")
        view["note"] = None
    return view


# ---- Filter ---------------------------------------------------------------------------------------------------------

@router.get("/search/filter", response_class=HTMLResponse)
async def filter_page(request: Request) -> Response:
    """The Filter sheet: kind and a title finder with how many lines each title has. As a fragment (htmx or
    `?fragment=1`) it is the sheet's contents; on its own it is a plain page whose button applies the choices."""
    q, _page, exact_param = _parse(request)
    try:
        filters = api.parse_filters(request)
    except api.ApiError:
        filters = {}
    prefix = request.query_params.get("prefix") in ("1", "true")
    exact = exact_param or _quoted(q)
    cancel = threading.Event()
    counts = await run_unless_gone(request, cancel, _title_counts, request, q, filters, prefix, exact,
                                   _stop_for(request, cancel))
    kind = (filters.get("kind") or [""])[0]
    chosen = set(filters.get("title", []))
    others = [(f"f.{k}", v) for k, vs in filters.items() if k not in ("kind", "title") for v in vs]
    totals = counts["totals"]
    shown = counts.get("chosen_lines", 0) if chosen else totals.get(kind or "all", 0)
    ctx = {"q": q, "kind": kind, "chosen": chosen, "others": others, "unit": counts["unit"], "totals": totals,
           "titles": counts["titles"], "shown": shown, "back": _link(request, q, filters),
           "exact": exact_param, "title": "Filter", "failed": counts.get("failed", False),
           "cut": counts.get("cut", False), "limit": counts.get("limit", 0),
           "incomplete": counts.get("incomplete", False)}
    fragment = _is_fragment(request) or request.query_params.get("fragment") in ("1", "true")
    if fragment:
        return _vary(render(request, "_filter.html", page=False, **ctx))
    return _vary(render(request, "filter.html", page=True, **ctx))


def _title_counts(request: Request, q: str, filters: dict[str, list[str]], prefix: bool, exact: bool,
                  stop: Stop | None = None) -> dict:
    try:
        if not request.app.state.search_ready.is_set():
            raise RuntimeError("search is not ready")
        return request.app.state.searcher.title_counts(q, filters, prefix=prefix, exact=exact, stop=stop)
    except Exception:
        log.exception("could not list the titles")
        return {"unit": "lines", "titles": [], "totals": {"all": 0, "movie": 0, "episode": 0}, "failed": True}


# ---- Random and the old scene address -------------------------------------------------------------------------------

def _random_line(request: Request) -> tuple[int, int] | None:
    """(item, middle of a line in ms) of a random line of a random searchable title, or None. Titles are picked from
    the item table; only that title's own lines are read, never the whole lines table."""
    con: sqlite3.Connection = request.app.state.readers.get()
    top = con.execute("SELECT MAX(id) FROM item").fetchone()[0] or 0
    # A random point in the id range, then the next searchable title at or after it (wrapping to the first): an index
    # walk that stops at one row, not a sort of every title. Titles after a gap in the ids are a little likelier.
    sql = ("SELECT i.id, i.n_cues, i.sub_offset_ms FROM item i JOIN library l ON l.id = i.library_id "
           "WHERE i.gone = 0 AND l.enabled = 1 AND i.indexed_at IS NOT NULL AND i.n_cues > 0 AND i.id >= ? "
           "ORDER BY i.id LIMIT 1")
    row = (con.execute(sql, (random.randint(1, max(top, 1)),)).fetchone() or con.execute(sql, (0,)).fetchone())  # noqa: S311 - picks a random scene to show, not for secrets
    if row is None:
        return None
    cue = con.execute("SELECT start_ms, end_ms FROM cue WHERE item_id = ? ORDER BY seq LIMIT 1 OFFSET ABS(RANDOM()) % ?",
                      (row["id"], row["n_cues"])).fetchone()
    if cue is None:
        cue = con.execute("SELECT start_ms, end_ms FROM cue WHERE item_id = ? ORDER BY seq LIMIT 1", (row["id"],)).fetchone()
    if cue is None:
        return None
    start, end = (timing.shown(cue[k], row["sub_offset_ms"] or 0) for k in ("start_ms", "end_ms"))
    return row["id"], (start + end) // 2


@router.get("/random")
async def random_line(request: Request) -> Response:
    picked = await run_in_threadpool(_random_line, request)
    target = url(request, f"/edit/{picked[0]}?t={picked[1]}") if picked else url(request, "/")
    return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})


@router.get("/scene/{item}")
async def scene_page(request: Request, item: Whole, t: Whole = 0) -> Response:
    """The old scene address; the editor lives at /edit."""
    return RedirectResponse(url(request, f"/edit/{item}?t={max(0, t)}"), status_code=308)
