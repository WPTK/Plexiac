"""HTML pages: Saved, Status, Settings and Setup, plus the component kit used while developing the UI."""
from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from plexiac.web.render import render

router = APIRouter()


@router.get("/saved", response_class=HTMLResponse)
async def saved_page(request: Request) -> HTMLResponse:
    return render(request, "saved.html", title="Saved", nav="saved")


@router.get("/status", response_class=HTMLResponse)
async def status_page(request: Request) -> HTMLResponse:
    return render(request, "status.html", title="Status", nav="status")


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request) -> HTMLResponse:
    return render(request, "settings.html", title="Settings", nav="status")


@router.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request) -> HTMLResponse:
    return render(request, "setup.html", title="Set up", nav="status")



@router.get("/_kit", response_class=HTMLResponse)
async def kit_page(request: Request) -> HTMLResponse:
    """Every shared component in every state. Only answers when PLEXIAC_DEV=1."""
    if os.environ.get("PLEXIAC_DEV") != "1":
        raise HTTPException(404)
    return render(request, "_kit.html", title="Component kit", nav="status")
