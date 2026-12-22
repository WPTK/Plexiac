"""Saved gallery: round trip, thumbnails, containment, deletion."""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from plexiac.config import Config
from plexiac.media import history


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return Config(data_dir=tmp_path / "data", media_root=tmp_path / "media", host="127.0.0.1", port=1)


def jpeg(size=(640, 360)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (10, 120, 200)).save(out, "JPEG")
    return out.getvalue()


def test_round_trip(con, cfg) -> None:
    data = jpeg()
    sid = history.save(con, cfg, kind="meme", title="A title", item_id=7, params={"t": 1000, "boxes": ["x"]},
                       data=data, mime="image/jpeg")
    entries = history.listing(con)
    assert [e["id"] for e in entries] == [sid]
    entry = entries[0]
    assert entry["title"] == "A title" and entry["kind"] == "meme" and entry["item_id"] == 7
    assert entry["params"] == {"t": 1000, "boxes": ["x"]}
    assert entry["bytes"] == len(data) and entry["mime"] == "image/jpeg"

    got, path = history.get(con, cfg, sid)
    assert got["id"] == sid and path.read_bytes() == data
    assert path.parent == cfg.saved_dir.resolve()


def test_thumbnail_is_written_small_and_inside_saved_dir(con, cfg) -> None:
    sid = history.save(con, cfg, kind="strip", title="t", item_id=None, params={}, data=jpeg((1280, 720)),
                       mime="image/jpeg")
    entry, _ = history.get(con, cfg, sid)
    thumb = cfg.saved_dir / entry["thumb_path"]
    assert thumb.is_file() and thumb.parent == cfg.saved_dir
    with Image.open(thumb) as img:
        assert img.format == "JPEG" and max(img.size) <= 320


def test_save_from_a_path_copies_the_file(con, cfg, tmp_path) -> None:
    src = tmp_path / "render.png"
    Image.new("RGB", (50, 50), "red").save(src)
    sid = history.save(con, cfg, kind="meme", title="t", item_id=None, params={}, data=src, mime="image/png")
    _, path = history.get(con, cfg, sid)
    assert path.read_bytes() == src.read_bytes() and path != src and src.exists()


def test_animated_gif_gets_a_thumbnail(con, cfg) -> None:
    out = io.BytesIO()
    frames = [Image.new("P", (80, 60), i) for i in (0, 1)]
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:])
    sid = history.save(con, cfg, kind="clip", title="g", item_id=None, params={}, data=out.getvalue(),
                       mime="image/gif")
    assert history.get(con, cfg, sid)[0]["thumb_path"]


def test_mp4_has_no_thumbnail_but_is_saved(con, cfg) -> None:
    sid = history.save(con, cfg, kind="clip", title="v", item_id=None, params={}, data=b"\x00\x00\x00\x18ftypmp42",
                       mime="video/mp4")
    entry, path = history.get(con, cfg, sid)
    assert entry["thumb_path"] is None and path.suffix == ".mp4" and path.is_file()
    assert [p.name for p in cfg.saved_dir.iterdir()] == [path.name]


@pytest.mark.parametrize("as_file", [False, True])
def test_mp4_takes_a_poster_frame_as_its_thumbnail(con, cfg, tmp_path, as_file) -> None:
    poster = jpeg((800, 450))
    thumb = tmp_path / "poster.jpg" if as_file else poster
    if as_file:
        thumb.write_bytes(poster)
    sid = history.save(con, cfg, kind="clip", title="v", item_id=None, params={}, data=b"\x00\x00\x00\x18ftypmp42",
                       mime="video/mp4", thumb=thumb)
    entry, path = history.get(con, cfg, sid)
    assert path.suffix == ".mp4"
    with Image.open(cfg.saved_dir / entry["thumb_path"]) as img:
        assert max(img.size) == 320


def test_files_live_only_under_saved_dir(con, cfg) -> None:
    history.save(con, cfg, kind="meme", title="../../evil", item_id=None, params={}, data=jpeg(), mime="image/jpeg")
    for p in cfg.data_dir.rglob("*"):
        if p.is_file() and p.suffix != ".db" and "plexiac.db" not in p.name:
            assert p.parent == cfg.saved_dir
    assert not (cfg.data_dir.parent / "evil").exists()


def test_get_refuses_a_path_that_escapes(con, cfg) -> None:
    sid = history.save(con, cfg, kind="meme", title="t", item_id=None, params={}, data=jpeg(), mime="image/jpeg")
    con.execute("UPDATE saved SET path = '../escape.jpg' WHERE id = ?", (sid,))
    with pytest.raises(ValueError):
        history.get(con, cfg, sid)


def test_delete_removes_both_files_and_row(con, cfg) -> None:
    sid = history.save(con, cfg, kind="meme", title="t", item_id=None, params={}, data=jpeg(), mime="image/jpeg")
    assert len(list(cfg.saved_dir.iterdir())) == 2
    assert history.delete(con, cfg, sid) is True
    assert list(cfg.saved_dir.iterdir()) == []
    assert con.execute("SELECT COUNT(*) FROM saved").fetchone()[0] == 0
    assert history.delete(con, cfg, sid) is False
    with pytest.raises(KeyError):
        history.get(con, cfg, sid)


