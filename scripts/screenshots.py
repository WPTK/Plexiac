"""Capture every page of the web UI on demo data: phone and wide, light and dark, at device scale factor 2.

    python scripts/screenshots.py --data-dir DEMO_DIR --out SHOTS_DIR [--themes amber,cobalt] [--pages start,results]
    python scripts/screenshots.py --set public --data-dir FILM_DEMO_DIR --out docs/img [--port 7566]

DEMO_DIR comes from scripts/demo_library.py. The "public" set writes the README pictures (see docs/img/README.md)
from a demo built out of a real, freely licensed film (`demo_library.py --from-dir`). Files are named
<page>-<theme>-<light|dark>-<phone|wide>.png. Set PLEXIAC_BROWSER_CHANNEL=msedge (or chrome) to use an installed
browser; otherwise Playwright's Chromium is used.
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

# Pages to capture: (name, path). "saved-one" has no fixed path: the first piece in Saved is opened (see saved_one_path).
# Item 1 is part one of the demo film; its lines run from 23 s on, and 30 800 to 34 000 ms is "Why don't you just admit...".
PAGES = [
    ("start", "/"),
    ("results", "/search?q=freaked+out"),
    ("editor-meme", "/edit/1?t=32000&mode=meme"),
    ("editor-strip", "/edit/1?t=32000&mode=strip"),
    ("editor-gif", "/edit/1?t=30800&end=34000&mode=gif"),
    ("saved", "/saved"),
    ("saved-one", ""),
    ("settings", "/settings"),
    ("status", "/status"),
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


# ---- helpers ---------------------------------------------------------------------------------------------------------

QUERY = "/search?q=celia"
THEME_SHOTS = [("amber", "light"), ("cobalt", "light"), ("mint", "light"), ("violet", "dark"), ("forest", "dark"), ("crimson", "dark")]
MAX_BYTES = 400_000
# Moments in part one of the demo film that become Saved pieces, so that Saved shows a wall of pictures.
MEME_MOMENTS = (32_000, 24_000, 37_500, 25_500, 50_500, 41_500)

_IMAGES_READY = """() => [...document.images].filter(i => i.getClientRects().length > 0 && i.getAttribute('src')).every(i => i.complete && i.naturalWidth > 0) &&
  ![...document.querySelectorAll('.skeleton, .spinner, [aria-busy="true"]')].some(e => e.getClientRects().length > 0)"""


def settle(page, timeout: int = 60_000) -> None:
    """Every picture on the page decoded, no placeholder or busy marker left, then a moment for fades to finish."""
    page.wait_for_load_state("networkidle")
    page.wait_for_function(_IMAGES_READY, timeout=timeout)
    page.evaluate("() => document.fonts.ready")
    page.wait_for_timeout(700)


def new_page(browser, viewport: dict, theme: str, mode: str):
    """A fresh context. The theme is the household setting, written by the server as data-theme on <html>; a shot
    sets that attribute after the page has loaded. Light or dark follows the device, so it is the browser's colour scheme."""
    phone = viewport["width"] < 600
    context = browser.new_context(viewport=viewport, device_scale_factor=2, color_scheme=mode, has_touch=phone, is_mobile=phone,
                                  reduced_motion="reduce")
    page = context.new_page()
    page.on("console", lambda m: print(f"  console {m.type}: {m.text}") if m.type == "error" else None)
    page._shot_theme = theme
    return context, page


def visit(page, base: str, path: str) -> None:
    page.goto(base + path)
    page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", page._shot_theme)
    settle(page)


def seed_saved(browser, base: str) -> None:
    """Make six memes and one GIF through the editor, so Saved is not empty. Skipped when Saved already holds pieces."""
    context, page = new_page(browser, SIZES["phone"], "amber", "light")
    try:
        page.goto(base + "/saved")
        if page.locator(".wall .hit").count() >= 7:
            return
        for t in MEME_MOMENTS:
            visit(page, base, f"/edit/1?t={t}&mode=meme")
            with page.expect_response(lambda r: r.url.endswith("/api/saved") and r.request.method == "POST", timeout=120_000):
                page.locator("[data-send] [data-act=save]").first.click()
            page.wait_for_timeout(500)
        visit(page, base, "/edit/1?t=30800&end=34000&mode=gif")
        with page.expect_response(lambda r: "/api/saved" in r.url and r.request.method == "POST", timeout=240_000):
            page.locator("#make-gif").click()
        page.locator("#kind").wait_for(state="visible", timeout=240_000)
    finally:
        context.close()


