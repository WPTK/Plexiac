#!/usr/bin/env python3
"""Capture every page of the web UI on demo data: phone and wide, light and dark, at device scale factor 2.

    python scripts/screenshots.py --data-dir DEMO_DIR --out SHOTS_DIR [--themes amber,cobalt] [--layouts rows,cards]
    python scripts/screenshots.py --set public --data-dir FILM_DEMO_DIR --out docs/img [--port 7566]

DEMO_DIR comes from scripts/demo_library.py. The "public" set writes the six README pictures (see docs/img/README.md)
from a demo built out of real, freely licensed films (`demo_library.py --from-dir`). Files are named <page>-<theme>-<layout>-<mode>-<phone|wide>.png.
Set PLEXIAC_BROWSER_CHANNEL=msedge (or chrome) to use an installed browser; otherwise Playwright's Chromium is used.
"""
from __future__ import annotations

import argparse
import os
import re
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


def serve(data_dir: Path, port: int = 0):
    import uvicorn

    from plexiac import demo
    if not port:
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


# ---- the public set: the pictures in README.md and the install guide -------------------------------------------------

PHRASE = "Celia"                             # said in all three parts of the demo show, twice in the second
SCENE_ITEM, SCENE_MS = 2, 27_500             # part two, "...and, action!": a strong frame and the line is the first row of the transcript
MEME_MS = 32_000                             # "Why don't you just admit that you're freaked out by my robot hand?", the meme's own caption
PUBLIC_PHONE = {"width": 390, "height": 844}
PUBLIC_WIDE = {"width": 1280, "height": 800}
THEME_SHOTS = [("amber", "light"), ("cobalt", "light"), ("mint", "light"), ("violet", "dark"), ("forest", "dark"), ("crimson", "dark")]
MAX_BYTES = 600_000

_IMAGES_READY = """() => [...document.images].every(i => i.complete && i.naturalWidth > 0) &&
  ![...document.querySelectorAll('.skeleton, .spinner, [aria-busy="true"]')].some(e => e.getClientRects().length > 0)"""


def settle(page, timeout: int = 60_000) -> None:
    """Every picture on the page decoded, no placeholder or busy marker left, then a moment for fades to finish."""
    page.wait_for_load_state("networkidle")
    page.wait_for_function(_IMAGES_READY, timeout=timeout)
    page.evaluate("() => document.fonts.ready")
    page.wait_for_timeout(700)


def scroll_to(page, selector: str, below_header: int = 72) -> None:
    """Scroll so the element sits just under the sticky header, then let any scroll-linked change settle."""
    page.evaluate("([sel, gap]) => window.scrollTo(0, document.querySelector(sel).getBoundingClientRect().top + scrollY - gap)",
                  [selector, below_header])
    page.wait_for_timeout(500)


def new_page(browser, viewport: dict, theme: str, layout: str, mode: str):
    phone = viewport["width"] < 600
    context = browser.new_context(viewport=viewport, device_scale_factor=2, color_scheme=mode, has_touch=phone, is_mobile=phone,
                                  reduced_motion="reduce")
    page = context.new_page()
    page.add_init_script(f"try{{localStorage.setItem('plexiac.theme','{theme}');localStorage.setItem('plexiac.layout','{layout}');"
                         f"localStorage.setItem('color-scheme','{mode}')}}catch(e){{}}")
    page.on("console", lambda m: print(f"  console {m.type}: {m.text}") if m.type == "error" else None)
    return context, page


def shrink(path: Path) -> int:
    """Keep the PNG under MAX_BYTES: an adaptive 256-colour palette first, then smaller sizes; text stays crisp."""
    from PIL import Image
    image = Image.open(path).convert("RGB")
    for scale in (1.0, 0.9, 0.8, 0.7):
        out = image if scale == 1.0 else image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)
        if path.stat().st_size <= MAX_BYTES and scale == 1.0:
            return path.stat().st_size
        out.save(path, optimize=True)
        if path.stat().st_size <= MAX_BYTES:
            break
        out.quantize(256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE).save(path, optimize=True)
        if path.stat().st_size <= MAX_BYTES:
            break
    return path.stat().st_size


