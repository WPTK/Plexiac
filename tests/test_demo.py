"""The demo library builds with no Plex server and is searchable through the real Searcher."""
from __future__ import annotations

import itertools
import json

import pytest

from plexiac import db, demo
from plexiac.index.search import Searcher
from plexiac.index.sqlite_engine import SqliteTextIndex


def test_plan_is_deterministic_and_invented():
    a, b = demo.plan(2), demo.plan(2)
    assert [s.file for s in a] == [s.file for s in b]
    assert {s.show for s in a if s.show} == {"Harbor Lights", "Second Shift", "Night Ferry"}
    assert {s.title for s in a if s.kind == "movie"} == {"The Long Weekend", "Paper Lanterns"}
    for spec in a:
        first, second = demo.dialogue(spec), demo.dialogue(spec)
        assert [c.text for c in first] == [c.text for c in second]
        assert 40 <= len(first) <= 100


def test_dialogue_has_repeats_and_scene_gaps():
    cues = demo.dialogue(demo.plan(1)[0])
    gaps = [b.start_ms - a.end_ms for a, b in itertools.pairwise(cues)]
    assert max(gaps) > 6000
    texts = [c.text for c in cues]
    assert any(texts.count(t) >= 3 for t in set(texts))


def test_a_non_demo_folder_is_refused(tmp_path):
    (tmp_path / "keep.txt").write_text("mine")
    with pytest.raises(SystemExit):
        demo.build(tmp_path)
    with pytest.raises(RuntimeError):
        demo.demo_app(tmp_path)


@pytest.mark.ffmpeg
def test_tiny_demo_is_searchable(tmp_path):
    summary = demo.build(tmp_path / "d", limit=2, seconds=6)
    assert summary["items"] == 2
    con = db.open_database(tmp_path / "d" / "plexiac.db")
    try:
        assert con.execute("SELECT count(*) FROM item WHERE sub_state = 'indexed' AND n_cues > 0").fetchone()[0] == 2
        media = json.loads(con.execute("SELECT media FROM item LIMIT 1").fetchone()[0])
        assert {"container", "video_codec", "width", "height", "file", "size"} <= set(media)
        searcher = Searcher(con, SqliteTextIndex(con))
        line = demo.dialogue(demo.plan(3, 2)[0])[5].text
        result = searcher.search(line, {})
        assert result.total_items >= 1 and result.hits, "a line of the demo dialogue should be found"
    finally:
        con.close()
