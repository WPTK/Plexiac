"""Media settings read from storage: a bad stored value falls back, it never raises."""
from __future__ import annotations

import pytest

from plexiac import settings
from plexiac.media import knobs

BAD_VALUES = [None, ["x"], {"a": 1}, True, False, "x", "", 10**400, -(10**400), float("nan"), float("inf"),
              float("-inf"), -5, -1.5, [], {}, (1,)]
NAMES = sorted(set(settings.BOUNDS) | {"tonemap", "auto_crop", "clip_max_s"})


@pytest.mark.parametrize("name", NAMES)
def test_clamp_never_raises_and_stays_in_bounds(name: str) -> None:
    for value in BAD_VALUES:
        out = knobs.clamp(name, value)
        if name in settings.BOUNDS:
            low, high = settings.BOUNDS[name]
            assert low <= out <= high
        elif name == "clip_max_s":
            low, high = settings.CLIP_MAX_S
            assert set(out) == set(settings.CLIP_FORMATS)
            assert all(low <= v <= high for v in out.values())
        elif name == "tonemap":
            assert out == settings.DEFAULTS[name]
        elif name == "auto_crop":
            assert isinstance(out, bool)


def test_the_two_reported_cases() -> None:
    assert knobs.clamp("tonemap", ["x"]) == settings.DEFAULTS["tonemap"]
    name = next(n for n in settings.BOUNDS if n in settings.MEDIA_INTEGERS)
    assert knobs.clamp(name, 10**400) == settings.DEFAULTS[name]
