"""Async client for the Plex HTTP API. Reads only; Plex's database file is never touched.

The token travels in a header and never appears in a URL, a log line or an exception message.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx

from plexiac.models import PlexItem, SubtitleTrack
from plexiac.subtitles.select import english_audio_index

PRODUCT = "Plexiac"
MAX_CAST = 20                      # "main cast": the first people Plex lists
HDR_TRANSFER = frozenset({"smpte2084", "arib-std-b67"})
CAPTION_CODECS = frozenset({"eia_608", "eia_708", "cc_dec"})   # closed captions riding in the video
TIMEOUT_S = 30.0


class PlexError(RuntimeError):
    """A Plex request failed. The message names the request path and the reason, never the token."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def base_headers(client_id: str, token: str | None = None) -> dict[str, str]:
    headers = {"Accept": "application/json", "X-Plex-Client-Identifier": client_id, "X-Plex-Product": PRODUCT}
    if token:
        headers["X-Plex-Token"] = token
    return headers


async def request(http: httpx.AsyncClient, method: str, url: str, **kw: Any) -> httpx.Response:
    """Send a request, turning every failure into a PlexError that carries no headers and no query string."""
    path = httpx.URL(url).path
    try:
        resp = await http.request(method, url, **kw)
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        raise PlexError(f"{method} {path} failed with HTTP {e.response.status_code}", e.response.status_code) from None
    except httpx.HTTPError as e:
        raise PlexError(f"{method} {path} failed: {type(e).__name__}") from None
    return resp


async def request_json(http: httpx.AsyncClient, method: str, url: str, **kw: Any) -> Any:
    resp = await request(http, method, url, **kw)
    try:
        return resp.json() if resp.content else {}
    except ValueError:
        raise PlexError(f"{method} {httpx.URL(url).path} returned something that is not JSON") from None


def _tags(meta: dict, key: str) -> list[str]:
    return list(dict.fromkeys(e["tag"] for e in meta.get(key) or [] if e.get("tag")))


def _resolution(value: str | None) -> str | None:
    if not value:
        return None
    v = str(value).lower()
    if v.isdigit():
        return v + "p"
    return "SD" if v == "sd" else v.upper()


def _hdr(video: dict | None) -> str:
    if not video:
        return "SDR"
    if video.get("DOVIPresent"):
        return "Dolby Vision"
    return "HDR" if str(video.get("colorTrc", "")).lower() in HDR_TRANSFER else "SDR"


def _streams(media: dict) -> list[dict]:
    return [s for part in media.get("Part") or [] for s in part.get("Stream") or []]


def _video(media: dict) -> dict | None:
    return next((s for s in _streams(media) if s.get("streamType") == 1), None)


def _version_rank(media: dict) -> tuple[bool, bool, int]:
    """Lower is better: SDR before HDR, then 1080p, then the smallest file."""
    size = (media.get("Part") or [{}])[0].get("size") or 0
    return (_hdr(_video(media)) != "SDR", _resolution(media.get("videoResolution")) != "1080p", size)


DETAIL_BATCH = 100     # titles asked for in one request: about a second on a real server; 200 took three


def plain_path(path: str | None) -> str | None:
    r"""A path without the prefix Windows puts before a long one (`\\?\D:\...`, `\\?\UNC\server\share\...`). Plex
    reports it for files whose path passes 260 characters, and no folder mapping or library folder starts with it."""
    if path and path.startswith("\\\\?\\"):
        rest = path[4:]
        return "\\\\" + rest[4:] if rest[:4].upper() == "UNC\\" else rest
    return path


def _track(s: dict) -> SubtitleTrack:
    key, index = s.get("key"), s.get("index")
    return SubtitleTrack(
        stream_id=str(s.get("id")), codec=(s.get("codec") or "").lower(), language=s.get("languageCode") or None,
        title=s.get("title") or s.get("displayTitle") or None, forced=bool(s.get("forced")),
        hearing_impaired=bool(s.get("hearingImpaired")), key=key, index=index, external=bool(key) and index is None)


