"""The recorder behind the browser pass: each flow test records named checks and pictures, and the result of the run
(one JSON file and the pictures) goes to the report folder. Nothing here imports a browser, so a plain unit test can
exercise it. `scripts/flow_report.py` turns the folder into one Markdown report."""
from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import Iterator
from pathlib import Path


class Recorder:
    def __init__(self, flow: str, size: str, folder: Path, engine: str = "chromium") -> None:
        self.flow, self.size, self.folder, self.engine = flow, size, Path(folder), engine
        self.checks: list[dict] = []
        self.shots: list[str] = []
        self.error: str | None = None
        self._started = time.monotonic()

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        """One named result. A false one is kept and the flow goes on, so the report shows every failure of the run."""
        self.checks.append({"name": name, "ok": bool(ok), "detail": str(detail)[:400]})
        return bool(ok)

    def shot(self, page, name: str) -> None:
        """A picture of the page once it is quiet. The file name carries the flow, the size and the engine."""
        page.wait_for_load_state("networkidle", timeout=45_000)   # real frames are cut from the demo files: allow for load
        page.wait_for_function("() => [...document.images].filter((i) => i.getClientRects().length).every((i) => i.complete)")
        file = f"{self.flow}-{self.size}-{re.sub(r'[^a-z0-9-]+', '-', name.lower())}-{self.engine}.png"
        self.folder.mkdir(parents=True, exist_ok=True)
        guard = getattr(page, "guard", None)
        seen = len(guard.problems) if guard is not None else 0
        page.screenshot(path=str(self.folder / file))
        if guard is not None and self.engine == "webkit":
            # WebKit puts a style element into the page to take a picture, and the page's own policy refuses it and
            # logs an error. Only that message, and only from the moment of the picture, is dropped.
            guard.problems[seen:] = [p for p in guard.problems[seen:] if "Refused to apply a stylesheet" not in p]
        self.shots.append(file)

    @property
    def passed(self) -> bool:
        return self.error is None and bool(self.checks) and all(c["ok"] for c in self.checks)

    def failures(self) -> list[dict]:
        return [c for c in self.checks if not c["ok"]]

    def write(self) -> Path:
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / f"{self.flow}-{self.size}-{self.engine}.json"
        path.write_text(json.dumps({
            "flow": self.flow, "size": self.size, "engine": self.engine, "status": "pass" if self.passed else "fail",
            "seconds": round(time.monotonic() - self._started, 1), "error": self.error, "checks": self.checks,
            "shots": self.shots}, indent=2), encoding="utf-8")
        return path


@contextlib.contextmanager
def record(flow: str, size: str, folder: Path, page=None, engine: str = "chromium") -> Iterator[Recorder]:
    """Run one flow. The result file is written however the flow ends; the test then fails if any check was false or
    the flow stopped early. With `page`, console and page errors the Guard saw become one more check."""
    rec = Recorder(flow, size, folder, engine)
    try:
        yield rec
    except BaseException as exc:   # the flow stopped early: say where, keep what was recorded, and let it fail
        rec.error = f"{type(exc).__name__}: {str(exc).strip()[:600]}"
        _guard(rec, page)
        rec.write()
        raise
    _guard(rec, page)
    rec.write()
    if not rec.passed:
        lines = [f"{c['name']}: {c['detail']}" for c in rec.failures()] or ["no check was recorded"]
        raise AssertionError(f"flow {flow} at {size} failed {len(lines)} check(s):\n" + "\n".join(lines))


def _guard(rec: Recorder, page) -> None:
    guard = getattr(page, "guard", None)
    if guard is not None:
        rec.check("no console or page errors", not guard.problems, "; ".join(guard.problems))
