"""The media half of the JSON API: stills, previews, memes, strips, clips, the saved gallery and the cache.

Every route that can start FFmpeg goes through `_serve`, which cancels the work when the client disconnects.
Responses never contain a filesystem path or an FFmpeg command line.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
import time
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, StringConstraints, ValidationError
from starlette.datastructures import FormData
from starlette.formparsers import MultiPartException, MultiPartParser

from plexiac.index import timing
from plexiac.lifecycle import RETRY_AFTER_S
from plexiac.media import clip as clips
from plexiac.media import frames, history, knobs, links, probe
from plexiac.media.cache import Pins
from plexiac.media.caption import compose_still, missing
from plexiac.media.context import MediaContext
from plexiac.media.flight import together
from plexiac.media.imagesafe import ImageTooLarge, open_image_safely
from plexiac.media.paths import MediaMissing, MediaOutsideRoots
from plexiac.media.runner import Busy, Cancelled, FFmpegError
from plexiac.media.strip import compose_strip
from plexiac.models import CaptionBox, CaptionStyle, TimedCaption
from plexiac.textnorm import caption_from_line
from plexiac.web import errors
from plexiac.web.params import MAX_INT, MAX_PARAMS_CHARS, Whole, saved_params_problem, whole_or_none

UPLOAD_LIMIT = 64 * 1024 * 1024
UPLOAD_OVERHEAD = 1_000_000            # multipart framing and the small fields, on top of the file
UPLOAD_MAX_FIELDS = 8
UPLOAD_IDLE_S = 20.0                   # a body that sends nothing for this long is dropped (408)
UPLOAD_GRACE_S = 10.0                 # the average rate is not judged before the body has been arriving this long
UPLOAD_MIN_RATE = 16 * 1024           # bytes/s the body must average after the grace period (131 kbit/s: below any real link,
                                      # above a one-byte-per-19-seconds trickle, which is then ended within about 20 s) (408)
UPLOAD_MAX_S = 15 * 60                # one body may take this long in all; 64 MB in 15 minutes is about 0.6 Mbit/s, which any
                                      # link an owner would upload over exceeds, and it stops a body just above the floor
                                      # from holding one of the two upload slots for over an hour (408)
UPLOAD_CHUNK = 1024 * 1024
MAX_BOXES = 6
MAX_TEXT = 300
H_MIN, H_MAX = 90, 1080
STRIP_PREVIEW_HEIGHT = 180
JPEG = "image/jpeg"
CLIP_TYPES = {"mp4": "video/mp4", "webp": "image/webp", "gif": "image/gif"}
HEADER_APPROX = "X-Plexiac-Approximate-Colour"
HEADER_MISSING = "X-Plexiac-Caption-Missing"   # the characters no font draws, percent-encoded; absent when none


def _describe(errors: Sequence[Any]) -> str:
    err = errors[0]
    field = ".".join(str(p) for p in err["loc"] if p not in ("body", "query"))
    return f"The value for '{field}' is not valid: {str(err['msg']).rstrip('.')}."


class _MediaRoute(APIRoute):
    """Validation errors on these routes name the field and say what is wrong, in plain words."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError as e:
                return _fail(422, _describe(list(e.errors())))
        return handler


log = logging.getLogger(__name__)

router = APIRouter(route_class=_MediaRoute)


# --- request bodies ---------------------------------------------------------------------------------------------

Colour = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]


class BoxIn(BaseModel):
    text: str = Field(max_length=MAX_TEXT)
    position: Literal["top", "bottom", "custom"] = "bottom"
    x: float = Field(default=0.5, ge=0, le=1)
    y: float = Field(default=0.9, ge=0, le=1)
    size: float = Field(default=1.0, ge=0.3, le=3.0)
    align: Literal["left", "center", "right"] = "center"


class StyleIn(BaseModel):
    font: Literal["anton", "noto"] = "anton"
    fill: Colour = "#ffffff"
    stroke: Colour = "#000000"
    stroke_ratio: float = Field(default=0.07, ge=0, le=0.2)
    uppercase: bool = True
    max_width: float = Field(default=0.92, ge=0.3, le=1.0)


Boxes = Annotated[list[BoxIn], Field(max_length=MAX_BOXES)]


class MemeIn(BaseModel):
    item: int = Field(ge=1, le=MAX_INT)
    t: int = Field(ge=0, le=MAX_INT)
    boxes: Boxes = []
    style: StyleIn = StyleIn()
    height: int | None = Field(None, ge=H_MIN, le=H_MAX)


class PanelIn(BaseModel):
    item: int = Field(ge=1, le=MAX_INT)
    t: int = Field(ge=0, le=MAX_INT)
    boxes: Boxes = []


class StripIn(BaseModel):
    panels: list[PanelIn] = Field(min_length=2, max_length=4)
    style: StyleIn = StyleIn()
    width: int = Field(720, ge=240, le=1440)


