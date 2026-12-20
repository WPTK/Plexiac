"""HTML pages: the meme, strip and clip builders. A stub until the builder work lands."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from plexiac.web.render import render

router = APIRouter()


@router.get("/make/meme", response_class=HTMLResponse)
async def meme_page(request: Request) -> HTMLResponse:
    return render(request, "meme.html", title="Meme", nav="search")


@router.get("/make/strip", response_class=HTMLResponse)
async def strip_page(request: Request) -> HTMLResponse:
    return render(request, "strip.html", title="Strip", nav="search")


@router.get("/make/clip", response_class=HTMLResponse)
async def clip_page(request: Request) -> HTMLResponse:
    return render(request, "clip.html", title="Clip", nav="search")

