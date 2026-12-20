"""Decide how hard the crawler may work, from who is watching Plex right now. Pure functions, no I/O."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from typing import Any, Literal


@dataclass(frozen=True)
class ThrottleSettings:
    slow_at_streams: int = 1
    pause_at_streams: int = 3
    pause_on_transcode: bool = True
    quiet_hours: tuple[str, ...] = ()

    @classmethod
    def from_settings(cls, s: dict[str, Any]) -> ThrottleSettings:
        return cls(int(s["slow_at_streams"]), int(s["pause_at_streams"]), bool(s["pause_on_transcode"]),
                   tuple(s["quiet_hours"]))


@dataclass(frozen=True)
class Decision:
    """What the embedded lane may do (it reads whole files) and whether the api lane (small downloads) may run."""
    action: Literal["run", "slow", "pause"]
    reason: str
    api: bool = True


def parse_range(text: str) -> tuple[time, time]:
    """Parse "HH:MM-HH:MM". Raises ValueError with a plain message when it is not one."""
    try:
        start, end = text.split("-")
        return time.fromisoformat(start.strip()), time.fromisoformat(end.strip())
    except ValueError:
        raise ValueError(f"'{text}' is not a time range like 22:00-06:00.") from None


def in_quiet_hours(now: datetime, ranges: tuple[str, ...]) -> str | None:
    """The first range containing `now`, or None. A range whose end is before its start crosses midnight."""
    t = now.time()
    for text in ranges:
        start, end = parse_range(text)
        inside = start <= t < end if start <= end else (t >= start or t < end)
        if inside:
            return text
    return None


def _streams(n: int) -> str:
    return "1 stream is" if n == 1 else f"{n} streams are"


def decide(sessions: list[dict], now: datetime, s: ThrottleSettings) -> Decision:
    """Sessions are Plex playback sessions: `state` (playing, paused, buffering) and `video_decision`
    (directplay, copy, transcode). Paused sessions do not load the server, so they are ignored."""
    active = [x for x in sessions if x.get("state") != "paused"]
    n = len(active)
    if s.pause_on_transcode and any(x.get("video_decision") == "transcode" for x in active):
        return Decision("pause", "Plex is transcoding a video, so indexing is paused.", api=False)
    if n >= s.pause_at_streams:
        return Decision("pause", f"{_streams(n)} playing, so indexing is paused.", api=False)
    quiet = in_quiet_hours(now, s.quiet_hours)
    if quiet:
        return Decision("pause", f"Quiet hours ({quiet}) are on, so only small downloads run.")
    if n >= s.slow_at_streams:
        return Decision("slow", f"{_streams(n)} playing, so file reading is slowed.")
    return Decision("run", "Nobody is watching, so indexing runs at full speed.")