class CropIn(BaseModel):
    mode: Literal["never", "detect"]


class ClipIn(BaseModel):
    item: int = Field(ge=1, le=MAX_INT)
    start: int = Field(ge=0, le=MAX_INT)
    end: int = Field(ge=0, le=MAX_INT)
    format: Literal["mp4", "webp", "gif"]
    preset: Literal["discord", "universal", "small", "full"] = "universal"
    boxes: Boxes = []
    style: StyleIn = StyleIn()
    sound: bool = False
    follow: bool = False


def _boxes(boxes: list[BoxIn]) -> list[CaptionBox]:
    return [CaptionBox(**b.model_dump()) for b in boxes]


MAX_FOLLOW_LINES = 12
MIN_LINE_MS = 100


def _timed_lines(cues: list[tuple[int, int, str]], start: int, end: int, box: BoxIn | None) -> list[TimedCaption]:
    """The lines of a followed clip: cues cut to [start, end], times relative to the start, one line on screen at a time.
    Cues that start within MIN_LINE_MS of each other share the screen (by their own start times, so lines already up when
    the clip begins are not glued together); otherwise a line ends where the next begins, and one left under
    MIN_LINE_MS is dropped. Each carries the request's first box (position, size, align) with the words of the line; the
    words never leave the picture that is drawn from them."""
    base = box or BoxIn(text="")
    out: list[TimedCaption] = []
    group = 0              # the unclipped start of the line being built
    for a, b, text in cues:
        words = caption_from_line(text)[:MAX_TEXT]
        if not words:
            continue
        first, last = max(a, start) - start, min(b, end) - start
        if out and a - group < MIN_LINE_MS:          # the one before would be too short to show: neither is lost
            prior = out.pop()
            words = f"{prior.boxes[0].text}\n{words}"[:MAX_TEXT]
            first, last = prior.start_ms, max(last, prior.end_ms)
        else:
            group = a
        out.append(TimedCaption(first, last, (CaptionBox(**{**base.model_dump(), "text": words}),)))
    for i in range(len(out) - 1):
        if out[i].end_ms > out[i + 1].start_ms:
            out[i] = TimedCaption(out[i].start_ms, out[i + 1].start_ms, out[i].boxes)
    out = [line for line in out if line.end_ms - line.start_ms >= MIN_LINE_MS]
    if len(out) > MAX_FOLLOW_LINES:
        raise ValueError("Use a shorter GIF for line-by-line captions.")
    return out


def _style(style: StyleIn) -> CaptionStyle:
    return CaptionStyle(**style.model_dump())


# --- plumbing ---------------------------------------------------------------------------------------------------

def _fail(status: int, message: str, headers: dict[str, str] | None = None, *, code: str | None = None) -> JSONResponse:
    return JSONResponse(errors.body(status, message, code=code), status_code=status, headers=headers)


def _translate(e: Exception) -> JSONResponse:
    """One place that turns the media layer's exceptions into plain JSON errors."""
    if isinstance(e, Cancelled):
        return _fail(499, "The request was cancelled.")
    if isinstance(e, Busy):
        return _fail(429, "Plexiac is busy rendering. Try again in a moment.", {"Retry-After": "2"})
    if isinstance(e, FFmpegError):
        if e.returncode == -1:
            return _fail(504, "Rendering took too long and was stopped.", code="render_timeout")
        if e.returncode == 0:
            return _fail(502, "No frame could be made here. Try another moment.", code="no_picture")
        return _fail(502, "The file for this title could not be read. Try again.", code="source_unreadable")
    if isinstance(e, KeyError):
        return _fail(404, "That title is gone. Search again.", code="title_gone")
    if isinstance(e, MediaMissing):
        return _fail(404, "The file for this title is missing. Check that it is in its folder.", code="file_missing")
    if isinstance(e, MediaOutsideRoots):
        return _fail(409, "The file for this title is outside the folders Plexiac may read.", code="file_outside_roots")
    if isinstance(e, probe.NoVideo):
        return _fail(422, str(e), code="no_video")
    if isinstance(e, ValueError):
        return _fail(422, str(e))
    raise e


def _ctx(request: Request) -> MediaContext:
    return request.app.state.media


async def _db(request: Request, fn: Callable[[sqlite3.Connection], Any]) -> Any:
    """Run `fn(connection)` on a short-lived connection in a worker thread."""
    factory = request.app.state.con_factory

    def run() -> Any:
        con = factory()
        try:
            return fn(con)
        finally:
            con.close()
    return await asyncio.to_thread(run)


async def _watch(request: Request, task: asyncio.Task, cancel: asyncio.Event) -> None:
    while not task.done():
        if await request.is_disconnected():
            cancel.set()
            return
        await asyncio.sleep(0.1)    # shortcut: polling at 10 Hz; switch to a receive() listener if it ever shows


