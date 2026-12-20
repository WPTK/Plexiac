"""Start-up check of the data folder, run before the database is opened.

A folder the process cannot write used to surface as `sqlite3.OperationalError: unable to open database file` and a
traceback. This turns the common causes into one plain sentence and exit code 78 (configuration error)."""
from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

from plexiac.config import Config

EX_CONFIG = 78
MIN_FREE_BYTES = 50 * 1024 * 1024


def _who() -> str:
    return f"user id {os.getuid()}" if hasattr(os, "getuid") else "a Windows account"


def _fix_permission(folder: Path) -> str:
    if hasattr(os, "getuid"):
        return (f"Make the folder writable for that user (in a container, the host folder mounted there must be owned by "
                f"it: `chown -R {os.getuid()}:{os.getgid()} <host folder>`), then start Plexiac again.")
    return "Give that account write access to the folder, then start Plexiac again."


def _fail(folder: Path, what: str, why: str, fix: str) -> str:
    return f"Plexiac cannot use its {what} {folder}: {why}. It runs as {_who()}. {fix}"


def check_folder(folder: Path, what: str) -> str | None:
    """None when `folder` exists (or can be created in an existing parent) and a file can be written in it."""
    if folder.exists() and not folder.is_dir():
        return _fail(folder, what, "it exists but is not a folder", "Remove the file or point PLEXIAC_DATA_DIR elsewhere.")
    if not folder.exists():
        if not folder.parent.is_dir():
            return _fail(folder, what, f"its parent folder {folder.parent} does not exist",
                         "Create the parent or fix PLEXIAC_DATA_DIR.")
        try:
            folder.mkdir()
        except OSError as e:
            return _fail(folder, what, f"it does not exist and cannot be created ({e.strerror or e})",
                         _fix_permission(folder))
    probe = folder / f".write-test-{uuid.uuid4().hex}"
    try:
        probe.write_bytes(b"x")
        probe.unlink()
    except OSError as e:
        return _fail(folder, what, f"it cannot be written to ({e.strerror or e})", _fix_permission(folder))
    free = shutil.disk_usage(folder).free
    if free < MIN_FREE_BYTES:
        return _fail(folder, what, f"only {free // (1024 * 1024)} MB is free and at least {MIN_FREE_BYTES // (1024 * 1024)} MB "
                     "is needed", "Free some space, then start Plexiac again.")
    return None


def check_data_dir(cfg: Config) -> str | None:
    """The data folder first, then the folders under it that the app creates on its own."""
    message = check_folder(cfg.data_dir, "data folder")
    if message:
        return message
    for sub, what in ((cfg.data_dir / "tmp", "scratch folder"), (cfg.cache_dir, "cache folder"),
                      (cfg.saved_dir, "saved-items folder")):
        message = check_folder(sub, what)
        if message:
            return message
    return None
