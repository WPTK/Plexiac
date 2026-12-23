"""A subtitle file that hangs or exhausts the parser: the reader itself (a pattern that takes quadratic time on a long line)
and the project's own patterns, each checked by timing at n, 2n and 4n."""
from __future__ import annotations

import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from plexiac.subtitles import parse as parse_module
from plexiac.subtitles.parse import parse

SRC = Path(__file__).resolve().parents[1] / "src"
CHILD = """
import sys
from plexiac.subtitles.parse import parse
try:
    parse(b'[00:01.01' + b'x' * int(sys.argv[1]), 'ssa')
except ValueError:
    pass     # the documented answer
print('done')
"""

# The library's heading pattern as shipped in pysubs2 1.9.1; the replacement in parse.py is checked against it.
LIBRARY_HEADING = r"^.{,3}\[[^]]*[a-z][^]]*]"


def run_in_child(n: int, deadline: float) -> tuple[bool, float]:
    """Parse one long line in another process; (finished in time, seconds). A late child is stopped by its own pid."""
    t0 = time.monotonic()
    proc = subprocess.Popen([sys.executable, "-P", "-c", CHILD, str(n)], env={**os.environ, "PYTHONPATH": str(SRC)},
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        proc.communicate(timeout=deadline)
        return proc.returncode == 0, time.monotonic() - t0
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return False, time.monotonic() - t0


def test_a_long_line_that_opens_a_bracket_and_never_closes_it_is_read_in_time():
    ok, seconds = run_in_child(200_000, deadline=5.0)
    assert ok, f"still reading after {seconds:.1f} s"


def test_the_replacement_matches_the_library_pattern_on_headings_and_random_lines():
    new = parse_module._substation.SECTION_HEADING
    old = re.compile(LIBRARY_HEADING)
    for line in ("[Script Info]", "\ufeff[V4+ Styles]", "[Events]", "[Fonts]", "[00:01.01", "[ABC]", "[]", "x[a]", "xxxx[a]",
                 "[a", "a]", "", "[\n]a]"):
        assert bool(new.match(line)) == bool(old.match(line)), line
    rng = random.Random(7)
    for _ in range(30_000):
        line = "".join(rng.choice("[]aZ x\ufeff:") for _ in range(rng.randrange(0, 14)))
        assert bool(new.match(line)) == bool(old.match(line)), line


def test_the_library_still_ships_the_pattern_that_parse_replaces():
    """Fails when pysubs2 changes the pattern, so the replacement in parse.py is looked at again (and removed if the
    library now bounds it)."""
    assert parse_module._LIBRARY_HEADING_SEEN == LIBRARY_HEADING


def test_the_replacement_is_in_place_and_linear():
    assert parse_module._substation.SECTION_HEADING.pattern != LIBRARY_HEADING
    line = "[00:01.01" + "x" * 1_000_000
    t0 = time.perf_counter()
    parse_module._substation.SECTION_HEADING.match(line)
    assert time.perf_counter() - t0 < 0.5
    assert parse(b"[Script Info]\nTitle: x\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                 b"Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Hello\n", "ass")[0].text == "Hello"


# --- the project's own patterns: no more than about four times as long for a text twice as long -----------------------

def seconds(fn, text: str) -> float:
    best = 9e9
    for _ in range(3):
        t0 = time.perf_counter()
        fn(text)
        best = min(best, time.perf_counter() - t0)
    return best


SHAPES = {
    "open braces": lambda n: "{" * n,
    "open braces then a closer": lambda n: "{" * n + "}",
    "drawing starts": lambda n: "{\\p1" * (n // 4),
    "drawing start with open tail": lambda n: "{\\p1}" + "{" * n,
    "open angle brackets": lambda n: "<a" * (n // 2),
    "open times": lambda n: "<12:34" * (n // 6),
    "open square brackets": lambda n: "[" * n,
    "open round brackets": lambda n: "(" * n,
    "open brackets and a closer of the other kind": lambda n: "[" * n + ")",
    "speaker labels": lambda n: "A" * n,
    "spaces then a letter": lambda n: " " * n + "a",
}


@pytest.mark.parametrize("name", sorted(SHAPES))
@pytest.mark.parametrize("fn_name", ["_clean", "_strip_sdh"])
def test_cleaning_a_long_line_takes_time_in_proportion_to_its_length(name, fn_name):
    fn, make = getattr(parse_module, fn_name), SHAPES[name]
    small, large = seconds(fn, make(50_000)), seconds(fn, make(200_000))
    # four times the text: linear is about 4, quadratic about 16; 10 leaves room for a busy machine
    assert large < max(small * 10, 0.25), f"{small:.4f} s at 50,000 characters, {large:.4f} s at 200,000"


def test_display_text_takes_time_in_proportion_to_its_length():
    from plexiac.textnorm import display_text
    for make in (lambda n: "a" * n, lambda n: " " * n, lambda n: "a\u0301" * (n // 2), lambda n: "it's " * (n // 5)):
        small, large = seconds(display_text, make(50_000)), seconds(display_text, make(200_000))
        assert large < max(small * 10, 0.25)  # quadratic at this size takes seconds; a loaded runner takes 0.07


# --- the rewritten cleaners give what the regular expressions they replace gave -----------------------------------------

OLD_DRAWING = re.compile(r"\{[^}]*\\p[1-9][^}]*\}.*?(?:\{[^}]*\\p0[^}]*\}|$)", re.DOTALL)
OLD_ASS_TAG = re.compile(r"\{[^}]*\}")
OLD_MARKUP = re.compile(r"</?[A-Za-z][^>]*>|<\d\d:\d\d[^>]*>")
OLD_BRACKETED = re.compile(r"\[[^\]]*\]|\([^)]*\)", re.DOTALL)


def test_tags_and_drawings_are_removed_as_before():
    rng = random.Random(11)
    for _ in range(120_000):
        text = "".join(rng.choice(["{", "}", "\\p1", "\\p0", "x", " ", "\n", "\\"]) for _ in range(rng.randrange(0, 12)))
        assert parse_module._strip_tags(text) == OLD_ASS_TAG.sub("", OLD_DRAWING.sub("", text)), repr(text)


def test_markup_is_removed_as_before():
    rng = random.Random(12)
    for _ in range(60_000):
        text = "".join(rng.choice(["<", ">", "a", "/", "12:34", "1", ":", " ", "\n"]) for _ in range(rng.randrange(0, 12)))
        assert parse_module._drop_markup(text) == OLD_MARKUP.sub("", text), repr(text)


def test_bracketed_text_is_removed_as_before():
    rng = random.Random(13)
    for _ in range(120_000):
        text = "".join(rng.choice(["[", "]", "(", ")", "a", " ", "\n"]) for _ in range(rng.randrange(0, 12)))
        assert parse_module._drop_bracketed(text) == OLD_BRACKETED.sub("", text), repr(text)
