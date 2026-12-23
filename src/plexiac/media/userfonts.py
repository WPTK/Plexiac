"""Font files the owner drops into `<data folder>/fonts` (Chinese, Japanese, Korean and any other script).

The files are untrusted input. Only regular files with a .ttf, .otf or .ttc name that sit directly in the folder are
used (no sub-folders, no links), each at most MAX_BYTES, at most MAX_FILES of them (first by file name), and a file that
will not load is skipped with one log line that carries its file name and nothing else. The folder is read again when
its modification time changes, so a font added or removed is picked up without a restart.
"""
from __future__ import annotations

import logging
import stat
import threading
from pathlib import Path

from PIL import ImageFont

log = logging.getLogger("plexiac.fonts")

FOLDER = "fonts"
SUFFIXES = (".ttf", ".otf", ".ttc")
MAX_FILES = 8
MAX_BYTES = 64 * 1024 * 1024
PREFIX = "user:"

_lock = threading.Lock()
_data_dir: Path | None = None
_seen: tuple[int, int] | None = None     # (folder modification time, generation) of the last read
_faces: dict[str, Path] = {}             # "user:<file name>" -> path, in drawing order
_generation = 0                          # grows each time the folder's contents were read again


def set_data_dir(path: Path | None) -> None:
    """Point at the data folder (None: no owner fonts). Called once at start-up, and by tests."""
    global _data_dir, _seen
    with _lock:
        _data_dir = path
        _seen = None


def _loads(path: Path) -> bool:
    try:
        font = ImageFont.truetype(str(path), 16)
        font.getlength("a")
        return True
    except Exception as error:     # a broken or hostile file can fail in many ways; none may reach the caption
        log.warning("font %a skipped: %s", path.name, type(error).__name__)
        return False


def _scan(folder: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    try:
        names = sorted(entry.name for entry in folder.iterdir())
    except OSError:
        return found
    for name in names:
        path = folder / name
        if path.suffix.lower() not in SUFFIXES:
            continue
        try:
            info = path.lstat()           # lstat: a link is not a regular file and is skipped, never followed
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if len(found) >= MAX_FILES:      # a font file, and one too many: say so once for the scan and read no more
            log.warning("more than %d fonts in the folder: the rest are skipped", MAX_FILES)
            break
        if info.st_size > MAX_BYTES:
            log.warning("font %a skipped: larger than %d MB", name, MAX_BYTES // (1024 * 1024))
            continue
        if _loads(path):
            found[PREFIX + name] = path
    return found


def faces() -> tuple[int, list[str]]:
    """(generation, face names). The generation changes when the folder was read again, so callers can drop caches.

    One `stat` of the folder per call. shortcut: only the folder's own modification time is watched, so a font
    replaced in place under the same name is seen after the next add, remove or rename (or a restart).
    """
    global _seen, _faces, _generation
    with _lock:
        folder = _data_dir / FOLDER if _data_dir else None
        try:
            info = folder.lstat() if folder else None
        except OSError:
            info = None
        if folder is None or info is None or not stat.S_ISDIR(info.st_mode):    # missing, or a link to somewhere else
            if _faces:
                _faces, _generation = {}, _generation + 1
            _seen = None
            return _generation, []
        if _seen != (info.st_mtime_ns, info.st_size):
            _seen = (info.st_mtime_ns, info.st_size)
            _faces, _generation = _scan(folder), _generation + 1
        return _generation, list(_faces)


def path_of(name: str) -> Path | None:
    """The file behind a face name from `faces()`, or None when the folder was read again and the face is gone."""
    with _lock:
        return _faces.get(name)