def test_delete_tolerates_files_already_gone(con, cfg) -> None:
    sid = history.save(con, cfg, kind="meme", title="t", item_id=None, params={}, data=jpeg(), mime="image/jpeg")
    for p in cfg.saved_dir.iterdir():
        p.unlink()
    assert history.delete(con, cfg, sid) is True


def test_listing_is_newest_first_and_pages(con, cfg) -> None:
    ids = [history.save(con, cfg, kind="meme", title=f"t{i}", item_id=None, params={}, data=jpeg((64, 36)),
                        mime="image/jpeg") for i in range(5)]
    assert [e["id"] for e in history.listing(con)] == ids[::-1]
    page = history.listing(con, limit=2)
    assert [e["id"] for e in page] == ids[:2:-1]
    assert [e["id"] for e in history.listing(con, limit=2, before_id=page[-1]["id"])] == ids[2::-1][:2]


def test_bad_mime_and_bad_kind_leave_nothing_behind(con, cfg) -> None:
    with pytest.raises(ValueError):
        history.save(con, cfg, kind="meme", title="t", item_id=None, params={}, data=b"x", mime="text/plain")
    with pytest.raises(Exception):  # noqa: B017 - the CHECK constraint on kind
        history.save(con, cfg, kind="poster", title="t", item_id=None, params={}, data=jpeg(), mime="image/jpeg")
    assert con.execute("SELECT COUNT(*) FROM saved").fetchone()[0] == 0
    assert not cfg.saved_dir.exists() or list(cfg.saved_dir.iterdir()) == []


def test_undecodable_image_is_still_saved_without_thumbnail(con, cfg) -> None:
    sid = history.save(con, cfg, kind="meme", title="t", item_id=None, params={}, data=b"not an image",
                       mime="image/jpeg")
    assert history.get(con, cfg, sid)[0]["thumb_path"] is None



# --- the limit counts thumbnails too -------------------------------------------------------------------------------

def _save_small(con, cfg, title: str) -> int:
    return history.save(con, cfg, kind="meme", title=title, item_id=None, params={"n": title}, data=jpeg((64, 36)),
                        mime="image/jpeg")


def test_usage_counts_one_allowance_for_each_thumbnail(con, cfg) -> None:
    with_thumb = _save_small(con, cfg, "a")
    history.save(con, cfg, kind="clip", title="b", item_id=None, params={}, data=b"\0" * 1000, mime="video/mp4")   # no thumbnail
    files = sum(p.stat().st_size for p in cfg.saved_dir.iterdir() if not p.name.endswith(".thumb.jpg"))
    assert history.get(con, cfg, with_thumb)[0]["thumb_path"]
    assert history.usage(con)["bytes"] == files + history.THUMB_ALLOWANCE
    thumb = next(p for p in cfg.saved_dir.iterdir() if p.name.endswith(".thumb.jpg"))
    assert thumb.stat().st_size <= history.THUMB_ALLOWANCE


def test_the_allowance_covers_a_noise_thumbnail_of_a_wide_frame(tmp_path) -> None:
    import os
    noise = Image.frombytes("RGB", (1280, 720), os.urandom(1280 * 720 * 3))
    out = tmp_path / "t.jpg"
    assert history._thumbnail(_jpeg_of(noise), out)
    assert out.stat().st_size <= history.THUMB_ALLOWANCE


def _jpeg_of(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=95)
    return buf.getvalue()


def test_the_cap_counts_thumbnails(con, cfg, monkeypatch) -> None:
    """Three tiny pieces whose files are nowhere near the cap, but whose thumbnails together would pass it."""
    from plexiac import settings
    settings.set(con, "saved_cap_mb", 50)
    monkeypatch.setattr(history, "THUMB_ALLOWANCE", 20 * 1024 * 1024)
    first = _save_small(con, cfg, "1")
    second = _save_small(con, cfg, "2")
    assert [e["id"] for e in history.listing(con)] == [second, first]              # 2 x 20 MB still fits under 50 MB
    third = _save_small(con, cfg, "3")                                               # 3 x 20 MB does not: the oldest goes
    assert [e["id"] for e in history.listing(con)] == [third, second]
    assert not any(p.name.startswith(f"{first}.") for p in cfg.saved_dir.iterdir())


def test_an_install_pushed_over_its_limit_by_the_count_loses_nothing_until_the_next_save(con, cfg, monkeypatch) -> None:
    """On the first start after the change the count rises. Nothing reads that as a reason to delete: pieces go only
    when a new one is saved and does not fit, oldest first and only as many as that save needs."""
    from plexiac import settings
    settings.set(con, "saved_cap_mb", 50)
    monkeypatch.setattr(history, "THUMB_ALLOWANCE", 0)                              # the count as it was before
    ids = [_save_small(con, cfg, str(i)) for i in range(3)]
    monkeypatch.setattr(history, "THUMB_ALLOWANCE", 20 * 1024 * 1024)               # the count after the upgrade: 60 MB of 50
    used = history.usage(con)
    assert used["bytes"] > used["cap"], "the store now reads as over its limit"
    assert [e["id"] for e in history.listing(con)] == ids[::-1]                     # reading deletes nothing
    assert len(list(cfg.saved_dir.iterdir())) == 6                                  # no file went either
    newest = _save_small(con, cfg, "4")
    # making room for one more piece needs the count under the cap again: 3 old + 1 new = 80 MB, so 2 must go (to 40 MB), the two oldest
    assert [e["id"] for e in history.listing(con)] == [newest, ids[2]]
