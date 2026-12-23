"""The web side of the near-search bound: work stops when the client has gone, a typed key and Enter get different time
budgets, and a search that may be missing results says so. Everything goes through the real app (security middleware
included) with a stand-in searcher where the test needs to control time."""
from __future__ import annotations

import asyncio
import dataclasses
import re
import threading
import time

import pytest

from plexiac.index import engine
from plexiac.index.engine import NEAR_BUDGET_TYPING_S
from plexiac.models import SearchResult
from test_pages_search import ENTER, HX, ROBOT, site, words  # noqa: F401  (site is a fixture)

EMPTY = SearchResult("none", "", 0, 0, [], {}, {})
MISSING = "Some results may be missing"


class Spy:
    """Wraps the real searcher; remembers each `stop` it was given and can mark the answer incomplete."""

    def __init__(self, real, incomplete=False):
        self.real, self.incomplete, self.stops = real, incomplete, []

    def search(self, *args, stop=None, **kwargs):
        self.stops.append(stop)
        result = self.real.search(*args, **kwargs)
        return dataclasses.replace(result, incomplete=self.incomplete)

    def title_counts(self, *args, stop=None, **kwargs):
        self.stops.append(stop)
        return self.real.title_counts(*args, **kwargs)

    def lines(self, *args, stop=None, **kwargs):
        self.stops.append(stop)
        return self.real.lines(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.real, name)


def budget_of(stop) -> str:
    """Which budget a Stop was made with, from the time left on it (a loaded machine may use some of it up)."""
    return "typing" if stop._deadline - time.monotonic() <= NEAR_BUDGET_TYPING_S else "submitted"


class KeyStroker:
    """A stand-in searcher for one typed line: each search works in 10 ms steps until its Stop expires, as the real
    near search does between rows, and counts how many run at once. With no Stop it works for `ceiling` seconds."""

    def __init__(self, ceiling=3.0):
        self.ceiling, self.live, self.peak = ceiling, 0, 0
        self.lock, self.entered, self.cancelled = threading.Lock(), threading.Event(), []

    def search(self, text, filters, *, stop=None, **_):
        with self.lock:
            self.live += 1
            self.peak = max(self.peak, self.live)
        self.entered.set()
        try:
            end = time.monotonic() + self.ceiling
            while time.monotonic() < end and not (stop and stop.expired()):
                time.sleep(0.01)
            self.cancelled.append(bool(stop and stop.cancel.is_set()))
            return dataclasses.replace(EMPTY, incomplete=True)
        finally:
            with self.lock:
                self.live -= 1

    def title_counts(self, text, filters, *, stop=None, **_):
        self.search(text, filters, stop=stop)
        return {"unit": "titles", "titles": [], "totals": {"all": 0, "movie": 0, "episode": 0}, "incomplete": True}

    def lines(self, text, item_id, *, stop=None, **_):
        self.search(text, {}, stop=stop)
        return {"mode": "none", "used_text": "", "total": 0, "lines": [], "incomplete": True}


async def call(app, path, query, headers, gone: threading.Event):
    """One GET straight into the ASGI app. The client 'goes away' (an http.disconnect on receive) once `gone` is set."""
    sent = []
    first = True

    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": b"", "more_body": False}
        if gone.is_set():
            return {"type": "http.disconnect"}
        await asyncio.sleep(0.01)
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": path, "raw_path": path.encode(), "root_path": "", "query_string": query.encode(),
             "headers": [(b"host", b"test"), *[(k.lower().encode(), v.encode()) for k, v in headers.items()]],
             "client": ("127.0.0.1", 5000), "server": ("test", 80)}
    await app(scope, receive, send)
    return sent


async def test_a_search_whose_client_goes_away_sets_the_cancel_event(site):  # noqa: F811
    stand_in = KeyStroker()
    site.app.state.searcher = stand_in
    gone = threading.Event()
    task = asyncio.create_task(call(site.app, "/search", "q=never+trust&prefix=1", HX, gone))
    assert await asyncio.to_thread(stand_in.entered.wait, 5)
    gone.set()
    await asyncio.wait_for(task, 1.5)       # the stand-in would otherwise work for its full 3 s
    assert stand_in.cancelled == [True]


async def test_typing_a_ten_word_line_one_key_at_a_time_holds_at_most_one_worker(site):  # noqa: F811
    """Each key aborts the request before it, as a browser does; the next key is sent once the abandoned search has
    ended (within one 10 Hz poll and one 10 ms step). Never more than one search is alive, and none runs to its end."""
    stand_in = KeyStroker()
    site.app.state.searcher = stand_in
    line = ["the", "and", "you", "that", "this", "have", "with", "what", "there", "they"]
    for n in range(1, len(line) + 1):
        stand_in.entered.clear()
        gone = threading.Event()
        task = asyncio.create_task(call(site.app, "/search", "q=" + "+".join(line[:n]) + "&prefix=1", HX, gone))
        assert await asyncio.to_thread(stand_in.entered.wait, 5)
        gone.set()
        await asyncio.wait_for(task, 1.5)
    assert stand_in.peak == 1
    assert stand_in.cancelled == [True] * len(line)


