"""Decide how fast the crawler reads, from who is watching Plex and how busy the machine is.

Reading never stops for load: there are three levels, `full`, `slowed` and `slowest`, and `slowest` still reads one
file at a time at a low read rate. `PACES` is the one table of numbers; the owner picks a row with one setting.
`decide` and `Smoother` are pure; `read_pressure` is the one small read of the Linux pressure file.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Action = Literal["full", "slowed", "slowest"]
Why = Literal["", "plex", "machine", "blind"]
ORDER: dict[str, int] = {"full": 0, "slowed": 1, "slowest": 2}
STEP_UP_POLLS = 3            # a step toward faster reading needs this many polls in a row that all ask for it
PRESSURE_FILE = Path("/proc/pressure/cpu")
PACE_NAMES = ("gentle", "normal", "fast")
DEFAULT_PACE = "normal"


@dataclass(frozen=True)
class Pace:
    """One row of the table. Streams and load are the points at which reading drops a level; a transcode counts as
    `transcode` (slowed or slowest). `files` and `readrate` are per level: full, slowed, slowest. A read rate is a
    multiple of real time; None reads as fast as the disk allows."""
    slow_streams: int
    slowest_streams: int
    transcode: Literal["slowed", "slowest"]
    slow_load: float
    slowest_load: float
    files: tuple[int, int, int]
    readrate: tuple[float | None, float | None, float | None]


PACES: dict[str, Pace] = {
    "gentle": Pace(1, 2, "slowest", 50, 70, (1, 1, 1), (None, 8, 2)),
    "normal": Pace(1, 3, "slowest", 70, 85, (2, 1, 1), (None, 16, 4)),
    "fast":   Pace(3, 5, "slowed", 85, 95, (4, 2, 1), (None, 32, 8)),
}


@dataclass(frozen=True)
class Decision:
    """How the crawler may read now. `api` (the small downloads) is always true: only the owner stops them."""
    action: Action
    why: Why
    files: int
    readrate: float | None
    api: bool = True

    @classmethod
    def of(cls, pace: str, action: Action, why: Why = "") -> Decision:
        row, i = PACES.get(pace, PACES[DEFAULT_PACE]), ORDER[action]
        return cls(action, why if action != "full" else "", row.files[i], row.readrate[i])


def decide(sessions: list[dict], load: float | None, pace: str, *, blind: bool = False) -> Decision:
    """Sessions are `PlexClient.sessions()` dicts: `state` (playing, paused, buffering) and `transcode`. Paused
    sessions do not load the server and are ignored. `load` is the machine's processor use in percent, or None when
    it cannot be read; then only streams count. `blind` means Plex's sessions could not be read: reading is slowed,
    since nobody can say who is watching. The result is never a stop."""
    row = PACES.get(pace, PACES[DEFAULT_PACE])
    active = [x for x in sessions if x.get("state") != "paused"]
    n = len(active)
    transcoding = any(x.get("transcode") for x in active)
    slowest_by_streams = n >= row.slowest_streams or (transcoding and row.transcode == "slowest")
    slowed_by_streams = n >= row.slow_streams or transcoding
    slowest_by_load = load is not None and load >= row.slowest_load
    slowed_by_load = load is not None and load >= row.slow_load
    if slowest_by_streams:
        return Decision.of(pace, "slowest", "plex")
    if slowest_by_load:
        return Decision.of(pace, "slowest", "machine")
    if slowed_by_streams:
        return Decision.of(pace, "slowed", "plex")
    if slowed_by_load:
        return Decision.of(pace, "slowed", "machine")
    if blind:
        return Decision.of(pace, "slowed", "blind")
    return Decision.of(pace, "full")


class Smoother:
    """No flapping: a step toward slower reading applies at once; a step toward faster needs STEP_UP_POLLS polls in a
    row that all ask for a faster level, and then goes only as far as the slowest of those polls asked."""

    def __init__(self) -> None:
        self.action: Action = "full"
        self.why: Why = ""
        self._streak = 0
        self._target: Decision | None = None

    def settle(self, asked: Decision) -> tuple[Action, Why]:
        if ORDER[asked.action] >= ORDER[self.action]:
            self.action, self.why, self._streak, self._target = asked.action, asked.why, 0, None
            return self.action, self.why
        self._streak += 1
        if self._target is None or ORDER[asked.action] > ORDER[self._target.action]:
            self._target = asked
        if self._streak >= STEP_UP_POLLS:
            self.action, self.why, self._streak, self._target = self._target.action, self._target.why, 0, None
        return self.action, self.why


def read_pressure(path: Path = PRESSURE_FILE) -> float | None:
    """The 'some avg10' figure of the Linux pressure file, read as a percentage; None when it cannot be read."""
    try:
        for line in path.read_text().splitlines():
            if line.startswith("some "):
                for part in line.split()[1:]:
                    key, _, value = part.partition("=")
                    if key == "avg10":
                        return float(value)
    except (OSError, ValueError):
        pass
    return None
