"""The demo library builds with no Plex server and is searchable through the real Searcher."""
from __future__ import annotations

import itertools
import json
import subprocess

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


# ---- a library from real files (tiny generated ones; no network) --------------------------------------------------

def _film(folder, stem: str, seconds: int = 20) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=160x90:r=12:d={seconds}", "-f", "lavfi", "-i",
                    f"sine=f=300:d={seconds}", "-c:v", "libx264", "-g", "12", "-keyint_min", "12", "-sc_threshold", "0", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", str(folder / f"{stem}.mp4")], check=True, capture_output=True)


SRT = ("1\n00:00:01,000 --> 00:00:02,000\nFirst words here.\n\n2\n00:00:05,000 --> 00:00:06,000\nSecond line of talk.\n\n"
       "3\n00:00:12,000 --> 00:00:13,500\nThird speech is later.\n\n")


@pytest.mark.ffmpeg
def test_library_from_real_files_with_a_language_sidecar_and_no_split(tmp_path):
    src = tmp_path / "films"
    src.mkdir()
    _film(src, "one")
    (src / "one.en.srt").write_text(SRT, encoding="utf-8")
    (src / "films.json").write_text(json.dumps({"one": {"title": "A Real Film", "year": 2010, "credit": "(c) someone"}}), encoding="utf-8")
    summary = demo.build(tmp_path / "d", from_dir=src)
    assert summary["items"] == 1 and summary["cues"] == 3 and summary["media"] == str(src.resolve())
    con = db.open_database(tmp_path / "d" / "plexiac.db")
    try:
        row = con.execute("SELECT kind, title, year, n_cues FROM item").fetchone()
        assert tuple(row) == ("movie", "A Real Film", 2010, 3)
        result = Searcher(con, SqliteTextIndex(con)).search("second line", {})
        assert result.total_items == 1 and result.hits
    finally:
        con.close()


@pytest.mark.ffmpeg
def test_a_film_split_into_episodes_by_stream_copy(tmp_path):
    src = tmp_path / "films"
    src.mkdir()
    _film(src, "one")
    (src / "one.srt").write_text(SRT, encoding="utf-8")
    (src / "films.json").write_text(json.dumps({"one": {"title": "Real Show", "show": "Real Show", "year": 2012, "episodes": [
        {"title": "Part One", "start": 0, "end": 9}, {"title": "Part Two", "start": 9, "end": 20}]}}), encoding="utf-8")
    before = (src / "one.mp4").stat().st_size
    summary = demo.build(tmp_path / "d", from_dir=src)
    media = tmp_path / "d" / demo.MEDIA_DIR
    assert summary["items"] == 2 and summary["media"] == str(media)
    assert sorted(p.name for p in media.iterdir()) == ["real-show-s01e01.mp4", "real-show-s01e02.mp4"]
    assert (src / "one.mp4").stat().st_size == before, "the source film is never rewritten"
    con = db.open_database(tmp_path / "d" / "plexiac.db")
    try:
        rows = con.execute("SELECT show_title, season, episode, title, n_cues FROM item ORDER BY episode").fetchall()
        assert [tuple(r) for r in rows] == [("Real Show", 1, 1, "Part One", 2), ("Real Show", 1, 2, "Part Two", 1)]
        late = Searcher(con, SqliteTextIndex(con)).search("third speech", {}).hits[0]
        assert 2_000 <= late.best.start_ms <= 4_000, "the cue moved with its part (12 s in the film, 9 s into part two)"
    finally:
        con.close()
    probe = demo._probe(media / "real-show-s01e02.mp4")
    assert probe["codec"] == "h264" and 9 <= probe["duration_s"] <= 12


def _picture(args: list[str]) -> bytes:
    """One picture as PNG bytes, from the FFmpeg input given."""
    done = subprocess.run(["ffmpeg", "-v", "error", *args, "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-"],
                          capture_output=True, check=True)
    return done.stdout


def _spread(png: bytes) -> int:
    """Brightest minus darkest point of a picture: 0 for a flat one."""
    import io

    from PIL import Image
    with Image.open(io.BytesIO(png)) as im:
        low, high = im.convert("L").getextrema()
    return high - low


@pytest.mark.ffmpeg
@pytest.mark.parametrize("source", demo.SOURCES)
def test_a_generated_source_draws_the_same_picture_every_time(source):
    """A source that picks its colours or its start at random makes a different demo on every build, and now and then
    a flat picture (two colours of one brightness), which the real-media gate rightly calls blank."""
    first, second, third = (_picture(["-f", "lavfi", "-i", source, "-ss", "0.5"]) for _ in range(3))
    assert first == second == third, "the source drew different pictures from the same words"
    assert _spread(first) > 60, "the picture is close to one flat brightness"


@pytest.mark.ffmpeg
def test_two_builds_of_the_demo_hold_the_same_pictures(tmp_path):
    spreads = []
    for name in ("one", "two"):
        demo.build(tmp_path / name, episodes=1, limit=2, seconds=1)
        files = sorted(p for p in (tmp_path / name / demo.MEDIA_DIR).iterdir() if p.suffix != ".srt")
        assert len(files) == 2
        spreads.append([_spread(_picture(["-ss", "0.5", "-i", str(f)])) for f in files])
    assert spreads[0] == spreads[1], "the same demo built twice shows different pictures"
    assert min(spreads[0]) > 60, "a demo picture is close to one flat brightness"
