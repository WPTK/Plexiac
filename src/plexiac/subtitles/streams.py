"""What is really inside a video file, asked of the file itself.

The sync records which stream to read from what Plex says. Plex keeps the stream list of its last analysis, so after a
file is replaced under the same name the number can point at the audio, or at subtitles in another language."""
from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from plexiac.media.runner import ffprobe_argv, spawn_low_priority
from plexiac.models import SubtitleTrack
from plexiac.subtitles.extract import ExtractError
from plexiac.subtitles.langs import canonical
from plexiac.subtitles.select import choose_track

PROBE_LIMIT_S = 60.0
NOT_IN_FILE = "Plex lists a subtitle track that is not in the file. Ask Plex to analyse this title, then sync."


async def file_streams(path: Path) -> list[dict]:
    """ffprobe's streams of the file, or an empty list when it cannot tell (the read itself then reports the fault)."""
    binary = shutil.which("ffprobe")
    if binary is None:
        return []
    proc = await spawn_low_priority(*ffprobe_argv(binary, ["-show_streams", "-of", "json", "-i", str(path)]),
                                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                    stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), PROBE_LIMIT_S)
    except TimeoutError:
        return []
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
    try:
        return json.loads(out).get("streams") or []
    except ValueError:
        return []


def frame_rate(streams: list[dict]) -> float | None:
    """Pictures a second of the first video stream that is not a cover picture."""
    for s in streams:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            for key in ("avg_frame_rate", "r_frame_rate"):
                top, _, bottom = str(s.get(key) or "").partition("/")
                with contextlib.suppress(ValueError, ZeroDivisionError):
                    if rate := float(top) / float(bottom or 1):
                        return rate
    return None


def _language(stream: dict) -> str | None:
    code = (stream.get("tags") or {}).get("language")
    return None if code in (None, "", "und") else code


def _as_track(s: dict) -> SubtitleTrack:
    flags = s.get("disposition") or {}
    return SubtitleTrack(stream_id=str(s["index"]), codec=(s.get("codec_name") or "").lower(), language=_language(s),
                         title=(s.get("tags") or {}).get("title"), forced=bool(flags.get("forced")),
                         hearing_impaired=bool(flags.get("hearing_impaired")), key=None, index=s["index"], external=False)


def _plain(track: SubtitleTrack, prefer_sdh: bool, languages: Sequence[str]) -> bool:
    """Text of the programme itself: not pictures, forced lines or a commentary."""
    return choose_track([track], False, prefer_sdh, languages).state == "embedded"


def index_in_file(track: dict, streams: list[dict], languages: Sequence[str], prefer_sdh: bool) -> int:
    """The stream number to read: the recorded one when the file agrees that it is a subtitle track in that language,
    else the one the usual choice picks among the file's own tracks in the recorded language. Raises ExtractError when
    the file has no such track. With no streams to compare (the file could not be examined) the recorded one stands."""
    index = track["index"]
    if not streams:
        return index
    recorded = track.get("language")
    wanted = {canonical(recorded)} if recorded else {None, *languages}

    def fits(language: str | None) -> bool:
        return language is None or canonical(language) in wanted

    there = next((s for s in streams if s.get("index") == index), None)
    # a language tag this app does not know proves nothing: a real file has English lines under the tag "nqo"
    same = there is not None and there.get("codec_type") == "subtitle" and (
        fits(_language(there)) or canonical(_language(there)) is None)
    if there is not None and same and _plain(replace(_as_track(there), language=recorded), prefer_sdh, languages):
        return index
    tracks = [_as_track(s) for s in streams if s.get("codec_type") == "subtitle" and fits(_language(s))]
    choice = choose_track(tracks, False, prefer_sdh, languages)
    if choice.state != "embedded" or choice.track is None or choice.track.index is None:
        if same:           # forced or commentary by its own label, but the file has nothing better in the language
            return index
        raise ExtractError(NOT_IN_FILE)
    return choice.track.index
