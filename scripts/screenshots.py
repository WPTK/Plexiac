#!/usr/bin/env python3
"""Capture every page of the web UI on demo data: phone and wide, light and dark, at device scale factor 2.

    python scripts/screenshots.py --data-dir DEMO_DIR --out SHOTS_DIR [--themes amber,cobalt] [--layouts rows,cards]

DEMO_DIR comes from scripts/demo_library.py. Files are named <page>-<theme>-<layout>-<mode>-<phone|wide>.png.
Set PLEXIAC_BROWSER_CHANNEL=msedge (or chrome) to use an installed browser; otherwise Playwright's Chromium is used.
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# Pages to capture. Later workers add a row when they add a route.
# (name, path, layout_matters): the layout only changes how search results look, so other pages are shot with the first
# layout given.
PAGES = [
    ("search", "/search?q=are+you+kidding", True),
    ("search-empty", "/", True),
    ("scene", "/scene/1?t=8000", False),
    ("meme", "/make/meme?item=1&t=8000", False),
    ("strip", "/make/strip?item=1&t=8000", False),
    ("clip", "/make/clip?item=1&t=8000", False),
    ("saved", "/saved", False),
    ("status", "/status", False),
    ("settings", "/settings", False),
    ("setup", "/setup", False),
    ("setup-connect", "/setup/connect", False),
]
SIZES = {"phone": {"width": 390, "height": 844}, "wide": {"width": 1280, "height": 800}}
MODES = ("light", "dark")


def serve(data_dir: Path):
    import uvicorn

    from plexiac import demo
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(demo.demo_app(data_dir), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise SystemExit("The demo server did not start.")
        time.sleep(0.05)
    return server, thread, f"http://127.0.0.1:{port}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--themes", default="amber,cobalt,violet")
    parser.add_argument("--layouts", default="rows,cards,panels")
    parser.add_argument("--pages", default="", help="only these page names, comma separated")
    args = parser.parse_args()
    themes, layouts = args.themes.split(","), args.layouts.split(",")
    only = {p for p in args.pages.split(",") if p}
    args.out.mkdir(parents=True, exist_ok=True)

    from playwright.sync_api import sync_playwright
    os.environ["PLEXIAC_DEV"] = "1"
    server, thread, base = serve(args.data_dir)
    count = 0
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel=os.environ.get("PLEXIAC_BROWSER_CHANNEL") or None)
            for size_name, viewport in SIZES.items():
                for mode in MODES:
                    context = browser.new_context(viewport=viewport, device_scale_factor=2, color_scheme=mode,
                                                  has_touch=size_name == "phone", is_mobile=size_name == "phone")
                    page = context.new_page()
                    page.on("console", lambda m: print(f"  console {m.type}: {m.text}") if m.type == "error" else None)
                    for theme in themes:
                        for layout in layouts:
                            page.add_init_script(
                                f"try{{localStorage.setItem('plexiac.theme','{theme}');localStorage.setItem('plexiac.layout','{layout}');"
                                f"localStorage.setItem('color-scheme','{mode}')}}catch(e){{}}")
                            for name, path, layout_matters in PAGES:
                                if (only and name not in only) or (not layout_matters and layout != layouts[0]):
                                    continue
                                page.goto(base + path)
                                page.wait_for_load_state("networkidle")
                                page.wait_for_timeout(150)
                                page.screenshot(path=str(args.out / f"{name}-{theme}-{layout}-{mode}-{size_name}.png"))
                                count += 1
                    context.close()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=30)
    print(f"Wrote {count} screenshots to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
