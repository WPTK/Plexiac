"""Pages that belong to the shell itself: the error page and the start page. Each lane has its own pages_*.py."""
from __future__ import annotations

from .conftest import PageCase

CASES = [
    PageCase("start", "/", ready="#q", theme=True),
    PageCase("error-page", "/nowhere-at-all", ready="h1", theme=True),
]