def saved_one_path(page, base: str) -> str:
    page.goto(base + "/saved")
    href = page.locator(".wall .hit a.go").first.get_attribute("href")
    return href[href.index("/saved/"):] if href else "/saved"


def shrink(path: Path) -> int:
    """Keep the PNG under MAX_BYTES: an adaptive 256-colour palette first, then smaller sizes; text stays crisp."""
    from PIL import Image
    if path.stat().st_size <= MAX_BYTES:
        return path.stat().st_size
    image = Image.open(path).convert("RGB")
    for scale in (1.0, 0.9, 0.8, 0.7, 0.6):
        out = image if scale == 1.0 else image.resize((round(image.width * scale), round(image.height * scale)), Image.Resampling.LANCZOS)
        out.quantize(256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE).save(path, optimize=True)
        if path.stat().st_size <= MAX_BYTES:
            break
    return path.stat().st_size


def capture_page(browser, base: str, out: Path, name: str, path: str, theme: str, mode: str, size: str, height: int = 0) -> Path:
    """One picture. `height` shortens the viewport for pages that are short, so the picture has no empty bottom half."""
    context, page = new_page(browser, {**SIZES[size], "height": height or SIZES[size]["height"]}, theme, mode)
    try:
        if name == "saved-one":
            path = saved_one_path(page, base)
        visit(page, base, path)
        target = out / f"{name}-{theme}-{mode}-{size}.png"
        page.screenshot(path=str(target))
        return target
    finally:
        context.close()


# ---- the public set: the pictures in README.md ------------------------------------------------------------------------

def public_set(browser, base: str, out: Path) -> int:
    from PIL import Image
    out.mkdir(parents=True, exist_ok=True)
    seed_saved(browser, base)
    written = [
        capture_page(browser, base, out, "results", QUERY, "amber", "light", "phone", 580),
        capture_page(browser, base, out, "results", QUERY, "amber", "dark", "wide", 440),
        capture_page(browser, base, out, "editor-meme", "/edit/1?t=32000&mode=meme", "amber", "light", "phone"),
        capture_page(browser, base, out, "editor-gif", "/edit/1?t=30800&end=34000&mode=gif", "amber", "light", "phone"),
        capture_page(browser, base, out, "saved", "/saved", "amber", "light", "phone", 580),
    ]
    tiles = []
    for theme, mode in THEME_SHOTS:
        context, page = new_page(browser, {"width": 390, "height": 520}, theme, mode)
        visit(page, base, QUERY)
        tile = out / f".theme-{theme}.png"
        page.screenshot(path=str(tile))
        tiles.append(tile)
        context.close()
    images = [Image.open(t).convert("RGB") for t in tiles]
    scale = 0.7
    w, h = round(images[0].width * scale), round(images[0].height * scale)
    sheet = Image.new("RGB", (w * len(images), h), (255, 255, 255))
    for i, image in enumerate(images):
        sheet.paste(image.resize((w, h), Image.Resampling.LANCZOS), (i * w, 0))
    sheet.save(out / "themes.png", optimize=True)
    written.append(out / "themes.png")
    for t in tiles:
        t.unlink()
    for path in written:
        size = shrink(path)
        with Image.open(path) as im:
            print(f"  {path.name}: {im.size[0]}x{im.size[1]}, {size} bytes")
    return len(written)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--themes", default="amber,cobalt,violet")
    parser.add_argument("--set", dest="which", choices=("all", "public"), default="all", help="'public' writes the README pictures")
    parser.add_argument("--port", type=int, default=0, help="serve on this 127.0.0.1 port (default: any free one)")
    parser.add_argument("--pages", default="", help="only these page names, comma separated")
    args = parser.parse_args()
    themes = args.themes.split(",")
    only = {p for p in args.pages.split(",") if p}
    args.out.mkdir(parents=True, exist_ok=True)

    from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports] - the browser extra is not installed where types are checked
    os.environ["PLEXIAC_DEV"] = "1"
    server, thread, base = serve(args.data_dir, args.port)
    count = 0
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel=os.environ.get("PLEXIAC_BROWSER_CHANNEL") or None)
            try:
                if args.which == "public":
                    count = public_set(browser, base, args.out)
                    print(f"Wrote {count} pictures to {args.out}")
                    return 0
                seed_saved(browser, base)
                for size in SIZES:
                    for mode in MODES:
                        for theme in themes:
                            for name, path in PAGES:
                                if only and name not in only:
                                    continue
                                capture_page(browser, base, args.out, name, path, theme, mode, size)
                                count += 1
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=30)
    print(f"Wrote {count} screenshots to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
