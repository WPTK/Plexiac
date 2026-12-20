"""local_path decides containment lexically, in the flavour of the machine: Windows and POSIX forms side by side."""
from __future__ import annotations

import ntpath
import posixpath
from types import SimpleNamespace

import pytest

from plexiac.plex import sync
from plexiac.plex.sync import local_path


@pytest.fixture(params=["posix", "nt"])
def flavour(request, monkeypatch):
    module = posixpath if request.param == "posix" else ntpath
    monkeypatch.setattr(sync, "_flavour", lambda: module)
    return request.param


def n(text):
    """Compare paths whatever this host's separator: the flavour under test decided the characters."""
    return text.replace("\\", "/")


def lp(root, plex_path, mappings=(), locations=()):
    got = local_path(SimpleNamespace(media_root=root), list(mappings), plex_path, locations)
    return None if got is None else n(str(got))


def test_dot_dot_with_either_separator_in_either_flavour(flavour):
    root = "/media" if flavour == "posix" else "Z:\\media"
    for bad in ("/media/a/../../etc/x", "/media/a\\..\\x", "a/..\\x", "..\\x", "a\\../x"):
        assert lp(root, bad) is None, bad


def test_windows_forms(monkeypatch):
    monkeypatch.setattr(sync, "_flavour", lambda: ntpath)
    root = "Z:\\media"
    unc = "\\\\server\\share"
    assert lp(root, "Z:\\media\\Show\\a.mkv") == n("Z:\\media\\Show\\a.mkv")
    assert lp(root, "Z:/media//Show/./a.mkv") == n("Z:\\media\\Show\\a.mkv")            # mixed separators
    assert lp(root, "z:\\MEDIA\\Show\\a.mkv") == n("z:\\MEDIA\\Show\\a.mkv")            # case differences
    assert lp(root, "Z:\\media2\\a.mkv") is None                                     # a prefix is not a parent
    assert lp(root, "Z:foo") is None                                                 # drive-relative
    assert lp(root, "Z:media\\a.mkv") is None
    assert lp(root, unc + "\\a.mkv") is None                                         # UNC outside the roots
    assert lp(root, unc + "\\a.mkv", locations=[unc]) == n(unc + "\\a.mkv")
    assert lp(unc, "\\\\SERVER\\Share\\x\\a.mkv") == n("\\\\SERVER\\Share\\x\\a.mkv")   # UNC root, other case
    assert lp(root, "Z:\\media\\... \\a.mkv") is None                                # strips to a dot component
    assert lp(root, "Z:\\media\\a.mkv:stream") is None                               # alternate data stream
    assert lp(root, "Z:\\media\\Show \\a.mkv.") == n("Z:\\media\\Show \\a.mkv.")        # ordinary names are kept
    assert lp(root, "Show\\a.mkv") == n("Z:\\media\\Show\\a.mkv")                       # relative lives under the root


def test_posix_forms(monkeypatch):
    monkeypatch.setattr(sync, "_flavour", lambda: posixpath)
    assert lp("/media", "/media//Show/./a.mkv") == n("/media/Show/a.mkv")
    assert lp("/media", "/MEDIA/a.mkv") is None                                      # case matters on POSIX
    assert lp("/media", "/media2/a.mkv") is None
    assert lp("/media", "Z:foo") == n("/media/Z:foo")                                    # just a name here
    assert lp("/", "/anything/a.mkv") == n("/anything/a.mkv")
    assert lp("/media", "/other/a.mkv", locations=["/other/"]) == n("/other/a.mkv")
