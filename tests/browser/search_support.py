"""Helpers and fixtures the search browser tests share: a server with enough titles to fill a wall, and a watch on
the frame requests (how many are open at once, which were refused)."""
from __future__ import annotations

import time
from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import pytest

from plexiac import demo

from .conftest import serve

MAX_FRAMES_AT_ONCE = 3      # thumbs.js MAX_IN_FLIGHT
TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360f8ffff3f0005fe02fea7"
    "35816a0000000049454e44ae426082")


@pytest.fixture(scope="session")
def wall_app_url(tmp_path_factory) -> Iterator[str]:
    """Seventeen titles with short files, so a search for a common word fills more than a screen of frames."""
    data = tmp_path_factory.mktemp("wall-demo") / "data"
    demo.build(data, episodes=3, limit=None, seconds=3)
    with serve(data) as url:
        yield url


def tiny_frames(page) -> None:
    """Answer every /api/frame with a fixed one-pixel picture: a test about layout or scheduling must not wait for real renders."""
    page.route("**/api/frame*", lambda route: route.fulfill(status=200, content_type="image/png", body=TINY_PNG))


def blobs_shown(page, minimum: int = 1) -> None:
    page.wait_for_function(
        "(n) => document.querySelectorAll('#wall img[src^=\"blob:\"]').length >= n", arg=minimum, timeout=60_000)


def wait_wall(page) -> None:
    page.locator("#wall .hit").first.wait_for(state="visible")


def frame_keys(urls) -> set[str]:
    out = set()
    for u in urls:
        q = parse_qs(urlsplit(u).query)
        out.add(f"{q['item'][0]}@{q['t'][0]}")
    return out


class Wire:
    """Watches /api/frame as the browser sends it: every request, the most at one time, refusals and real failures
    (a request the page cancelled itself is not a failure)."""

    def __init__(self, page) -> None:
        self.started: list[str] = []
        self.live: set[str] = set()
        self.peak = 0
        self.refused: list[str] = []
        self.failed: list[str] = []
        page.on("request", self._start)
        page.on("requestfinished", self._end)
        page.on("requestfailed", self._fail)
        page.on("response", self._response)

    def _start(self, request) -> None:
        if "/api/frame" in request.url:
            self.started.append(request.url)
            self.live.add(request.url)
            self.peak = max(self.peak, len(self.live))

    def _end(self, request) -> None:
        self.live.discard(request.url)

    def _fail(self, request) -> None:
        self.live.discard(request.url)
        cancelled = ("ERR_ABORTED", "Load request cancelled")        # Chromium's words and WebKit's
        if not any(c in (request.failure or "") for c in cancelled) and "/api/frame" in request.url:
            self.failed.append(f"{request.url}: {request.failure}")

    def _response(self, response) -> None:
        if response.status >= 400:
            self.refused.append(f"{response.status} {response.url}")


class Held:
    """Holds every /api/frame request until the test lets it go, so how many are open at once is the page's own choice."""

    def __init__(self, page) -> None:
        self.page = page
        self.pending: list = []
        self.seen = 0
        page.route("**/api/frame*", self._hold)

    def _hold(self, route) -> None:
        self.seen += 1
        self.pending.append(route)

    def until(self, condition, what: str, seconds: float = 30) -> None:
        """Let the page run until `condition()` holds (a poll of the event loop, not a fixed wait)."""
        deadline = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < deadline, f"timed out waiting for {what}: seen {self.seen}, held {len(self.pending)}"
            self.page.wait_for_timeout(20)

    def release_one(self) -> None:
        self.pending.pop(0).fulfill(status=200, content_type="image/png", body=TINY_PNG)
