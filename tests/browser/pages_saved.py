"""The Saved pages and the states of them a link can reach. Each lane has its own pages_*.py.

The pieces are made through POST /api/saved, so the page list needs no fixture of its own: each case sets the saved
store to the state it needs (`seed`) and reloads, whatever ran before it on the same server."""
from __future__ import annotations

import io
from urllib.parse import urlsplit

from PIL import Image

from .conftest import ITEM, PageCase


def _png(color: str) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (640, 360), color).save(out, "PNG")
    return out.getvalue()


def _gif() -> bytes:
    out = io.BytesIO()
    frames = [Image.new("P", (640, 360), c) for c in (1, 2)]
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], duration=200, loop=0)
    return out.getvalue()


def base_of(page) -> str:
    parts = urlsplit(page.url)
    return f"{parts.scheme}://{parts.netloc}"


def clear(page) -> None:
    base = base_of(page)
    for entry in page.request.get(f"{base}/api/saved?limit=200").json()["items"]:
        page.request.delete(f"{base}/api/saved/{entry['id']}")


def make(page, *, kind: str = "meme", mime: str = "image/png", title: str = "Piece", caption: str = "Hello there",
         item: int | None = ITEM, color: str = "#336699") -> int:
    """One saved piece, made the way the editor makes it. Returns its id."""
    import json

    data = _gif() if mime == "image/gif" else _png(color)
    form = {"kind": kind, "title": title, "params": json.dumps({"t": 3000, "caption": caption})}
    if item is not None:
        form["item"] = str(item)
    r = page.request.post(f"{base_of(page)}/api/saved", multipart={
        **form, "file": {"name": "x" + (".gif" if mime == "image/gif" else ".png"), "mimeType": mime, "buffer": data}})
    assert r.status == 201, r.text()
    return r.json()["id"]


def go(page, path: str) -> None:
    """Open a page of this server. `page.response` follows, so the checks that compare the page with its own headers
    (the origin test reads the policy and nonce of the response) see the page that is on screen, not the first load."""
    page.response = page.goto(base_of(page) + path, wait_until="networkidle")


def seed(page, *, pieces: int = 4) -> dict:
    """Empty the store, make `pieces` pictures and one GIF, and open /saved. Returns {"picture": id, "gif": id, "ids": [...]}"""
    clear(page)
    colors = ["#336699", "#996633", "#339966", "#993366"]
    ids = [make(page, color=colors[i % 4], title=f"Piece {i}", caption=f"Caption {i}") for i in range(pieces)]
    gif = make(page, kind="clip", mime="image/gif", title="Moving", caption="Moving caption")
    go(page, "/saved")
    return {"picture": ids[0], "gif": gif, "ids": [*ids, gif]}


def _pieces(page) -> None:
    seed(page)
    page.locator("#wall .hit").first.wait_for()


def _empty(page) -> None:
    clear(page)
    go(page, "/saved")
    page.locator(".empty .none").wait_for()


def _open_piece(page, which: str) -> None:
    made = seed(page)
    with page.expect_navigation() as moved:
        page.locator(f"a[href$='/saved/{made[which]}']").click()
    page.response = moved.value
    page.wait_for_load_state("networkidle")
    page.locator(".piece .stage").wait_for()


def _picture(page) -> None:
    _open_piece(page, "picture")


def _gif_piece(page) -> None:
    _open_piece(page, "gif")


def _remove_sheet(page) -> None:
    _open_piece(page, "picture")
    page.locator("a[data-open-sheet=remove]").click()
    page.locator("#remove[open]").wait_for(state="visible")
    page.wait_for_function("() => document.getAnimations().length === 0")


def _confirm_page(page) -> None:
    made = seed(page)
    go(page, f"/saved/{made['picture']}?confirm=1")



CASES = [
    PageCase("saved", "/saved", act=_pieces, theme=True),
    PageCase("saved-empty", "/saved", act=_empty),
    PageCase("saved-picture", "/saved", act=_picture, theme=True),
    PageCase("saved-gif", "/saved", act=_gif_piece),
    PageCase("saved-remove-sheet", "/saved", act=_remove_sheet),
    PageCase("saved-remove-page", "/saved", act=_confirm_page),
]
