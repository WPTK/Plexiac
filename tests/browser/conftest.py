"""Browser test harness: the real app on generated demo data, driven by Playwright.

Browsers are never downloaded here. On a machine with Edge set PLEXIAC_BROWSER_CHANNEL=msedge (or chrome); in CI the
job installs Chromium and the variable stays unset. Set PLEXIAC_SHOTS to a folder to have `shot()` write PNGs.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api", reason="install the 'browser' extra to run browser tests")

from plexiac import demo  # noqa: E402

PHONE = {"width": 390, "height": 844}
WIDE = {"width": 1280, "height": 800}


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/browser" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.browser)


@pytest.fixture(scope="session")
def demo_data(tmp_path_factory) -> Path:
    """One demo data directory for the whole run: a few items, short files."""
    path = tmp_path_factory.mktemp("demo") / "data"
    demo.build(path, episodes=2, limit=6, seconds=20)
    return path


@contextlib.contextmanager
def serve(data: Path, prepare=None) -> Iterator[str]:
    """The real app on one demo data directory, served by uvicorn on a free loopback port. Plex stays unconfigured;
    the setup check is forced to "done" by `demo.demo_app`, which only works on a directory `demo.build` made."""
    import uvicorn

    os.environ["PLEXIAC_DEV"] = "1"   # the component kit page answers only with this set
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = demo.demo_app(data)
    if prepare:
        prepare(app)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, name="demo-server", daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("the demo server did not start")
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=30)


@pytest.fixture(scope="session")
def app_url(demo_data) -> Iterator[str]:
    """The server every browser test shares. A test that saves settings must not use it: see `scratch_app_url`."""
    with serve(demo_data) as url:
        yield url


@pytest.fixture(scope="session")
def scratch_app_url(tmp_path_factory) -> Iterator[str]:
    """A second, smaller server with its own data, for tests that change stored settings."""
    data = tmp_path_factory.mktemp("scratch-demo") / "data"
    demo.build(data, episodes=1, limit=2, seconds=5)
    with serve(data) as url:
        yield url


@pytest.fixture(scope="session")
def warming_app_url(tmp_path_factory) -> Iterator[str]:
    """A server whose search index never becomes ready, so every search answers "Search is warming up"."""
    data = tmp_path_factory.mktemp("warming-demo") / "data"
    demo.build(data, episodes=1, limit=2, seconds=5)
    def never_ready(app) -> None:
        original = app.router.lifespan_context

        @contextlib.asynccontextmanager
        async def lifespan(a):
            async with original(a):
                await asyncio.to_thread(a.state.search_ready.wait, 30)   # let the real warm-up finish, then undo it
                a.state.search_ready.clear()
                yield
        app.router.lifespan_context = lifespan

    with serve(data, prepare=never_ready) as url:
        yield url


@pytest.fixture(scope="session")
def playwright_driver() -> Iterator:
    with playwright_sync.sync_playwright() as p:
        yield p


@pytest.fixture(scope="session")
def browser(playwright_driver) -> Iterator:
    channel = os.environ.get("PLEXIAC_BROWSER_CHANNEL") or None
    b = playwright_driver.chromium.launch(channel=channel)
    yield b
    b.close()


@pytest.fixture(scope="session")
def bfcache_browser(playwright_driver) -> Iterator:
    """A browser with the back/forward cache left on (Playwright switches it off by default)."""
    channel = os.environ.get("PLEXIAC_BROWSER_CHANNEL") or None
    b = playwright_driver.chromium.launch(channel=channel, ignore_default_args=["--disable-back-forward-cache"])
    yield b
    b.close()


class Guard:
    """Collects console errors and page errors; `check()` fails the test on any (a CSP violation is a console error)."""

    def __init__(self, page) -> None:
        self.problems: list[str] = []
        page.on("console", lambda m: self.problems.append(f"console {m.type}: {m.text}") if m.type == "error" else None)
        page.on("pageerror", lambda e: self.problems.append(f"page error: {e}"))

    def check(self) -> None:
        assert not self.problems, "browser reported problems:\n" + "\n".join(self.problems)


def _page(browser, **options) -> Iterator:
    context = browser.new_context(**options)
    page = context.new_page()
    page.set_default_timeout(10_000)
    guard = Guard(page)
    page.guard = guard
    try:
        yield page
        guard.check()
    finally:
        context.close()


@pytest.fixture
def page_phone(browser) -> Iterator:
    yield from _page(browser, viewport=PHONE, has_touch=True, is_mobile=True, device_scale_factor=1, color_scheme="light")


@pytest.fixture
def page_wide(browser) -> Iterator:
    yield from _page(browser, viewport=WIDE, device_scale_factor=1, color_scheme="light")


def shot(page, name: str) -> None:
    """Write a PNG named `name` into the folder in PLEXIAC_SHOTS; does nothing when it is unset."""
    folder = os.environ.get("PLEXIAC_SHOTS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f"{name}.png"))
