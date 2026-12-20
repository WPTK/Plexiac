from __future__ import annotations

from plexiac.web import media_wiring


def test_start_up_removes_pending_files_but_not_saved_ones(tmp_path) -> None:
    (tmp_path / ".pending-abc.png").write_bytes(b"x")
    (tmp_path / ".pending-abc.thumb.jpg").write_bytes(b"x")
    (tmp_path / "7.png").write_bytes(b"keep")
    assert media_wiring.clean_pending(tmp_path) == 2
    assert [p.name for p in tmp_path.iterdir()] == ["7.png"]
    assert media_wiring.clean_pending(tmp_path / "missing") == 0