def parse_item(meta: dict, library_key: str, show: dict | None = None) -> PlexItem:
    """Build a PlexItem from one Metadata entry. `show` is the parent show's facts, inherited by an episode."""
    episode = meta.get("type") == "episode"
    show = show or {}
    medias = sorted(meta.get("Media") or [], key=_version_rank)
    media = medias[0] if medias else {}
    video = _video(media)
    subs = [s for s in _streams(media) if s.get("streamType") == 3]
    part = (media.get("Part") or [{}])[0]
    air = meta.get("originallyAvailableAt")
    year = meta.get("year") or (int(air[:4]) if air and air[:4].isdigit() else None)
    item = PlexItem(
        rating_key=str(meta["ratingKey"]), library_key=str(library_key), kind="episode" if episode else "movie",
        title=meta.get("title", ""), show_title=meta.get("grandparentTitle") if episode else None,
        season=meta.get("parentIndex") if episode else None, episode=meta.get("index") if episode else None,
        year=year, air_date=air, duration_ms=meta.get("duration") or media.get("duration") or 0,
        added_at=meta.get("addedAt"), updated_at=meta.get("updatedAt"), last_viewed_at=meta.get("lastViewedAt"),
        watched=bool(meta.get("viewCount")),
        genres=list(dict.fromkeys(show.get("genres", []) + _tags(meta, "Genre"))),
        actors=list(dict.fromkeys(show.get("actors", []) + _tags(meta, "Role")[:MAX_CAST])),
        directors=list(dict.fromkeys(show.get("directors", []) + _tags(meta, "Director"))),
        collections=list(dict.fromkeys(show.get("collections", []) + _tags(meta, "Collection"))),
        studio=meta.get("studio") or show.get("studio"), resolution=_resolution(media.get("videoResolution")),
        hdr=_hdr(video), file=plain_path(part.get("file")), file_size=part.get("size") or 0)  # pyright: ignore[reportArgumentType] - _hdr returns only these words
    v = video or {}
    facts = {"container": media.get("container"), "video_codec": media.get("videoCodec") or v.get("codec"),
             "scan_type": v.get("scanType"), "pixel_aspect": v.get("pixelAspectRatio"),
             "dovi_profile": v.get("DOVIProfile"), "width": media.get("width"), "height": media.get("height"),
             "file": item.file, "size": item.file_size}
    facts["audio_index"] = english_audio_index(_streams(media))       # the stream the speech reader would listen to
    item.media = {k: val for k, val in facts.items() if val is not None}
    item.subtitle_tracks = [_track(s) for s in subs if (s.get("codec") or "").lower() not in CAPTION_CODECS]
    item.has_closed_captions = bool(v.get("closedCaptions")) or any(
        (s.get("codec") or "").lower() in CAPTION_CODECS for s in subs)
    return item


def _show_facts(meta: dict) -> dict:
    return {"genres": _tags(meta, "Genre"), "actors": _tags(meta, "Role")[:MAX_CAST],
            "directors": _tags(meta, "Director"), "collections": _tags(meta, "Collection"),
            "studio": meta.get("studio"), "year": meta.get("year")}


def _has_streams(meta: dict) -> bool:
    return any("Stream" in part for media in meta.get("Media") or [] for part in media.get("Part") or [])


