"""Browser test harness: the real app on generated demo data, driven by Playwright.

Browsers are never downloaded here. On a machine with Edge set PLEXIAC_BROWSER_CHANNEL=msedge (or chrome); in CI the
job installs Chromium and the variable stays unset. Set PLEXIAC_SHOTS to a folder to have `shot()` write PNGs.

PLEXIAC_BROWSER_ENGINE picks the engine: `chromium` (the default) or `webkit`. The channel variable applies to
chromium only. A test marked `chromium_only("reason")` is skipped under any other engine and the reason is shown.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api", reason="install the 'browser' extra to run browser tests")

from plexiac import demo  # noqa: E402

PHONE = {"width": 390, "height": 844}
WIDE = {"width": 1280, "height": 800}


ENGINES = ("chromium", "webkit")


def engine_name() -> str:
    return (os.environ.get("PLEXIAC_BROWSER_ENGINE") or "chromium").strip().lower()


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "chromium_only(reason): depends on something Chromium-specific; skipped under another engine")


def pytest_runtest_logstart(nodeid):
    """With PLEXIAC_TEST_TRACE set, one line as each test starts: the log of a run that hangs then names the test.
    It writes to the process's own stderr, because an xdist worker has no terminal reporter; the worker id says which."""
    if os.environ.get("PLEXIAC_TEST_TRACE"):
        worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        print(f"[{worker}] start {nodeid}", file=sys.__stderr__, flush=True)


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/browser" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.browser)
        marker = item.get_closest_marker("chromium_only")
        if marker and engine_name() != "chromium":
            reason = marker.args[0] if marker.args else marker.kwargs.get("reason", "Chromium only")
            item.add_marker(pytest.mark.skip(reason=f"chromium only under {engine_name()}: {reason}"))


def launch(playwright, **options):
    """The one place that chooses the engine. The channel (an installed Edge or Chrome) applies to chromium only."""
    name = engine_name()
    if name not in ENGINES:   # checked here, so an ordinary unit-test run never trips over a stray variable
        raise pytest.UsageError(
            f"PLEXIAC_BROWSER_ENGINE={os.environ.get('PLEXIAC_BROWSER_ENGINE')!r} is not an engine; use one of {', '.join(ENGINES)}")
    if name == "webkit":
        return playwright.webkit.launch(**options)
    return playwright.chromium.launch(channel=os.environ.get("PLEXIAC_BROWSER_CHANNEL") or None, **options)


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

    # The listening socket is made here and handed to uvicorn, so the port is held from the moment it is chosen
    # and several workers starting together can never be given the same one.
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    try:
        app = demo.demo_app(data)
        if prepare:
            prepare(app)
    except BaseException:
        sock.close()
        raise
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, name="demo-server", daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    try:
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("the demo server did not start")
            time.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=30)
        sock.close()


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
    b = launch(playwright_driver)
    yield b
    b.close()


@pytest.fixture(scope="session")
def bfcache_browser(playwright_driver) -> Iterator:
    """A browser with the back/forward cache left on (Playwright switches it off by default)."""
    if engine_name() != "chromium":
        pytest.skip("chromium only: the back/forward cache flag is a Chromium launch argument")
    b = launch(playwright_driver, ignore_default_args=["--disable-back-forward-cache"])
    yield b
    b.close()


class Guard:
    """Collects console errors and page errors; `check()` fails the test on any (a CSP violation is a console error)."""

    def __init__(self, page) -> None:
        self.problems: list[str] = []   # tests may read and clear this list
        self._forgiven: list[str] = []   # statuses a test made a request fail with on purpose
        self._sources: list[tuple[str, str]] = []   # (problem text, url of the resource the console message is about)
        self._loads_404: dict[str, int] = {}   # main-frame document responses that answered 404, per URL
        page.on("console", self._on_console)
        page.on("response", self._on_response)
        page.on("pageerror", lambda e: self.problems.append(f"page error: {e}"))
        # Not problems by themselves (a test may end a request on purpose): the report of a problem lists them, because
        # "a request failed" in the console does not say which request, or where the page was.
        self._ended: list[str] = []
        page.on("requestfailed", lambda r: self._ended.append(
            f"{r.method} {r.url} ({r.resource_type}): {r.failure}  [page at {page.url}]"))

    def _on_response(self, response) -> None:
        request = response.request
        if request.resource_type == "document" and request.frame.parent_frame is None and response.status == 404:
            self._loads_404[response.url] = self._loads_404.get(response.url, 0) + 1

    def forgive(self, status: int) -> None:
        """A test makes requests fail with this status on purpose. The browser logs a console error for each one, a moment
        after the response event, so the error is dropped when it arrives and not once at a time the test has guessed."""
        self._forgiven.append(f"status of {status}")
        self.problems[:] = [p for p in self.problems if f"status of {status}" not in p]

    def _on_console(self, message) -> None:
        if message.type == "error":
            if any(marker in message.text for marker in self._forgiven):
                return
            text = f"console {message.type}: {message.text}"
            self.problems.append(text)
            self._sources.append((text, (message.location or {}).get("url", "")))

    def expect_document_404(self, response) -> None:
        """The page's own document answered 404 on purpose, and every engine logs one console error for each such load
        (a test that reloads has two). Check the status of the response, then drop at most one console error per 404
        load of that document, found by URL and not by wording. Any further console error about that URL (a
        Content-Security-Policy violation on the error page, say) stays in `problems`. At least one must exist."""
        assert response.status == 404, f"the page answered {response.status}, not 404"
        allowed = self._loads_404.get(response.url, 0)
        assert allowed, f"no 404 load of {response.url} was seen"
        about = [text for text, url in self._sources if url == response.url and text in self.problems]
        if engine_name() == "chromium":
            assert about, f"no console error about {response.url} was logged for the 404 document: {self.problems}"
        elif not about:
            # WebKit logs the 404 of the page's own document too, but may leave the message's source URL empty.
            about = [text for text, url in self._sources if not url and text in self.problems]
        for text in about[:allowed]:
            self.problems.remove(text)

    def check(self) -> None:
        where = dict(self._sources)
        assert not self.problems, "browser reported problems:\n" + "\n".join(
            f"{text}  [source: {where.get(text) or 'none given'}]" for text in self.problems) + (
            "\nrequests that ended without an answer, the last twelve:\n" + "\n".join(self._ended[-12:]) if self._ended else "")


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


