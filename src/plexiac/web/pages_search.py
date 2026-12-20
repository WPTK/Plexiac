"""HTML pages: search and the scene view. A stub until the search page work lands; the shell is in base.html."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from plexiac.web.render import render

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
@router.get("/search", response_class=HTMLResponse)
async def search_page(request: Request) -> HTMLResponse:
    return render(request, "search.html", title="Search", nav="search")


@router.get("/scene/{item}", response_class=HTMLResponse)
async def scene_page(request: Request, item: str, t: int = 0) -> HTMLResponse:
    return render(request, "scene.html", title="Scene", nav="search")