async def _serve(request: Request, work: Callable[[asyncio.Event], Awaitable[Response]]) -> Response:
    """Run `work(cancel)`; a client that goes away sets `cancel`, which stops the FFmpeg processes it started."""
    if getattr(request.app.state, "media_closing", False):      # the stop has begun cancelling: no new render may start
        return _fail(503, "Plexiac is shutting down. Try again in a moment.",
                     {"Retry-After": RETRY_AFTER_S, "Connection": "close"})
    cancel = asyncio.Event()
    task = asyncio.ensure_future(work(cancel))
    running: set = request.app.state.media_tasks
    running.add(task)
    task.add_done_callback(running.discard)
    watcher = asyncio.create_task(_watch(request, task, cancel))
    try:
        return await task
    except Exception as e:
        return _translate(e)
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher


class PinnedFileResponse(FileResponse):
    """A file response that holds cache pins until the file has been sent (or the client has gone)."""

    def __init__(self, *args: Any, hold: Pins, **kw: Any):
        super().__init__(*args, **kw)
        self._hold = hold

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._hold.release()


def _approx(headers: dict[str, str], approximate: bool) -> dict[str, str]:
    if approximate:
        headers[HEADER_APPROX] = "1"
    return headers


async def _note_missing(response: Response, boxes: list[BoxIn], style: StyleIn) -> Response:
    """Name the caption characters no font can draw, so the editor can say so instead of showing empty boxes."""
    gone = await asyncio.to_thread(missing, "\n".join(b.text for b in boxes), _style(style))
    if gone:
        response.headers[HEADER_MISSING] = quote(gone, safe="")
    return response


# --- stills and previews ----------------------------------------------------------------------------------------

@router.get("/api/frame")
async def frame(request: Request, item: int = Query(ge=1, le=MAX_INT), t: int = Query(ge=0, le=MAX_INT),
                h: int | None = Query(None, ge=H_MIN, le=H_MAX), accurate: bool = True) -> Response:
    async def work(cancel: asyncio.Event) -> Response:
        ctx = _ctx(request)
        hold = ctx.cache.holder()
        try:
            return await _frame_response(request, await frames.still(ctx, item, t, height=h, accurate=accurate,
                                                                     cancel=cancel, hold=hold))
        finally:
            hold.release()
    return await _serve(request, work)


async def _frame_response(request: Request, result: frames.FrameResult) -> Response:
    etag = '"' + result.path.name.split(".")[0] + '"'
    headers = _approx({"ETag": etag, "Cache-Control": "private, max-age=86400"}, result.approximate_colour)
    wanted = [v.strip().removeprefix("W/") for v in request.headers.get("if-none-match", "").split(",")]
    if etag in wanted or "*" in wanted:
        return Response(status_code=304, headers=headers)
    return Response(await asyncio.to_thread(result.path.read_bytes), media_type=JPEG, headers=headers)


@router.get("/api/strip")
async def strip_preview(request: Request, item: int = Query(ge=1, le=MAX_INT), t: int = Query(ge=0, le=MAX_INT),
                        span: int = Query(20000, ge=1000, le=120000), count: int = Query(9, ge=1, le=24),
                        h: int = Query(STRIP_PREVIEW_HEIGHT, ge=H_MIN, le=H_MAX)) -> Response:
    """Only the timestamps are computed here; the browser loads each frame from /api/frame."""
    async def work(cancel: asyncio.Event) -> Response:
        facts = await probe.facts(_ctx(request), item)
        times = frames.strip_times(facts, t, span, count)
        return JSONResponse([{"t": ms, "url": f"/api/frame?item={item}&t={ms}&h={h}&accurate=false"}
                             for ms in times])
    return await _serve(request, work)


# --- captioned renders ------------------------------------------------------------------------------------------

async def _meme(ctx: MediaContext, body: MemeIn, cancel: asyncio.Event) -> tuple[bytes, bool]:
    hold = ctx.cache.holder()
    try:
        result = await frames.still(ctx, body.item, body.t, height=body.height, wait_for_crop=True,
                                   cancel=cancel, hold=hold)
        async with ctx.gates.decode.enter():
            data = await asyncio.to_thread(compose_still, result.path, _boxes(body.boxes), _style(body.style))
        return data, result.approximate_colour
    finally:
        hold.release()


async def _strip(ctx: MediaContext, body: StripIn, cancel: asyncio.Event) -> tuple[bytes, bool]:
    hold = ctx.cache.holder()
    try:
        results = await together(frames.still(ctx, p.item, p.t, wait_for_crop=True, cancel=cancel, hold=hold)
                                 for p in body.panels)
        panels = [(r.path, _boxes(p.boxes)) for r, p in zip(results, body.panels, strict=True)]
        async with ctx.gates.decode.enter():
            data = await asyncio.to_thread(compose_strip, panels, _style(body.style), width=body.width)
        return data, any(r.approximate_colour for r in results)
    finally:
        hold.release()