async def test_typing_asks_for_the_short_budget_and_enter_for_the_long_one(site):  # noqa: F811
    spy = site.app.state.searcher = Spy(site.app.state.searcher)
    await site.get("/search", params={"q": ROBOT, "prefix": "1"}, headers=HX)
    await site.get("/search", params={"q": ROBOT, "prefix": "1"}, headers={**HX, **ENTER})
    await site.get("/search", params={"q": ROBOT})
    assert [budget_of(s) for s in spy.stops] == ["typing", "submitted", "submitted"]


async def test_the_search_api_uses_the_submitted_budget(site):  # noqa: F811
    spy = site.app.state.searcher = Spy(site.app.state.searcher)
    body = (await site.get("/api/search", params={"q": ROBOT})).json()
    assert [budget_of(s) for s in spy.stops] == ["submitted"]
    assert body["incomplete"] is False


@pytest.mark.parametrize("query", [ROBOT, "nothing like this anywhere"])
async def test_an_incomplete_result_says_so_once(site, query):  # noqa: F811
    site.app.state.searcher = Spy(site.app.state.searcher, incomplete=True)
    page = (await site.get("/search", params={"q": query}, headers=HX)).text
    assert " ".join(words(page)).count(MISSING) == 1


async def test_a_complete_result_does_not_say_it(site):  # noqa: F811
    page = (await site.get("/search", params={"q": ROBOT}, headers=HX)).text
    assert MISSING not in page


async def test_the_filter_sheet_and_a_title_s_lines_get_a_stop_too(site):  # noqa: F811
    spy = site.app.state.searcher = Spy(site.app.state.searcher)
    href = re.search(r'href="([^"]*item=\d+[^"]*)"', (await site.get("/search", params={"q": ROBOT}, headers=HX)).text)
    item = re.search(r"item=(\d+)", href.group(1)).group(1)
    spy.stops.clear()
    await site.get("/search/filter", params={"q": ROBOT, "prefix": "1", "fragment": "1"})
    await site.get("/search", params={"q": ROBOT, "prefix": "1", "item": item}, headers=HX)
    await site.get("/search", params={"q": ROBOT, "item": item}, headers={**HX, **ENTER})
    assert [s is not None and budget_of(s) for s in spy.stops] == ["typing", "typing", "submitted"]


@pytest.mark.parametrize("path, extra", [("/search/filter", "&fragment=1"), ("/search", "&item=1")])
async def test_a_filter_or_lines_request_whose_client_goes_away_is_cancelled(site, path, extra):  # noqa: F811
    stand_in = KeyStroker()
    site.app.state.searcher = stand_in
    gone = threading.Event()
    task = asyncio.create_task(call(site.app, path, "q=never+trust&prefix=1" + extra, HX, gone))
    assert await asyncio.to_thread(stand_in.entered.wait, 5)
    gone.set()
    await asyncio.wait_for(task, 1.5)
    assert stand_in.cancelled == [True]


async def test_the_real_searcher_gives_up_on_every_route_when_the_typing_budget_is_gone(site, monkeypatch):  # noqa: F811
    """The same words in another order need the near search. With the typing budget scaled to nothing the real searcher
    must end at once on the results, the filter sheet and a title's lines alike, and the results must say so."""
    monkeypatch.setattr(engine, "NEAR_BUDGET_TYPING_S", 0.0)
    q = "robot trust never"
    page = await site.get("/search", params={"q": q, "prefix": "1"}, headers=HX)
    assert page.status_code == 200 and MISSING in " ".join(words(page.text))
    sheet = await site.get("/search/filter", params={"q": q, "prefix": "1", "fragment": "1"})
    assert sheet.status_code == 200 and "could not" not in sheet.text.lower()
    assert " ".join(words(sheet.text)).count(MISSING) == 1
    lines = await site.get("/search", params={"q": q, "prefix": "1", "item": "1"}, headers=HX)
    assert lines.status_code == 200 and " ".join(words(lines.text)).count(MISSING) == 1


async def test_the_filter_sheet_and_a_title_s_lines_of_a_complete_answer_do_not_say_it(site):  # noqa: F811
    sheet = await site.get("/search/filter", params={"q": ROBOT, "prefix": "1", "fragment": "1"})
    lines = await site.get("/search", params={"q": ROBOT, "prefix": "1", "item": "1"}, headers=HX)
    assert MISSING not in sheet.text and MISSING not in lines.text


async def test_a_cut_short_filter_sheet_and_lines_page_say_so_from_the_searcher_flag(site):  # noqa: F811
    site.app.state.searcher = KeyStroker(ceiling=0.0)
    sheet = await site.get("/search/filter", params={"q": ROBOT, "fragment": "1"})
    lines = await site.get("/search", params={"q": ROBOT, "item": "1"}, headers=HX)
    assert " ".join(words(sheet.text)).count(MISSING) == 1
    assert " ".join(words(lines.text)).count(MISSING) == 1
