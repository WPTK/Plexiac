"""Hand-written Plex JSON, in the shape the server returns, and a fake server built on httpx.MockTransport."""
from __future__ import annotations

import httpx

TOKEN = "secret-token-123"
CLIENT_ID = "test-client-id"


def stream(kind: int, **kw) -> dict:
    return {"streamType": kind, **kw}


def aud(index: int, lang: str | None = "eng", **kw) -> dict:
    """One audio stream, English unless told otherwise."""
    return stream(2, codec="aac", index=index, **({"languageCode": lang} if lang else {}), **kw)


def media(*, res: str = "1080", size: int = 1000, file: str = "/data/Films/A Film (2001)/a.mkv",
          hdr: str | None = None, subs: tuple[dict, ...] = (), audio: tuple[dict, ...] | None = None) -> dict:
    video = stream(1, codec="h264", scanType="progressive")
    if hdr == "hdr":
        video["colorTrc"] = "smpte2084"
    elif hdr == "hlg":
        video["colorTrc"] = "arib-std-b67"
    elif hdr == "dv":
        video["DOVIPresent"] = True
        video["DOVIProfile"] = 5
    return {"videoResolution": res, "container": "mkv", "videoCodec": "h264", "width": 1920, "height": 1080,
            "Part": [{"file": file, "size": size, "Stream": [video, *(audio if audio is not None else (aud(1, "eng"),)), *subs]}]}


def sub(stream_id: int, *, key: str | None = None, index: int | None = None, codec: str = "srt", lang: str = "eng",
        **kw) -> dict:
    s = {"id": stream_id, "streamType": 3, "codec": codec, "languageCode": lang, **kw}
    if key:
        s["key"] = key
    if index is not None:
        s["index"] = index
    return s


def movie(key: int, title: str = "A Film", medias: list[dict] | None = None, **kw) -> dict:
    return {"ratingKey": str(key), "type": "movie", "title": title, "year": 2001, "duration": 6000000,
            "addedAt": 1700000000, "updatedAt": 1700000100, "studio": "Example Pictures",
            "Genre": [{"tag": "Drama"}], "Role": [{"tag": "Ann Actor"}], "Director": [{"tag": "Dee Director"}],
            "Collection": [{"tag": "Example Collection"}], "Media": medias if medias is not None else [media()], **kw}


def show(key: int, title: str = "Example Show") -> dict:
    return {"ratingKey": str(key), "type": "show", "title": title, "year": 1999, "studio": "Example Network",
            "Genre": [{"tag": "Comedy"}], "Role": [{"tag": "Show Star"}, {"tag": "Ann Actor"}],
            "Collection": [{"tag": "Sitcoms"}]}


def episode(key: int, show_key: int = 10, **kw) -> dict:
    return {"ratingKey": str(key), "type": "episode", "title": f"Episode {key}", "grandparentRatingKey": str(show_key),
            "grandparentTitle": "Example Show", "parentIndex": 2, "index": 3, "originallyAvailableAt": "2000-05-06",
            "duration": 1300000, "Genre": [{"tag": "Satire"}], "Role": [{"tag": "Guest Star"}, {"tag": "Show Star"}],
            "Media": [media(file="/data/Shows/Example Show/s02e03.mkv")], **kw}


class FakePlex:
    """Routes by path and records every request, so tests can check headers and paging."""

    def __init__(self, routes: dict[str, object]):
        self.routes = routes        # path -> JSON body, or a callable(request) -> httpx.Response
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get(request.url.path)
        if route is None:
            return httpx.Response(404)
        if callable(route):
            return route(request)
        return httpx.Response(200, json=route)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def container(metadata: list[dict], total: int | None = None, **extra) -> dict:
    return {"MediaContainer": {"size": len(metadata), "totalSize": total if total is not None else len(metadata),
                               "Metadata": metadata, **extra}}


def paged(metadata: list[dict]):
    """A route that honours X-Plex-Container-Start and -Size, like Plex does."""
    def route(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["X-Plex-Container-Start"])
        size = int(request.url.params["X-Plex-Container-Size"])
        return httpx.Response(200, json=container(metadata[start:start + size], total=len(metadata)))
    return route