def wait_for_items(page, items: list, count: int = 1, timeout_ms: int = 10_000) -> None:
    """Wait until a list the test's own handlers fill (a held route, a request listener) has `count` entries.
    Those handlers run on the Python side, a moment after the page has acted, so a read right after the page's own wait can
    come first. This polls the list, with a deadline, and lets Playwright deliver its events between looks."""
    waited = 0
    while len(items) < count:
        if waited >= timeout_ms:
            raise AssertionError(f"waited {timeout_ms} ms for {count} entries, have {len(items)}: {items!r}")
        page.wait_for_timeout(50)
        waited += 50


def shot(page, name: str) -> None:
    """Write a PNG named `name` into the folder in PLEXIAC_SHOTS; does nothing when it is unset."""
    folder = os.environ.get("PLEXIAC_SHOTS")
    if folder:
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f"{name}.png"))


# --- The page list the accessibility, reflow and origin tests share ---------------------------------------

ITEM = 2   # an item the demo build always has


class PageCase:
    """One page, and the steps that bring it to the state worth checking (a dialog open, results listed).

    The page list is not written here. Every `tests/browser/pages_<lane>.py` module defines a list called `CASES`
    of these objects, and `PAGES` below is the concatenation of all of them, in file-name order. A lane adds its
    pages by adding or editing its own `pages_*.py` file and touches nothing shared.

        PageCase(name, path, ready=None, act=None, phone_only=False, theme=False)

    name        unique id shown in test names (kebab-case); "error-page" is expected to answer 404
    path        the URL path and query, starting with "/"; `ITEM` is an item the demo data always has
    ready       a CSS selector that must be attached before the page counts as loaded (default: no wait)
    act         a function taking the Playwright page, run after load, that opens a dialog or sheet and waits for it
    phone_only  true for a state that exists only at phone width (skipped at wide size)
    theme       true to also run the colour-contrast check in every theme, in light and dark (keep to a few pages)
    """

    def __init__(self, name: str, path: str, ready: str | None = None, act=None, phone_only: bool = False,
                 theme: bool = False) -> None:
        self.name, self.path, self.ready, self.act, self.phone_only, self.theme = name, path, ready, act, phone_only, theme

    def __repr__(self) -> str:
        return self.name


def _gather() -> list[PageCase]:
    import importlib
    import pkgutil

    found: list[PageCase] = []
    for module in sorted(pkgutil.iter_modules([str(Path(__file__).parent)]), key=lambda m: m.name):
        if module.name.startswith("pages_"):
            found.extend(importlib.import_module(f"{__package__}.{module.name}").CASES)
    names = [c.name for c in found]
    assert found, "no page cases found: every tests/browser/pages_*.py must define CASES, and the axe, reflow, origin and contrast tests need them"
    assert {"start", "error-page"} <= set(names), f"the start and error-page cases are required, found {sorted(names)}"
    assert any(c.theme for c in found), "at least one case must set theme=True, or the every-theme contrast test runs nothing"
    assert len(names) == len(set(names)), f"page names repeat across pages_*.py: {sorted(n for n in names if names.count(n) > 1)}"
    return found


PAGES: list[PageCase] = _gather()


def cases(*, phone: bool) -> list:
    """pytest params for the pages that exist at this width."""
    return [pytest.param(c, id=c.name) for c in PAGES if phone or not c.phone_only]


@pytest.fixture(scope="session")
def pages_app_url(tmp_path_factory) -> Iterator[str]:
    """A server of its own for the page-list tests, so "Saved (empty)" really is empty whatever ran before."""
    data = tmp_path_factory.mktemp("pages-demo") / "data"
    demo.build(data, episodes=2, limit=6, seconds=5)
    with serve(data) as url:
        yield url


@contextlib.contextmanager
def visit(browser, base: str, case: PageCase, *, width: int, height: int, scheme: str = "light", mobile: bool = False,
          theme: str | None = None) -> Iterator:
    """Open `case` in a fresh context of the given size and scheme and yield the page once it has settled.
    Console errors and page errors fail the test when the block ends."""
    options: dict = {"viewport": {"width": width, "height": height}, "color_scheme": scheme, "device_scale_factor": 1}
    if mobile:
        options.update(has_touch=True, is_mobile=True)
    if theme:
        # The theme is swapped after the load, which would start colour transitions. Reduced motion switches
        # transitions off in the shell, so what is measured is the theme's colours and never a frame in between.
        options.update(reduced_motion="reduce")
    context = browser.new_context(**options)
    page = context.new_page()
    page.set_default_timeout(15_000)
    guard = Guard(page)
    page.guard = guard
    try:
        page.response = page.goto(base + case.path)
        page.wait_for_load_state("networkidle")
        if case.ready:
            page.locator(case.ready).first.wait_for(state="attached")
        if theme:
            page.evaluate("t => { document.documentElement.dataset.theme = t }", theme)
        if case.act:
            case.act(page)
        yield page
        if case.name == "error-page":
            guard.expect_document_404(page.response)
        guard.check()
    finally:
        context.close()
