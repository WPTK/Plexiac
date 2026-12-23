"""The per-item subtitle offset is applied in one place (index/timing.py)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from plexiac.index import timing
from plexiac.index.sqlite_engine import SqliteTextIndex
from test_index_support import add_item, add_library, index, say

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "plexiac"
# Files that may name the column: its schema, the one conversion module, and the code that reads or edits the value
# (it passes it on to timing; it never adds it to a cue time itself).
MAY_NAME_THE_OFFSET = {"db.py", "index/timing.py", "web/api.py", "web/pages_make.py", "web/pages_search.py"}
ARITHMETIC = re.compile(r"""(start_ms|end_ms)["']?\]?\s*\+\s*(\?|off\b|offset\b|self\.offset)""")


def test_no_code_outside_the_helper_adds_the_offset_to_a_cue_time():
    offenders = []
    for path in PACKAGE.rglob("*.py"):
        rel = path.relative_to(PACKAGE).as_posix()
        if rel == "index/timing.py":
            continue
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), 1):
            if ARITHMETIC.search(line):
                offenders.append(f"{rel}:{number}: {line.strip()}")
        if "sub_offset_ms" in text and rel not in MAY_NAME_THE_OFFSET:
            offenders.append(f"{rel}: names sub_offset_ms")
    assert offenders == [], "use plexiac.index.timing for cue times:\n" + "\n".join(offenders)


@pytest.fixture
def item(con):
    engine = SqliteTextIndex(con)
    item_id = add_item(con, add_library(con), "A Film")
    index(con, engine, item_id, say("First line", "Second line", "Third line", start_ms=1000, step_ms=2000))
    return item_id


def test_shown_and_item_offset(con, item):
    assert timing.shown(1000, None) == 1000 and timing.shown(1000, -250) == 750
    assert timing.item_offset(con, item) == 0 and timing.item_offset(con, 999) == 0
    con.execute("UPDATE item SET sub_offset_ms = 400 WHERE id = ?", (item,))
    assert timing.item_offset(con, item) == 400


def test_seq_at_moves_with_the_offset(con, item):
    assert timing.seq_at(con, item, 500, 0) is None            # nothing has started
    assert timing.seq_at(con, item, 3000, 0) == 1              # the second cue starts at 3000
    assert timing.seq_at(con, item, 3000, 500) == 0            # shown 500 ms later, so not yet
    assert timing.seq_at(con, item, 3000, None) == 1
    assert timing.seq_at(con, item, 3000, -500) == 1


def test_cues_between_applies_the_offset_once(con, item):
    """Cues are stored at 1000-2500, 3000-4500 and 5000-6500; the person sees them moved by the item's offset."""
    assert timing.cues_between(con, item, 2000, 3500) == [(1000, 2500, "First line"), (3000, 4500, "Second line")]
    assert timing.cues_between(con, item, 2500, 3000) == []                 # touching is not overlapping
    con.execute("UPDATE item SET sub_offset_ms = 600 WHERE id = ?", (item,))
    assert timing.cues_between(con, item, 2000, 3500) == [(1600, 3100, "First line")]   # shown 600 ms later, once
    assert timing.cues_between(con, item, 2000, 3500, offset_ms=0)[0][0] == 1000         # an explicit offset wins
    assert timing.cues_between(con, 999, 0, 10_000) == []
