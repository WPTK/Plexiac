"""local_path: the one translation from a Plex path to a local file that the crawler and the coverage page share."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from plexiac.plex.sync import check_paths, local_path


def cfg(root):
    return SimpleNamespace(media_root=root)


def test_without_a_mapping_the_plex_path_is_used_inside_the_media_root(tmp_path):
    f = tmp_path / "films" / "a.mkv"
    assert local_path(cfg(tmp_path), [], str(f)) == f.resolve()


def test_relative_plex_path_lives_under_the_media_root(tmp_path):
    assert local_path(cfg(tmp_path), [], "films/a.mkv") == (tmp_path / "films" / "a.mkv").resolve()


def test_mapping_wins_and_its_target_is_allowed(tmp_path):
    root, other = tmp_path / "root", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    got = local_path(cfg(root), [("/data/Films", str(other))], "/data/Films/Sub/a.mkv")
    assert got == (other / "Sub" / "a.mkv").resolve()


def test_relative_mapping_target_is_under_the_media_root(tmp_path):
    got = local_path(cfg(tmp_path), [("/data/Films", "films")], "/data/Films/a.mkv")
    assert got == (tmp_path / "films" / "a.mkv").resolve()


def test_windows_plex_path_through_a_mapping(tmp_path):
    got = local_path(cfg(tmp_path), [("D:\\Films", str(tmp_path / "f"))], "D:\\Films\\A Film\\a.mkv")
    assert got == (tmp_path / "f" / "A Film" / "a.mkv").resolve()


@pytest.mark.parametrize("plex_path", [
    "/data/Films/../../etc/passwd",
    "/data/Films/..\\..\\secret",
    "D:\\Films\\..\\..\\secret.mkv",
    "../outside.mkv",
    "films/../../outside.mkv",
])
def test_dot_dot_components_are_rejected(tmp_path, plex_path):
    mappings = [("/data/Films", str(tmp_path)), ("D:\\Films", str(tmp_path))]
    assert local_path(cfg(tmp_path), mappings, plex_path) is None


def test_a_path_outside_every_allowed_root_is_rejected(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    assert local_path(cfg(root), [], str(tmp_path / "elsewhere" / "a.mkv")) is None


def test_a_symlink_that_leaves_the_root_is_rejected(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "a.mkv").write_bytes(b"x")
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need privileges here")
    assert local_path(cfg(root), [], str(root / "link" / "a.mkv")) is None


def test_media_root_unset_allows_only_mapping_targets(tmp_path):
    target = tmp_path / "t"
    target.mkdir()
    assert local_path(cfg(None), [("/data", str(target))], "/data/a.mkv") == (target / "a.mkv").resolve()
    assert local_path(cfg(None), [], str(tmp_path / "x.mkv")) is None
    assert local_path(cfg(None), [("/data", str(target))], str(tmp_path / "x.mkv")) is None


def test_check_paths_uses_the_same_rule_with_no_mappings(con, tmp_path):
    (tmp_path / "1.mkv").write_bytes(b"x")
    con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Films', 'movie')")
    con.execute("INSERT INTO item(rating_key, library_id, kind, title, media) VALUES ('1', 1, 'movie', 'A Film', ?)",
                (json.dumps({"file": str(tmp_path / "1.mkv")}),))
    assert check_paths(con, cfg(tmp_path)) == {1: True}
    con.execute("UPDATE item SET media = ?", (json.dumps({"file": str(tmp_path.parent / "other.mkv")}),))
    assert check_paths(con, cfg(tmp_path)) == {1: False}