def public_set(browser, base: str, out: Path) -> int:
    from PIL import Image
    out.mkdir(parents=True, exist_ok=True)
    query = f"/search?q={PHRASE.replace(' ', '+')}"
    written: list[Path] = []

    def keep(page, name: str, **options) -> None:
        path = out / name
        page.screenshot(path=str(path), **options)
        written.append(path)

    # search, phone, light
    context, page = new_page(browser, PUBLIC_PHONE, "amber", "rows", "light")
    page.goto(base + query)
    settle(page)
    keep(page, "search-phone.png")
    # scene, phone: the transcript line that is current at SCENE_MS
    page.goto(base + f"/scene/{SCENE_ITEM}?t={SCENE_MS}")
    settle(page)
    scroll_to(page, "#frame-box", 64)   # the picture is pinned under the header, so stop where it just is
    keep(page, "scene-phone.png")
    # meme builder with the spoken line as the caption
    page.goto(base + f"/make/meme?item=1&t={MEME_MS}")      # the builder starts with the spoken line as the bottom caption
    settle(page)
    keep(page, "meme-phone.png")
    # clip builder with a finished result
    page.goto(base + "/make/clip?item=1&start=30800&end=34000")
    settle(page)
    page.locator(".seg label:has(input[value='gif'])").click()
    page.locator("#preset").select_option("small")
    with page.expect_response(re.compile(r".*/api/clip.*"), timeout=180_000):
        page.locator("#make-clip").click()
    page.locator("#result").wait_for(state="visible", timeout=180_000)
    page.locator("#result-media img, #result-media video").first.wait_for(state="attached")
    settle(page)
    scroll_to(page, "#film-title", 262)   # the stage stays pinned above, the finished clip below it
    keep(page, "clip-phone.png")
    context.close()
    # search, wide, cards, dark
    context, page = new_page(browser, PUBLIC_WIDE, "amber", "cards", "dark")
    page.goto(base + query)
    settle(page)
    keep(page, "search-wide.png")
    context.close()
    # six themes of the same results, side by side
    tiles = []
    for theme, mode in THEME_SHOTS:
        context, page = new_page(browser, {"width": 390, "height": 760}, theme, "rows", mode)
        page.goto(base + query)
        settle(page)
        tile = out / f".theme-{theme}.png"
        page.screenshot(path=str(tile))
        tiles.append(tile)
        context.close()
    images = [Image.open(t).convert("RGB") for t in tiles]
    gap = 0
    scale = 0.7
    w, h = round(images[0].width * scale), round(images[0].height * scale)
    sheet = Image.new("RGB", (w * len(images) + gap * (len(images) - 1), h), (255, 255, 255))
    for i, image in enumerate(images):
        sheet.paste(image.resize((w, h), Image.LANCZOS), (i * (w + gap), 0))
    sheet.save(out / "themes.png", optimize=True)
    written.append(out / "themes.png")
    for t in tiles:
        t.unlink()
    for path in written:
        size = shrink(path)
        print(f"  {path.name}: {Image.open(path).size[0]}x{Image.open(path).size[1]}, {size} bytes")
    return len(written)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--themes", default="amber,cobalt,violet")
    parser.add_argument("--layouts", default="rows,cards,panels")
    parser.add_argument("--set", dest="which", choices=("all", "public"), default="all", help="'public' writes the six README pictures")
    parser.add_argument("--port", type=int, default=0, help="serve on this 127.0.0.1 port (default: any free one)")
    parser.add_argument("--pages", default="", help="only these page names, comma separated")
    args = parser.parse_args()
    themes, layouts = args.themes.split(","), args.layouts.split(",")
    only = {p for p in args.pages.split(",") if p}
    args.out.mkdir(parents=True, exist_ok=True)

    from playwright.sync_api import sync_playwright
    os.environ["PLEXIAC_DEV"] = "1"
    server, thread, base = serve(args.data_dir, args.port)
    count = 0
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel=os.environ.get("PLEXIAC_BROWSER_CHANNEL") or None)
            if args.which == "public":
                count = public_set(browser, base, args.out)
                browser.close()
                print(f"Wrote {count} pictures to {args.out}")
                return 0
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