async def _clip(request: Request, body: ClipIn, cancel: asyncio.Event, hold: Pins,
                offset_ms: int | None = None) -> clips.ClipResult:
    """`offset_ms` is the subtitle timing a save has already recorded; None reads the title's own."""
    if body.end <= body.start:
        raise ValueError("The end must come after the start.")
    if body.sound and body.format != "mp4":
        raise ValueError("Sound works only with MP4.")
    cap = (await _db(request, lambda con: knobs.get(con, "clip_max_s")))[body.format]
    if body.end - body.start > cap * 1000:
        raise ValueError(f"Use {cap} seconds or less.")
    lines: list[TimedCaption] = []
    if body.follow:      # the server reads the lines itself: the offset is applied in one place, and no text comes from the browser
        cues = await _db(request, lambda con: timing.cues_between(con, body.item, body.start, body.end, offset_ms))
        lines = _timed_lines(cues, body.start, body.end, body.boxes[0] if body.boxes else None)
    return await clips.render_clip(_ctx(request), body.item, body.start, body.end, fmt=body.format,
                                   preset=body.preset, boxes=[] if body.follow else _boxes(body.boxes),
                                   style=_style(body.style), cancel=cancel, hold=hold, sound=body.sound, lines=lines)


def _item_label(con: sqlite3.Connection, item_id: int | None) -> str | None:
    row = con.execute("SELECT title, show_title, season, episode FROM item WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        return None
    if row["show_title"] and row["season"] is not None and row["episode"] is not None:
        return f"{row['show_title']} S{row['season']:02d}E{row['episode']:02d} {row['title']}"
    return row["title"]


def _clean_name(text: str, limit: int = 120) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[^\w .\-]", "", text).strip(" .")
    return re.sub(r"\s+", " ", text)[:limit].strip(" .") or "clip"


def _disposition(name: str, download: bool = False) -> str:
    """`inline` shows the file in the page; `attachment` (the Save button, `?download=1`) makes the browser save it."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode() or "clip"
    ascii_name = re.sub(r'[^\w .\-]', "", ascii_name) or "clip"
    kind = "attachment" if download else "inline"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"


def _stamp(ms: int) -> str:
    seconds = ms // 1000
    return f"{seconds // 3600}h{seconds // 60 % 60:02d}m{seconds % 60:02d}s" if seconds >= 3600 \
        else f"{seconds // 60:02d}m{seconds % 60:02d}s"


def _image(data: bytes, approximate: bool, name: str, download: bool) -> Response:
    headers = _approx({"Cache-Control": "private, no-store"}, approximate)
    headers["Content-Disposition"] = _disposition(f"{_clean_name(name)}.jpg", download)
    return Response(data, media_type=JPEG, headers=headers)


@router.post("/api/meme")
async def meme(request: Request, body: MemeIn, download: bool = False) -> Response:
    async def work(cancel: asyncio.Event) -> Response:
        data, approximate = await _meme(_ctx(request), body, cancel)
        label = await _db(request, lambda con: _item_label(con, body.item))
        return await _note_missing(_image(data, approximate, f"{label or 'meme'} {_stamp(body.t)}", download),
                                   body.boxes, body.style)
    return await _serve(request, work)


@router.post("/api/strip")
async def strip_image(request: Request, body: StripIn, download: bool = False) -> Response:
    async def work(cancel: asyncio.Event) -> Response:
        data, approximate = await _strip(_ctx(request), body, cancel)
        first = body.panels[0]
        label = await _db(request, lambda con: _item_label(con, first.item))
        return await _note_missing(_image(data, approximate, f"{label or 'strip'} strip {_stamp(first.t)}", download),
                                   [b for p in body.panels for b in p.boxes], body.style)
    return await _serve(request, work)


def _clip_response(result: clips.ClipResult, fmt: str, label: str | None, start: int, download: bool,
                   hold: Pins) -> Response:
    headers = {"Content-Disposition": _disposition(f"{_clean_name(f'{label or 'clip'} {_stamp(start)}')}.{fmt}",
                                                   download),
               "X-Plexiac-Attempts": str(result.attempts),
               "X-Plexiac-Over-Budget": "1" if result.over_budget else "0",
               "Cache-Control": "private, no-store"}
    _approx(headers, result.approximate_colour)
    return PinnedFileResponse(result.path, media_type=CLIP_TYPES[fmt], headers=headers, hold=hold)


@router.post("/api/clip")
async def clip(request: Request, body: ClipIn, download: bool = False) -> Response:
    async def work(cancel: asyncio.Event) -> Response:
        hold = _ctx(request).cache.holder()
        try:
            result = await _clip(request, body, cancel, hold)
            label = await _db(request, lambda con: _item_label(con, body.item))
            return await _note_missing(_clip_response(result, body.format, label, body.start, download, hold),
                                       body.boxes, body.style)    # the response releases the pins
        except BaseException:
            hold.release()
            raise
    return await _serve(request, work)


# --- the saved gallery ------------------------------------------------------------------------------------------

def _entry(row: dict) -> dict:
    return {"id": row["id"], "kind": row["kind"], "item": row["item_id"], "title": row["title"],
            "params": row["params"], "mime": row["mime"], "bytes": row["bytes"], "created_at": row["created_at"],
            "file_url": f"/api/saved/{row['id']}/file",
            "thumb_url": f"/api/saved/{row['id']}/thumb" if row["thumb_path"] else None}


@router.get("/api/saved")
async def saved_list(request: Request, limit: int = Query(60, ge=1, le=200),
                     before: int | None = Query(None, ge=1, le=MAX_INT)) -> Response:
    rows = await _db(request, lambda con: history.listing(con, limit=limit, before_id=before))
    return JSONResponse({"items": [_entry(r) for r in rows],
                         "next_before": rows[-1]["id"] if len(rows) == limit else None})


def _save(con: sqlite3.Connection, cfg: Any, **kw: Any) -> dict:
    saved_id = history.save(con, cfg, **kw)
    entry, _ = history.get(con, cfg, saved_id)
    return _entry(entry)


def _check_image(data: bytes | Path, mime: str) -> None:
    """Refuse a file that is not a readable image of a sane size; reads the header, decodes nothing."""
    if not mime.startswith("image/"):
        return
    try:
        with open_image_safely(data) as img:
            img.verify()
    except ImageTooLarge as e:
        raise ValueError("The uploaded picture is too large to process.") from e
    except Exception as e:
        raise ValueError("The uploaded file is not a readable image.") from e


class _UploadTooLarge(MultiPartException):
    """The body went past the limit while being read."""


class _UploadStalled(MultiPartException):
    """No chunk arrived for `UPLOAD_IDLE_S` seconds."""


class _UploadTooSlow(MultiPartException):
    """The body averaged less than `UPLOAD_MIN_RATE` once `UPLOAD_GRACE_S` had passed, or took longer than `UPLOAD_MAX_S`."""


_clock = time.monotonic        # a name of its own so a test can run minutes of upload in no time


def _bounded(stream: Any, limit: int) -> Any:
    """The request body with a running byte count; reading stops with `_UploadTooLarge` past `limit`."""
    async def chunks() -> Any:
        seen = 0
        source = aiter(stream)
        started = _clock()
        while True:
            try:
                chunk = await asyncio.wait_for(anext(source), UPLOAD_IDLE_S)
            except StopAsyncIteration:
                return
            except TimeoutError:
                raise _UploadStalled("The upload stalled.") from None
            seen += len(chunk)
            if seen > limit:
                raise _UploadTooLarge("The file is larger than 64 MB.")
            elapsed = _clock() - started
            if elapsed > UPLOAD_MAX_S or (elapsed > UPLOAD_GRACE_S and seen / elapsed < UPLOAD_MIN_RATE):
                raise _UploadTooSlow("The upload is too slow.")
            yield chunk
    return chunks()


def _declared_length(request: Request) -> int | None:
    """The Content-Length header as a number, None when absent; ValueError when it is not a plain number."""
    raw = request.headers.get("content-length")
    if raw is None:
        return None
    if not raw.strip().isascii() or not raw.strip().isdecimal():
        raise ValueError(raw)
    return int(raw)


async def _read_upload(request: Request) -> FormData | Response:
    """Parse the multipart body from a bounded stream: one file, a few small fields, at most 64 MB of file."""
    try:
        declared = _declared_length(request)
    except ValueError:
        return _fail(400, "The Content-Length header is not valid.")
    if declared is not None and declared > UPLOAD_LIMIT + UPLOAD_OVERHEAD:
        return _fail(413, "The file is larger than 64 MB.")
    parser = MultiPartParser(request.headers, _bounded(request.stream(), UPLOAD_LIMIT + UPLOAD_OVERHEAD),
                             max_files=1, max_fields=UPLOAD_MAX_FIELDS, max_part_size=1_000_000)
    try:
        return await parser.parse()
    except _UploadTooLarge:
        return _fail(413, "The file is larger than 64 MB.")
    except _UploadStalled:
        return _fail(408, "The upload stalled and was dropped.")
    except _UploadTooSlow:
        return _fail(408, "The upload is too slow (under 16 kB/s) and was dropped.")
    except MultiPartException as e:
        return _fail(422, f"The upload is not valid: {str(e.message).rstrip('.')}.")


async def _save_upload(request: Request) -> Response:
    try:
        async with _ctx(request).gates.upload.enter():
            return await _save_upload_gated(request)
    except Busy as e:
        return _translate(e)


def _spool_to_file(upload: Any, target: Path) -> int:
    """Copy the uploaded file (already spooled by the parser, on disk past 1 MB) to `target` in chunks."""
    size = 0
    upload.file.seek(0)
    with target.open("wb") as out:
        while chunk := upload.file.read(UPLOAD_CHUNK):
            size += len(chunk)
            if size > UPLOAD_LIMIT:
                break
            out.write(chunk)
    return size


async def _save_upload_gated(request: Request) -> Response:
    form = await _read_upload(request)
    if isinstance(form, Response):
        return form
    try:
        upload = form.get("file")
        if upload is None or isinstance(upload, str):
            return _fail(422, "The value for 'file' is not valid: a file is required.")
        kind, title = form.get("kind"), str(form.get("title") or "").strip()
        if kind not in ("meme", "strip", "clip"):
            return _fail(422, "The value for 'kind' is not valid: use meme, strip or clip.")
        if len(title) > 200:
            return _fail(422, "The value for 'title' is not valid: at most 200 characters.")
        raw_params = str(form.get("params") or "{}")
        if len(raw_params) > MAX_PARAMS_CHARS:
            return _fail(422, f"The value for 'params' is not valid: at most {MAX_PARAMS_CHARS} characters.")
        try:
            params = json.loads(raw_params)
        except (ValueError, RecursionError):
            return _fail(422, "The value for 'params' is not valid: it must be JSON.")
        problem = saved_params_problem(params)
        if problem:
            return _fail(422, f"The value for 'params' is not valid: {problem}")
        item = whole_or_none(form.get("item")) if form.get("item") else None
        if form.get("item") and (item is None or item < 1):
            return _fail(422, "The value for 'item' is not valid.")
        mime = (upload.content_type or "").split(";")[0].strip().lower()
        if mime not in history.EXTENSIONS:
            return _fail(415, "That file type cannot be saved.")
        if upload.size is not None and upload.size > UPLOAD_LIMIT:
            return _fail(413, "The file is larger than 64 MB.")
        cfg = request.app.state.media.cfg
        cfg.saved_dir.mkdir(parents=True, exist_ok=True)
        pending = cfg.saved_dir / f".pending-upload-{uuid.uuid4().hex}"      # removed at start-up if a crash leaves it
        try:
            if await asyncio.to_thread(_spool_to_file, upload, pending) > UPLOAD_LIMIT:
                return _fail(413, "The file is larger than 64 MB.")
            async with _ctx(request).gates.decode.enter():
                try:
                    await asyncio.to_thread(_check_image, pending, mime)
                except ValueError as e:
                    return _fail(422, str(e))
                return await _store_upload(request, cfg, pending, mime, kind, title, params, item)
        finally:
            pending.unlink(missing_ok=True)
    finally:
        await form.close()


async def _store_upload(request: Request, cfg: Any, data: Path, mime: str, kind: Any, title: str, params: dict,
                        item: int | None) -> Response:
    def work(con: sqlite3.Connection) -> dict | None:
        if item is not None and _item_label(con, item) is None:
            return None
        label = title or (_item_label(con, item) if item else None) or "Saved item"
        return _save(con, cfg, kind=kind, title=label, item_id=item, params=params, data=data, mime=mime)
    try:
        entry = await _db(request, work)
    except ValueError as e:                 # a file larger than the whole saved limit
        return _fail(422, str(e))
    _flush_links_later(request)                   # a save that made room left objects on the deletion list
    if entry is None:
        return _fail(404, "That title is gone. Search again.", code="title_gone")
    return JSONResponse(entry, status_code=201)


async def _save_render(request: Request, raw: dict) -> Response:
    source = raw.pop("from", None)
    models = {"meme": MemeIn, "strip": StripIn, "clip": ClipIn}
    if source not in models:
        return _fail(422, "The value for 'from' is not valid: use meme, strip or clip.")
    title = raw.pop("title", None)
    try:
        body = models[source].model_validate(raw)
    except ValidationError as e:
        return _fail(422, _describe(list(e.errors())))
    if title is not None and (not isinstance(title, str) or len(title) > 200):
        return _fail(422, "The value for 'title' is not valid: at most 200 characters.")
    cfg = _ctx(request).cfg
    params = body.model_dump()
    if params.get("follow") is False:
        del params["follow"]          # the saved key of a clip made before the field existed, so those rows still match
    first_item = body.panels[0].item if isinstance(body, StripIn) else body.item
    if params.get("follow"):          # the lines move with the subtitle timing, so it is part of which piece this is
        shift = await _db(request, lambda con: timing.item_offset(con, first_item))
        if shift:
            params["offset_ms"] = shift
    changes = _ctx(request).picture_changes
    seen = changes.get(first_item, 0)          # a change of the picture from here on makes this render out of date
    same = await _db(request, lambda con: history.find_same(con, kind=source, item_id=first_item, params=params))
    if same is not None:                    # the same piece is already saved: answer with that entry, render nothing
        return JSONResponse(_entry(same), status_code=200)

    async def work(cancel: asyncio.Event) -> Response:
        thumb = None
        if isinstance(body, MemeIn):
            data, _ = await _meme(_ctx(request), body, cancel)
            mime, item = JPEG, body.item
        elif isinstance(body, StripIn):
            data, _ = await _strip(_ctx(request), body, cancel)
            mime, item = JPEG, body.panels[0].item
        else:
            hold = _ctx(request).cache.holder()      # the cached files stay put until they are copied
            try:
                result = await _clip(request, body, cancel, hold, params.get("offset_ms", 0))
                data, thumb, mime, item = result.path, result.poster, CLIP_TYPES[body.format], body.item
                return await store_entry(data, thumb, mime, item)
            finally:
                hold.release()
        return await store_entry(data, thumb, mime, item)

    async def store_entry(data: bytes | Path, thumb: bytes | Path | None, mime: str, item: int) -> Response:
        def store(con: sqlite3.Connection) -> dict:
            label = (title or "").strip() or _item_label(con, item) or "Saved item"
            return _save(con, cfg, kind=source, title=label, item_id=item, params=params, data=data, mime=mime,
                         thumb=thumb, reuse=True, outdated=lambda: changes.get(first_item, 0) != seen)
        async with _ctx(request).gates.decode.enter():          # the thumbnail is decoded here
            stored = await _db(request, store)
        _flush_links_later(request)               # a save that made room left objects on the deletion list
        return JSONResponse(stored, status_code=201)
    return await _serve(request, work)


@router.post("/api/saved")
async def saved_create(request: Request) -> Response:
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind == "multipart/form-data":
        return await _save_upload(request)
    if kind == "application/json":
        try:
            raw = await request.json()
        except ValueError:
            return _fail(422, "The request body is not valid JSON.")
        if not isinstance(raw, dict):
            return _fail(422, "The request body must be a JSON object.")
        return await _save_render(request, raw)
    return _fail(415, "Send multipart form data or JSON.")


@router.get("/api/saved/{saved_id}")
async def saved_get(request: Request, saved_id: Whole) -> Response:
    cfg = _ctx(request).cfg
    try:
        entry, _ = await _db(request, lambda con: history.get(con, cfg, saved_id))
    except KeyError:
        return _fail(404, "That is no longer in Saved.", code="saved_gone")
    return JSONResponse(_entry(entry))


@router.get("/api/saved/{saved_id}/file")
async def saved_file(request: Request, saved_id: Whole, download: bool = False) -> Response:
    cfg = _ctx(request).cfg
    try:
        entry, path = await _db(request, lambda con: history.get(con, cfg, saved_id))
    except KeyError:
        return _fail(404, "That is no longer in Saved.", code="saved_gone")
    if not path.is_file():
        return _fail(404, "The saved file is missing.", code="file_missing")
    headers = {"Content-Disposition": _disposition(f"{_clean_name(entry['title'])}{path.suffix}", download),
               "Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"}
    return FileResponse(path, media_type=entry["mime"], headers=headers)


@router.get("/api/saved/{saved_id}/thumb")
async def saved_thumb(request: Request, saved_id: Whole) -> Response:
    cfg = _ctx(request).cfg

    def find(con: sqlite3.Connection) -> Path | None:     # the file is looked for here, off the event loop
        path = history.thumb(con, cfg, saved_id)
        return path if path is not None and path.is_file() else None

    try:
        path = await _db(request, find)
    except KeyError:
        return _fail(404, "That is no longer in Saved.", code="saved_gone")
    if path is None:
        return _fail(404, "That Saved entry has no frame.")
    return FileResponse(path, media_type=JPEG, headers={"Cache-Control": "private, max-age=86400"})


def _link_task_done(request: Request, task: asyncio.Task) -> None:
    request.app.state.link_tasks.discard(task)
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:                          # the type only: a message can hold the file name or the bucket
        log.warning("links cleanup failed: %s", type(error).__name__)


async def _flush_links(request: Request) -> None:
    state = request.app.state
    transport = getattr(state, "links_transport", None)
    try:
        while True:
            state.link_flush_again = False
            try:
                await _db(request, lambda con: links.flush_deletes(con, transport=transport))
            except Exception as error:                 # the type only: a message can hold the file name or the bucket
                log.warning("links cleanup failed: %s", type(error).__name__)
            if not state.link_flush_again:
                return
    finally:
        state.link_flush_running = False


def _flush_links_later(request: Request) -> None:
    """Work through the deletion list after the answer is ready, so a bucket that does not answer never holds up a
    request. One flush runs at a time: a call made while one runs only sets a flag, and the running one goes round once
    more when it ends, so a stuck bucket holds one worker thread and not one per request. The task is kept in
    `app.state.link_tasks` (made at start-up) so shutdown can cancel it."""
    state = request.app.state
    if getattr(state, "media_closing", False) or getattr(state, "link_tasks", None) is None:
        return
    if getattr(state, "link_flush_running", False):
        state.link_flush_again = True
        return
    state.link_flush_running = True
    task = asyncio.create_task(_flush_links(request))
    state.link_tasks.add(task)
    task.add_done_callback(lambda t: _link_task_done(request, t))


@router.post("/api/saved/{saved_id}/link")
async def saved_link(request: Request, saved_id: Whole) -> Response:
    """The share link of a saved piece. The first call uploads the file to the owner's bucket; later calls answer the
    same address. Nothing is stored when the upload fails. 409 when links are not set up."""
    cfg = _ctx(request).cfg
    transport = getattr(request.app.state, "links_transport", None)      # a test's stand-in for the bucket
    try:
        address = await _db(request, lambda con: history.link(con, cfg, saved_id, transport=transport))
    except KeyError:
        return _fail(404, "That is no longer in Saved.", code="saved_gone")
    except links.LinksOff:
        return _fail(409, "Links are not turned on. Fill in the Links part of Settings, Web address.", code="links_off")
    except links.LinkFailed as e:
        return _fail(502, str(e))
    _flush_links_later(request)                   # a replaced link leaves its old object on the list
    return JSONResponse({"url": address})


@router.delete("/api/saved/{saved_id}")
async def saved_delete(request: Request, saved_id: Whole) -> Response:
    cfg = _ctx(request).cfg
    transport = getattr(request.app.state, "links_transport", None)
    if not await _db(request, lambda con: history.delete(con, cfg, saved_id, transport=transport, flush=False)):
        return _fail(404, "That is no longer in Saved.", code="saved_gone")
    _flush_links_later(request)               # the bucket is asked after the answer is ready
    return Response(status_code=204)


# --- cache and limits -------------------------------------------------------------------------------------------

@router.get("/api/cache")
async def cache_info(request: Request) -> Response:
    ctx = _ctx(request)
    usage, entries, saved = await asyncio.gather(asyncio.to_thread(ctx.cache.usage), asyncio.to_thread(ctx.cache.entries),
                                                 _db(request, history.usage))
    return JSONResponse({"usage": usage, "entries": entries, "runner": ctx.runner.stats(), "crops": ctx.crops.stats(),
                         "saved": saved})


@router.post("/api/cache/clear")
async def cache_clear(request: Request) -> Response:
    removed = await asyncio.to_thread(_ctx(request).cache.clear)
    return JSONResponse({"removed": removed})


@router.get("/api/items/{item_id}/media")
async def item_media(request: Request, item_id: Whole) -> Response:
    """The few facts about the video file a page needs to step by exact frames."""
    async def work(cancel: asyncio.Event) -> Response:
        f = await probe.facts(_ctx(request), item_id)
        return JSONResponse({"item_id": item_id, "fps": round(f.fps, 3), "frame_ms": round(1000 / f.fps, 3),
                             "duration_ms": f.duration_ms})
    return await _serve(request, work)


@router.get("/api/items/{item_id}/crop")
async def item_crop(request: Request, item_id: Whole) -> Response:
    """Whether black bars were cropped from this title; starts no detection."""
    async def work(cancel: asyncio.Event) -> Response:
        return JSONResponse(await probe.crop_state(_ctx(request), item_id))
    return await _serve(request, work)


@router.put("/api/items/{item_id}/crop")
async def item_crop_set(request: Request, item_id: Whole, body: CropIn) -> Response:
    """The person's answer for this file version: never crop it, or detect again."""
    changes = _ctx(request).picture_changes

    async def outdate() -> None:
        changes[item_id] = changes.get(item_id, 0) + 1              # first the count, then the rows: see _save_render
        await _db(request, lambda con: history.supersede(con, item_id))

    async def work(cancel: asyncio.Event) -> Response:
        await outdate()
        try:
            return JSONResponse(await probe.set_crop(_ctx(request), item_id, body.mode))
        finally:
            await outdate()           # what was saved while the answer was changing may hold either picture
    return await _serve(request, work)


@router.get("/api/media/limits")
async def media_limits(request: Request) -> Response:
    ctx = _ctx(request)
    values = await _db(request, lambda con: (knobs.get(con, "clip_max_s"), knobs.get(con, "still_height"),
                                             history.usage(con)))
    return JSONResponse({
        "presets": [{"name": p.name, "budget_bytes": p.budget_bytes, "width": p.width, "fps": p.fps}
                    for p in clips.PRESETS.values()],
        "clip_max_s": values[0],
        "still_height": values[1],
        "saved": values[2],
        "frame_height": {"min": H_MIN, "max": H_MAX},
        "max_boxes": MAX_BOXES,
        "max_text": MAX_TEXT,
        "strip_panels": {"min": 2, "max": 4},
        "upload_limit_bytes": UPLOAD_LIMIT,
        "runner": {"workers": ctx.runner.workers, "queue_limit": ctx.runner.queue_limit},
        "dv5_placebo": ctx.dv5_placebo,
    })
