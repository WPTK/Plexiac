from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from plexiac import db
from plexiac.media.cache import DiskCache


@pytest.fixture
def make_cache(tmp_path: Path):
    db_path = tmp_path / "plexiac.db"
    db.open_database(db_path).close()

    def make(cap: int) -> DiskCache:
        return DiskCache(lambda: db.connect(db_path), tmp_path / "cache", cap)

    make.db_path = db_path
    return make


def test_put_then_get_round_trips(make_cache) -> None:
    cache = make_cache(1000)
    key = cache.key("still", "fp", 1000)
    assert cache.get(key) is None
    path = cache.put(key, "still", b"abc", ".jpg")
    assert path.read_bytes() == b"abc"
    assert cache.get(key) == path
    assert cache.usage() == {"bytes": 3, "entries": 1, "cap": 1000}


def test_key_depends_on_every_part_including_the_fingerprint() -> None:
    cache = DiskCache(lambda: sqlite3.connect(":memory:"), Path("unused"), 1)
    assert cache.key("still", "fp1", 5) != cache.key("still", "fp2", 5)
    assert cache.key("still", "fp1", 5) != cache.key("still", "fp1", 6)
    assert cache.key("still", "fp1", 5) == cache.key("still", "fp1", 5)
    assert len(cache.key("x")) == 64


def test_put_moves_a_file_into_the_cache(make_cache, tmp_path: Path) -> None:
    cache = make_cache(1000)
    source = tmp_path / "render.bin"
    source.write_bytes(b"12345")
    stored = cache.put(cache.key("a"), "clip", source, ".mp4")
    assert stored.read_bytes() == b"12345"
    assert not source.exists()


def test_put_replaces_an_existing_key(make_cache) -> None:
    cache = make_cache(1000)
    key = cache.key("a")
    cache.put(key, "still", b"old", ".jpg")
    cache.put(key, "still", b"newer", ".jpg")
    assert cache.get(key).read_bytes() == b"newer"
    assert cache.usage()["entries"] == 1
    assert cache.usage()["bytes"] == 5


def test_least_recently_used_goes_first_and_the_cap_holds(make_cache) -> None:
    cache = make_cache(30)
    keys = [cache.key(i) for i in range(3)]
    for key in keys:
        cache.put(key, "still", b"x" * 10, ".jpg")
    assert cache.get(keys[0])                    # touched: now the newest
    cache.put(cache.key(3), "still", b"x" * 10, ".jpg")
    assert cache.get(keys[1]) is None            # the oldest untouched entry went
    assert cache.get(keys[0]) and cache.get(keys[2])
    assert cache.usage()["bytes"] <= 30


def test_evict_removes_files_and_reports_the_count(make_cache) -> None:
    cache = make_cache(1000)
    paths = [cache.put(cache.key(i), "still", b"x" * 10, ".jpg") for i in range(4)]
    cache.cap_bytes = 20
    assert cache.evict() == 2
    assert [p.exists() for p in paths] == [False, False, True, True]
    assert cache.evict() == 0


def test_a_single_oversize_entry_is_kept_for_the_caller(make_cache) -> None:
    cache = make_cache(5)
    path = cache.put(cache.key("big"), "clip", b"x" * 50, ".mp4")
    assert path.exists()
    cache.put(cache.key("next"), "clip", b"y", ".mp4")
    assert not path.exists()


def test_no_partial_file_is_ever_visible(make_cache, monkeypatch) -> None:
    cache = make_cache(1000)
    seen: list[list[str]] = []
    import os
    real_replace = os.replace

    def spy(src, dst):
        seen.append([p.name for p in Path(dst).parent.iterdir()])    # before the rename: only the temp name exists
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    key = cache.key("a")
    cache.put(key, "still", b"data", ".jpg")
    assert key + ".jpg" not in seen[0]
    assert any(name.startswith(".tmp-") for name in seen[0])
    assert [p.name for p in (cache.directory / key[:2]).iterdir()] == [key + ".jpg"]


def test_failed_write_leaves_nothing_behind(make_cache, tmp_path: Path) -> None:
    cache = make_cache(1000)
    with pytest.raises(FileNotFoundError):
        cache.put(cache.key("a"), "clip", tmp_path / "does-not-exist", ".mp4")
    assert [p for p in cache.directory.rglob("*") if p.is_file()] == []
    assert cache.usage()["entries"] == 0


def test_get_drops_a_row_whose_file_is_gone(make_cache) -> None:
    cache = make_cache(1000)
    key = cache.key("a")
    cache.put(key, "still", b"x", ".jpg").unlink()
    assert cache.get(key) is None
    assert cache.usage()["entries"] == 0


def test_reconcile_drops_orphans_both_ways(make_cache) -> None:
    cache = make_cache(1000)
    kept = cache.put(cache.key("kept"), "still", b"x", ".jpg")
    row_only = cache.put(cache.key("row"), "still", b"x", ".jpg")
    row_only.unlink()
    stray = cache.directory / "ab" / "stray.jpg"
    stray.parent.mkdir(exist_ok=True)
    stray.write_bytes(b"x")
    leftover = cache.directory / "ab" / ".tmp-1234"
    leftover.write_bytes(b"x")
    cache.reconcile()
    assert kept.exists()
    assert not stray.exists()
    assert not leftover.exists()
    assert cache.usage()["entries"] == 1
    assert cache.get(cache.key("row")) is None
