"""Plexiac: search the dialogue of a Plex library and make memes, strips and clips from it."""
import os

# Placeholder for the build backend. The real version is a HashVer string (YYYY.MM.DD.<12 hex>) passed in as
# PLEXIAC_VERSION when the image is built; see scripts/hashver.sh.
__version__ = "0.0.0"


def version() -> str:
    return os.environ.get("PLEXIAC_VERSION") or "dev"