class PlexClient:
    def __init__(self, base_url: str, token: str, client_id: str, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), headers=base_headers(client_id, token),
                                       transport=transport, timeout=TIMEOUT_S)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> PlexClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _get(self, path: str, **params: Any) -> dict:
        data = await request_json(self._http, "GET", path, params=params)
        return data.get("MediaContainer", {})

    async def _paged(self, path: str, page_size: int, **params: Any) -> AsyncIterator[dict]:
        start = 0
        while True:
            box = await self._get(path, **params, **{"X-Plex-Container-Start": start, "X-Plex-Container-Size": page_size})
            page = box.get("Metadata") or []
            for meta in page:
                yield meta
            start += len(page)
            if not page or start >= box.get("totalSize", start):
                return

    async def identity(self) -> dict:
        box = await self._get("/")
        return {"machine_id": box.get("machineIdentifier"), "version": box.get("version"),
                "name": box.get("friendlyName")}

    async def libraries(self) -> list[dict]:
        box = await self._get("/library/sections")
        return [{"key": str(d["key"]), "title": d.get("title", ""), "kind": d["type"],
                 "locations": [loc["path"] for loc in d.get("Location") or []]}
                for d in box.get("Directory") or [] if d.get("type") in ("movie", "show")]

    async def shows(self, library_key: str) -> dict[str, dict]:
        """Facts an episode inherits, keyed by the show's rating key."""
        return {str(m["ratingKey"]): _show_facts(m)
                async for m in self._paged(f"/library/sections/{library_key}/all", 200, type=2)}

    async def items(self, library_key: str, kind: str, page_size: int = 500) -> AsyncIterator[PlexItem]:
        shows = await self.shows(library_key) if kind == "episode" else {}
        plex_type = 4 if kind == "episode" else 1
        full_shows: dict[str, dict] = {}
        batch: list[dict] = []

        async def finish() -> list[PlexItem]:
            """The batch as items. Some servers leave streams out of list responses: those titles, and the shows they
            belong to, are asked for by number, many at a time (one by one, a big library takes over an hour)."""
            full = await self._by_key([str(m["ratingKey"]) for m in batch if m.get("Media") and not _has_streams(m)])
            parents = {str(m["grandparentRatingKey"]) for m in full.values() if m.get("grandparentRatingKey")}
            found = await self._by_key(sorted(parents - full_shows.keys()))
            full_shows.update({key: _show_facts(m) for key, m in found.items()})
            out = []
            for m in batch:
                detail, parent = full.get(str(m["ratingKey"])), str(m.get("grandparentRatingKey"))
                out.append(parse_item(detail or m, library_key, (detail and full_shows.get(parent)) or shows.get(parent)))
            return out

        async for meta in self._paged(f"/library/sections/{library_key}/all", page_size, type=plex_type):
            batch.append(meta)
            if len(batch) == DETAIL_BATCH:
                for item in await finish():
                    yield item
                batch.clear()
        for item in await finish():
            yield item

    async def _by_key(self, keys: list[str]) -> dict[str, dict]:
        """Metadata entries by rating key; a title removed meanwhile is not in the answer."""
        if not keys:
            return {}
        try:
            box = await self._get(f"/library/metadata/{','.join(keys)}")
        except PlexError as e:
            if e.status == 404:       # none of them is there any more
                return {}
            raise
        return {str(m["ratingKey"]): m for m in box.get("Metadata") or []}

    async def item(self, rating_key: str) -> PlexItem | None:
        try:
            box = await self._get(f"/library/metadata/{rating_key}")
        except PlexError as e:
            if e.status == 404:
                return None
            raise
        metas = box.get("Metadata") or []
        if not metas:
            return None
        meta = metas[0]
        show = None
        if meta.get("type") == "episode" and meta.get("grandparentRatingKey"):
            parent = (await self._get(f"/library/metadata/{meta['grandparentRatingKey']}")).get("Metadata") or []
            show = _show_facts(parent[0]) if parent else None
        return parse_item(meta, str(meta.get("librarySectionID", box.get("librarySectionID", ""))), show)

    async def subtitle_bytes(self, stream_key: str) -> bytes:
        return (await request(self._http, "GET", stream_key, headers={"Accept": "*/*"})).content

    async def sessions(self) -> list[dict]:
        """Active playback: state, whether the server transcodes, and the video decision."""
        out = []
        for m in (await self._get("/status/sessions")).get("Metadata") or []:
            decision = (m.get("TranscodeSession") or {}).get("videoDecision") or "directplay"
            out.append({"rating_key": str(m.get("ratingKey")), "state": (m.get("Player") or {}).get("state"),
                        "transcode": decision == "transcode", "video_decision": decision})
        return out

    async def host_cpu(self) -> float | None:
        """Processor use of the machine Plex runs on, in percent: the mean of the last three samples of the server's
        own resource statistics. None when the server returns no samples."""
        return parse_host_cpu(await self._get("/statistics/resources", timespan=6))


def parse_host_cpu(box: dict) -> float | None:
    """`MediaContainer` of GET /statistics/resources: StatisticsResources is a list of samples, each with `at` (a
    time) and `hostCpuUtilization` (percent). Samples without a number are skipped."""
    samples = [m for m in box.get("StatisticsResources") or [] if isinstance(m.get("hostCpuUtilization"), int | float)]
    samples.sort(key=lambda m: m.get("at") or 0)
    last = [float(m["hostCpuUtilization"]) for m in samples[-3:]]
    return sum(last) / len(last) if last else None
