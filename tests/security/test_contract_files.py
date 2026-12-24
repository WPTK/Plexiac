"""Security contract, source side: scans of `src/plexiac` and checks on what the app writes, opens and sends.

Each test backs a row in docs/qa/THREAT_MODEL.md or docs/qa/INVARIANTS.md.
"""
from __future__ import annotations

import ast
import inspect
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

import httpx
import pytest
from write_scan import scan, scan_source

import plexiac
from plexiac.config import Config
from plexiac.media import chains, clip
from plexiac.media import runner as runner_module
from plexiac.plex import connection
from plexiac.subtitles import extract
from plexiac.web.app import create_app
from test_ffmpeg_contract import built_commands
from test_web_api import FakeCrawler, FakeSearcher

PACKAGE = Path(plexiac.__file__).parent
STATIC = PACKAGE / "web" / "static"
ROOT = PACKAGE.parents[1]

_DATA = "under the data folder"
_TMP = "the scratch folder under the data folder"
# (file, function, kind, the call as `ast.unparse` writes it) -> why it is safe. A new or changed call fails the test until
# someone reviews its target (it must never be under the media folder) and adds the exact text here.
WRITE_ALLOWLIST: dict[tuple[str, str, str, str], str] = {
    ('db.py', 'open_database', '.mkdir',
     'Path(path).parent.mkdir(parents=True, exist_ok=True)'): 'creates the folder of the database file, under the data folder',
    ('demo.py', '_from_dir', '.mkdir',
     'folder.mkdir(parents=True, exist_ok=True)'): 'demo builder, inside the data folder',
    ('demo.py', '_make_file', '.unlink',
     'out.unlink(missing_ok=True)'): 'demo builder, inside the data folder',
    ('demo.py', '_place', '.unlink',
     'target.unlink(missing_ok=True)'): 'demo builder, inside the data folder',
    ('demo.py', '_place', 'os.link',
     'os.link(video, target)'): 'demo builder: a hard link of a demo clip, inside the data folder',
    ('demo.py', '_place', 'shutil.copy2',
     'shutil.copy2(video, target)'): 'demo builder: a copy of a demo clip, inside the data folder',
    ('demo.py', 'build', '.mkdir',
     'data.mkdir(parents=True, exist_ok=True)'): 'demo builder, inside the data folder',
    ('demo.py', 'build', '.mkdir',
     'folder.mkdir()'): 'demo builder, inside the data folder',
    ('demo.py', 'build', '.unlink',
     '(data / stale).unlink(missing_ok=True)'): 'demo builder, inside the data folder',
    ('demo.py', 'build', '.write_text',
     "(data / MARKER).write_text(json.dumps({'demo': True, 'media': str(folder), 'items': len(specs)}), encoding='utf-8')"): 'demo builder: subtitle files and a marker, inside the data folder',
    ('demo.py', 'build', '.write_text',
     "(folder / Path(spec.file).with_suffix('.srt')).write_text(srt(spec.cues), encoding='utf-8')"): 'demo builder: subtitle files and a marker, inside the data folder',
    ('demo.py', 'build', 'shutil.rmtree',
     "shutil.rmtree(data / 'cache', ignore_errors=True)"): 'demo builder: its own earlier output, inside the data folder',
    ('demo.py', 'build', 'shutil.rmtree',
     'shutil.rmtree(data / MEDIA_DIR, ignore_errors=True)'): 'demo builder: its own earlier output, inside the data folder',
    ('demo.py', 'build', 'shutil.rmtree',
     'shutil.rmtree(folder, ignore_errors=True)'): 'demo builder: its own earlier output, inside the data folder',
    ('media/cache.py', 'DiskCache.__init__', '.mkdir',
     'self.directory.mkdir(parents=True, exist_ok=True)'): 'the cache folder, under the data folder',
    ('media/cache.py', 'DiskCache._put', '.mkdir',
     'dest.parent.mkdir(parents=True, exist_ok=True)'): 'a cache sub-folder',
    ('media/cache.py', 'DiskCache._put', '.unlink',
     'temp.unlink(missing_ok=True)'): 'removes the temp name when the put fails',
    ('media/cache.py', 'DiskCache._put', '.write_bytes',
     'temp.write_bytes(data)'): 'a rendered picture into a temp name inside the cache',
    ('media/cache.py', 'DiskCache._put', 'os.replace',
     'os.replace(temp, dest)'): 'the temp name onto its final name inside the cache',
    ('media/cache.py', 'DiskCache._put', 'shutil.move',
     'shutil.move(data, temp)'): 'a finished render from the scratch folder into the cache',
    ('media/cache.py', 'DiskCache._remove', '.unlink',
     '(self.directory / relative).unlink(missing_ok=True)'): 'eviction of one cache entry (path built from the cache folder)',
    ('media/cache.py', 'DiskCache.reconcile', '.unlink',
     'path.unlink(missing_ok=True)'): 'removes cache files no row knows',
    ('media/clip.py', '_render', '.unlink',
     'out.unlink(missing_ok=True)'): 'removes a scratch output after a failed render',
    ('media/context.py', 'MediaContext.scratch', '.mkdir',
     'self.tmp_dir.mkdir(parents=True, exist_ok=True)'): 'the scratch folder, under the data folder',
    ('media/context.py', 'MediaContext.scratch', 'shutil.rmtree',
     'shutil.rmtree(path, ignore_errors=True)'): 'removes that scratch folder',
    ('media/context.py', 'MediaContext.scratch', 'tempfile.mkdtemp',
     "tempfile.mkdtemp(prefix='r-', dir=self.tmp_dir)"): 'one scratch folder per render, inside the scratch folder under the data folder',
    ('media/frames.py', '_produce', '.unlink',
     'out.unlink(missing_ok=True)'): 'removes a scratch output after a failed cut',
    ('media/frames.py', '_produce.decode', '.unlink',
     'out.unlink(missing_ok=True)'): 'removes the same scratch output before the processor decodes a cut again',
    ('media/history.py', 'delete', '.unlink',
     '_inside(cfg, rel).unlink(missing_ok=True)'): 'deletes one gallery file, path checked by _inside()',
    ('media/history.py', 'save', '.mkdir',
     'cfg.saved_dir.mkdir(parents=True, exist_ok=True)'): 'the saved-gallery folder, under the data folder',
    ('media/history.py', 'save', '.unlink',
     'path.unlink(missing_ok=True)'): 'removes pending files when the save fails',
    ('media/history.py', 'save', '.unlink',
     '_inside(cfg, rel).unlink(missing_ok=True)'): 'removes the files of the oldest entries to make room, path checked by _inside()',
    ('media/history.py', 'save', '.unlink',
     'pending.unlink(missing_ok=True)'): 'removes the pending copy when an identical piece already exists',
    ('media/history.py', 'save', '.unlink',
     'pending_thumb.unlink(missing_ok=True)'): 'removes the pending thumbnail (a .pending- name in the saved folder) when it would take the piece over the limit, or an identical piece already exists',
    ('media/history.py', 'save', '.write_bytes',
     'pending.write_bytes(data)'): 'a gallery file into a pending name',
    ('media/history.py', 'save', 'os.replace',
     'os.replace(pending, final[-1])'): 'the pending name onto the final name',
    ('media/history.py', 'save', 'os.replace',
     'os.replace(pending_thumb, final[-1])'): 'the pending name onto the final name',
    ('media/history.py', 'save', 'shutil.copyfile',
     'shutil.copyfile(data, pending)'): 'a finished render from the cache into a pending name',
    ('subtitles/ocr.py', '_recognise_batch', '.write_text',
     "listing.write_text('\\n'.join(names) + '\\n', encoding='utf-8')"): 'the list of crop names for one Tesseract run, in the private temporary folder of the batch',
    ('subtitles/ocr.py', '_scratch', 'shutil.rmtree',
     'shutil.rmtree(folder, ignore_errors=True)'): 'removes the private temporary folder of one batch (crops and list file)',
    ('subtitles/ocr.py', '_scratch', 'tempfile.mkdtemp',
     "tempfile.mkdtemp(prefix='ocr-')"): 'one private temporary folder per batch of crops, in the system temporary folder, never beside the media',
    ('startup.py', 'check_folder', '.mkdir',
     'folder.mkdir()'): 'creates the data folder and its three sub-folders at start',
    ('startup.py', 'check_folder', '.unlink',
     'probe.unlink()'): 'removes that probe file',
    ('startup.py', 'check_folder', '.write_bytes',
     "probe.write_bytes(b'x')"): 'a probe file in the data folder, removed at once',
    ('subtitles/captions.py', 'read_captions', '.unlink',
     'link.unlink()'): 'removes the random-name link the caption reader made in its own private temporary folder',
    ('subtitles/captions.py', 'read_captions', 'os.symlink',
     'os.symlink(path, link)'): 'makes a link TO the media file inside a private temporary folder; the media folder is never written',
    ('subtitles/captions.py', 'read_captions', 'shutil.rmtree',
     'shutil.rmtree(folder, ignore_errors=True)'): 'removes that private temporary folder (a folder made by mkdtemp, never the media folder)',
    ('subtitles/captions.py', 'read_captions', 'tempfile.mkdtemp',
     "tempfile.mkdtemp(prefix='plexiac-cc-')"): 'a private (owner only) folder in the system temporary folder, for the link',
    ('web/api_media.py', '_save_upload_gated', '.mkdir',
     'cfg.saved_dir.mkdir(parents=True, exist_ok=True)'): 'the saved-gallery folder',
    ('web/api_media.py', '_save_upload_gated', '.unlink',
     'pending.unlink(missing_ok=True)'): 'removes the pending upload when the save fails',
    ('web/api_media.py', '_spool_to_file', 'open-write',
     "target.open('wb')"): 'spools an upload into the scratch folder',
    ('web/media_wiring.py', 'clean_pending', '.unlink',
     'child.unlink()'): 'start-up clean-up of pending gallery files',
    ('web/media_wiring.py', 'clean_scratch', '.unlink',
     'child.unlink()'): 'start-up clean-up of the scratch folder',
    ('web/media_wiring.py', 'clean_scratch', 'shutil.rmtree',
     'shutil.rmtree(child, ignore_errors=True)'): 'start-up clean-up of the scratch folder',
}


# Entries that appear more than once in the tree: the key, then how many times. Every other entry counts once.
WRITE_COUNTS: dict[tuple[str, str, str, str], int] = {
    ('media/history.py', 'save', '.unlink', 'pending_thumb.unlink(missing_ok=True)'): 2,
}


def _listed() -> Counter:
    return Counter({k: WRITE_COUNTS.get(k, 1) for k in WRITE_ALLOWLIST})


def _unreviewed(found, listed: Counter | None = None) -> list[tuple[str, str, str, str]]:
    """Calls the tree has more times than the list allows (a new call, a changed call, or an extra identical call)."""
    return sorted((Counter(found) - (_listed() if listed is None else listed)).elements())


def _stale(found, listed: Counter | None = None) -> list[tuple[str, str, str, str]]:
    """Listed calls the tree no longer has, as many times as the list claims."""
    return sorted(((_listed() if listed is None else listed) - Counter(found)).elements())


def test_every_call_that_writes_or_deletes_is_a_reviewed_site() -> None:
    found = scan(PACKAGE)
    assert not _unreviewed(found), (
        "new or changed write, move or delete calls; check the target cannot be under the media folder, "
        f"then list the exact call: {_unreviewed(found)}")
    assert not _stale(found), f"allowlist entries that no longer exist (or are listed too often); fix the list: {_stale(found)}"


def test_an_extra_identical_call_is_unreviewed_and_an_over_counted_entry_is_stale() -> None:
    source = "def f(p):\n    p.unlink()\n    p.unlink()"
    key = ("m.py", "f", ".unlink", "p.unlink()")
    found = scan_source(source)
    assert found == [key, key]
    assert _unreviewed(found, Counter({key: 1})) == [key]
    assert not _unreviewed(found, Counter({key: 2}))
    assert _stale(scan_source("def f(p):\n    p.unlink()"), Counter({key: 2})) == [key]


def test_a_second_write_inside_an_already_listed_function_is_not_reviewed() -> None:
    """The case a reviewer proved against the first version: one more unlink inside `history.delete`."""
    listed = next(k for k in WRITE_ALLOWLIST if k[:2] == ("media/history.py", "delete"))
    victim = '(cfg.media_root / "victim.mkv").unlink()'
    assert not _unreviewed(scan_source(f"def delete(cfg, rel):\n    {listed[3]}\n", "media/history.py"))
    found = scan_source(f"def delete(cfg, rel):\n    {listed[3]}\n    {victim}\n", "media/history.py")
    assert _unreviewed(found) == [("media/history.py", "delete", ".unlink", "(cfg.media_root / 'victim.mkv').unlink()")]
    changed = scan_source("def delete(cfg, rel):\n    _inside(cfg, rel).unlink()\n", "media/history.py")
    assert _unreviewed(changed), "an edited call must fail until its new text is listed"


@pytest.mark.parametrize(("source", "kinds"), [
    ("import os\ndef f(p):\n    os.remove(p)\n", ["os.remove"]),
    ("from os import remove\ndef f(p):\n    remove(p)\n", ["os.remove"]),
    ("from os import unlink as gone\ndef f(p):\n    gone(p)\n", ["os.unlink"]),
    ("from os import rename, replace, rmdir\ndef f(a, b):\n    rename(a, b)\n    replace(a, b)\n    rmdir(a)\n",
     ["os.rename", "os.replace", "os.rmdir"]),
    ("import os as o\ndef f(p):\n    o.remove(p)\n", ["os.remove"]),
    ("import shutil\ndef f(a, b):\n    shutil.move(a, b)\n", ["shutil.move"]),
    ("from shutil import move\ndef f(a, b):\n    move(a, b)\n", ["shutil.move"]),
    ("from shutil import rmtree as wipe\ndef f(a):\n    wipe(a)\n", ["shutil.rmtree"]),
    ("import shutil as sh\ndef f(a, b):\n    sh.copyfile(a, b)\n", ["shutil.copyfile"]),
    ("import os\ndef f(p):\n    os.open(p, os.O_WRONLY | os.O_CREAT)\n", ["os.open"]),
    ("import os\ndef f(p):\n    os.open(p, os.O_RDWR)\n", ["os.open"]),
    ("import os\ndef f(p, flags):\n    os.open(p, flags)\n", ["os.open"]),
    ("import os\ndef f(p):\n    os.open(p, 65)\n", ["os.open"]),
    ("from os import open as raw\ndef f(p):\n    raw(p, 65)\n", ["os.open"]),
    ("from pathlib import Path\ndef f(a, b):\n    Path(a).replace(b)\n", [".replace"]),
    ("def f(a, b):\n    a.rename(b)\n", [".rename"]),
    ("def f(a):\n    a.touch()\n", [".touch"]),
    ("def f(p, mode):\n    open(p, mode)\n", ["open-write"]),
    ("def f(p, mode):\n    open(p, mode=mode)\n", ["open-write"]),
    ("def f(p, mode):\n    p.open(mode=mode)\n", ["open-write"]),
    ("def f(p, mode):\n    p.open(mode)\n", ["open-write"]),
    ("def f(self, mode):\n    self.target.open(mode)\n", ["open-write"]),
    ("import io\ndef f(p):\n    io.open(p, 'wb')\n", ["open-write"]),
    ("def f(p):\n    open(p, 'w')\n    p.open('a')\n    open(p, mode='r+')\n", ["open-write"] * 3),
    ("import tempfile\nfrom tempfile import mkstemp\ndef f():\n    tempfile.mkdtemp()\n    mkstemp()\n",
     ["tempfile.mkdtemp", "tempfile.mkstemp"]),
])
def test_the_scan_sees_each_form_of_a_write(source: str, kinds: list[str]) -> None:
    assert sorted(k for _, _, k, _ in scan_source(source)) == sorted(kinds)


@pytest.mark.parametrize("source", [
    "import os\ndef f(p):\n    os.open(p, os.O_RDONLY)\n    os.open(p, os.O_RDONLY | os.O_CLOEXEC)\n    os.open(p)\n",
    "def f(s):\n    s.replace('a', 'b')\n    s.replace('a', 'b', 1)\n    s.replace(old='a', new='b')\n",
    "def f(p):\n    open(p)\n    open(p, 'rb')\n    open(p, mode='r')\n    p.read_text()\n    p.open('rb')\n    p.exists()\n",
    "from PIL import Image\ndef f(p):\n    Image.open(p)\n",
    "from PIL import Image\ndef f(p, mode):\n    Image.open(p, mode)\n",
    "import gzip\ndef f(p, mode):\n    gzip.open(p, mode)\n",
    "import os\ndef f(p):\n    os.path.join(p, 'x')\n    os.getcwd()\n    os.listdir(p)\n",
    "from os import path, listdir\ndef f(p):\n    path.exists(p)\n    listdir(p)\n",
])
def test_the_scan_ignores_reads(source: str) -> None:
    assert scan_source(source) == []


def test_the_scan_keys_each_call_by_its_text_and_scope(tmp_path: Path) -> None:
    (tmp_path / "bad.py").write_text(
        "import os, shutil\nfrom pathlib import Path\n"
        "class K:\n    def a(self, p):\n        open(p, 'wb')\n        Path(p).write_text('x')\n        p.unlink()\n"
        "        os.remove(p)\n        shutil.rmtree(p)\n        p.read_text()\n", encoding="utf-8")
    assert sorted(scan(tmp_path)) == sorted([
        ("bad.py", "K.a", "open-write", "open(p, 'wb')"), ("bad.py", "K.a", ".write_text", "Path(p).write_text('x')"),
        ("bad.py", "K.a", ".unlink", "p.unlink()"), ("bad.py", "K.a", "os.remove", "os.remove(p)"),
        ("bad.py", "K.a", "shutil.rmtree", "shutil.rmtree(p)")])


def test_nothing_in_the_package_opens_the_plex_database_or_any_other_sqlite_file() -> None:
    for path in sorted(PACKAGE.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(PACKAGE).as_posix()
        assert "com.plexapp" not in text, rel
        assert "Plug-in Support" not in text and "Plex Media Server" not in text, rel
        if rel != "db.py":
            assert "sqlite3.connect" not in text, f"{rel} opens a database without going through plexiac.db"


@pytest.mark.ffmpeg
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_cutting_a_still_leaves_the_media_folder_exactly_as_it_was(tmp_path: Path) -> None:
    media = tmp_path / "media"
    media.mkdir()
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
                    "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(media / "a.mp4")],
                   check=True)

    def listing() -> list[tuple]:
        return sorted((p.relative_to(media).as_posix(), p.stat().st_size, p.stat().st_mtime_ns) for p in media.rglob("*"))

    before = listing()
    cfg = Config(tmp_path / "data", media, "127.0.0.1", 0)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    async with app.router.lifespan_context(app):
        import json
        con = app.state.con
        con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Generated', 'movie')")
        item = con.execute("INSERT INTO item(rating_key, library_id, kind, title, duration_ms, media) "
                           "VALUES ('k', 1, 'movie', 'T', 4000, ?)", (json.dumps({"file": str(media / "a.mp4")}),)).lastrowid
        con.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=60) as c:
            r = await c.get("/api/frame", params={"item": item, "t": 1000, "h": 120})
            assert r.status_code == 200
            assert (await c.post("/api/clip", json={"item": item, "start": 500, "end": 1500, "format": "mp4"})).status_code in (
                200, 422)
    assert listing() == before


# FFmpeg ---------------------------------------------------------------------------------------------------------

def test_every_argv_builder_is_exercised_by_the_whitelist_test() -> None:
    """Builders are found by introspection, so one added later cannot be forgotten: the whitelist test must call it."""
    builders = {f"{m.__name__.rsplit('.', 1)[1]}.{n}" for m in (chains, clip) for n, f in inspect.getmembers(m, inspect.isfunction)
                if n.endswith("_cmd") and f.__module__ == m.__name__}
    assert builders >= {"chains.still_cmd", "clip.mp4_cmd", "clip.webp_cmd", "clip.gif_palette_cmd", "clip.gif_render_cmd"}
    exercised = inspect.getsource(built_commands)
    missing = sorted(b for b in builders if f"{b.replace('.', '.', 1)}(" not in exercised)
    assert not missing, f"argv builders that test_ffmpeg_contract.built_commands does not call: {missing}"
    assert extract.build_command("ffmpeg", Path("/m/a.mkv"), 1, None).count("-i") == 1
    assert extract.build_command("ffmpeg", Path("/m/a.mkv"), 1, None, container="mpegts").count("-i") == 1


def test_only_known_modules_write_an_input_flag() -> None:
    """A module that builds `-i` for the first time has to be added to the contract by hand."""
    known = {"media/chains.py", "media/clip.py", "media/probe.py", "media/selftest.py", "media/runner.py",
             "subtitles/extract.py", "subtitles/captions.py", "subtitles/ocr.py", "subtitles/speech.py",
             "subtitles/streams.py", "demo.py"}
    flag = re.compile(r"""["']-i["']|["']-["']\s*\+\s*["']i["']|\bf["']-\{?i""")
    holders = {p.relative_to(PACKAGE).as_posix() for p in PACKAGE.rglob("*.py") if flag.search(p.read_text(encoding="utf-8"))}
    assert flag.search("['-i', x]") and flag.search('["-i"]') and flag.search('"-" + "i"')
    assert holders <= known, sorted(holders - known)


def test_the_guard_puts_both_whitelists_before_every_input_it_is_given() -> None:
    args = ["-i", "a.mkv", "-i", "b.mkv", "-f", "lavfi", "-i", "color=c=red", "-i", "p.png", "o.jpg"]
    for argv in (runner_module.ffmpeg_argv("ffmpeg", args), runner_module.ffprobe_argv("ffprobe", args)):
        for i, a in enumerate(argv):
            if a == "-i":
                assert argv[i - 4:i - 2] == ["-protocol_whitelist", "file,pipe"] and argv[i - 2] == "-format_whitelist"
    assert "http" not in runner_module.PROTOCOLS and "concat" not in runner_module.MEDIA_FORMATS.split(",")


# T10 -------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["http://192.0.2.10:32400", "https://plex.example", "  http://nas:32400/  ", "http://[2001:db8::1]:32400"])
def test_check_url_accepts_http_and_https_addresses_and_trims_the_slash(url: str) -> None:
    assert connection.check_url(url) == url.strip().rstrip("/")


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://192.0.2.10", "gopher://x", "javascript:alert(1)", "data:text/plain,x",
                                 "http://", "//host", "host:32400", "http://user:pw@192.0.2.10:32400", "http://host:99999",
                                 "http://host:abc", "", "   ", None, 5, ["http://a"]])
def test_check_url_refuses_other_schemes_credentials_and_bad_ports(url) -> None:
    with pytest.raises(ValueError, match=r"."):
        connection.check_url(url)


async def test_a_refused_address_causes_no_request_to_it(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def plex(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    cfg = Config(tmp_path / "data", tmp_path, "127.0.0.1", 0)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]),
                     plex_transport=httpx.MockTransport(plex), plextv_transport=httpx.MockTransport(plex))
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c):
        for url in ("file:///etc/passwd", "ftp://192.0.2.10", "http://user:pw@192.0.2.10:32400"):
            r = await c.post("/api/plex/server", json={"url": url, "token": "tok-0001"})
            assert r.status_code == 422 and r.json()["field"] == "url"
    assert seen == []


# T11 and the "nothing else leaves the machine" invariants ------------------------------------------------------------

HTTP_CLIENTS = {"httpx", "httpcore", "requests", "aiohttp", "urllib3", "http.client", "urllib.request", "socket", "ftplib", "smtplib",
                "telnetlib", "websockets", "websocket"}


def _imports(tree: ast.AST) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            out.add(node.module)
            out |= {f"{node.module}.{a.name}" for a in node.names}
    return out


# The Plex client, and the optional share-link upload with its time-limited transport (T19).
NETWORK_FILES = ("plex/", "media/links.py", "media/linknet.py")


def test_only_the_plex_package_and_the_link_upload_import_a_network_library() -> None:
    offenders = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        rel = path.relative_to(PACKAGE).as_posix()
        hit = sorted(i for i in _imports(ast.parse(path.read_text(encoding="utf-8"))) if i in HTTP_CLIENTS)
        if hit and not rel.startswith(NETWORK_FILES):
            offenders[rel] = hit
    assert not offenders, offenders


ALLOWED_URL_HOSTS = {"plex.tv", "app.plex.tv", "192.168.1.10", "host", "www.w3.org"}     # the rest are help-text placeholders
URL = re.compile(r"""https?://([A-Za-z0-9][A-Za-z0-9.\-]*)""")


def test_the_only_absolute_urls_in_the_package_and_its_assets_are_plex_tv() -> None:
    offenders = []
    for path in sorted(PACKAGE.rglob("*")):
        if not path.is_file() or path.suffix not in {".py", ".html", ".js", ".css", ".svg", ".json"}:
            continue
        if "vendor" in path.parts:
            continue
        for host in URL.findall(path.read_text(encoding="utf-8")):
            if host.lower() not in ALLOWED_URL_HOSTS:
                offenders.append((path.relative_to(PACKAGE).as_posix(), host))
    assert not offenders, offenders


def test_the_front_end_makes_no_request_to_another_origin() -> None:
    for path in sorted((STATIC / "js").glob("*.js")):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"""(?:fetch|open|import|EventSource|WebSocket|sendBeacon)\s*\(\s*[`"']\s*(?:https?:)?//""", text), path.name
        assert "navigator.sendBeacon" not in text and "XMLHttpRequest" not in text, path.name
    for path in sorted((STATIC / "css").glob("*.css")):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"""url\(\s*["']?(?:https?:)?//""", text) and "@import" not in text, path.name


# Product invariants -------------------------------------------------------------------------------------------------

def test_nothing_offers_play_in_plex() -> None:
    for path in sorted(PACKAGE.rglob("*")):
        if path.is_file() and path.suffix in {".py", ".html", ".js", ".css"} and "vendor" not in path.parts:
            text = path.read_text(encoding="utf-8").lower()
            assert "play in plex" not in text and "plex.tv/desktop" not in text and "app.plex.tv/desktop" not in text, path.name


def test_the_front_end_is_vendored_htmx_and_plain_modules_with_no_build_step() -> None:
    assert sorted(p.name for p in (STATIC / "vendor").iterdir()) == ["LICENSE-htmx.txt", "README.md", "htmx.min.js"]
    for name in ("package.json", "package-lock.json", "vite.config.js", "webpack.config.js", "tsconfig.json", "node_modules"):
        assert not (ROOT / name).exists(), name
    assert not list(STATIC.rglob("*.ts")) and not list(STATIC.rglob("*.jsx")) and not list(STATIC.rglob("*.map"))
    scripts = [t for p in (PACKAGE / "web" / "templates").glob("*.html") for t in re.findall(r"<script\b[^>]*>", p.read_text(encoding="utf-8"))]
    for tag in scripts:
        for framework in ("react", "vue", "angular", "svelte", "alpine", "jquery"):
            assert framework not in tag.lower(), tag
    for path in (STATIC / "js").glob("*.js"):
        assert not re.search(r"\brequire\(", path.read_text(encoding="utf-8")), path.name


def test_frames_are_cut_on_demand_and_the_crawler_never_starts_a_render() -> None:
    """The crawler reads subtitles. It must not import the picture pipeline, so nothing is pre-extracted."""
    for path in sorted((PACKAGE / "crawler").glob("*.py")) + sorted((PACKAGE / "index").glob("*.py")):
        imports = _imports(ast.parse(path.read_text(encoding="utf-8")))
        bad = sorted(i for i in imports if i in {"plexiac.media.chains", "plexiac.media.clip", "plexiac.media.frames",
                                                  "plexiac.media.cache", "plexiac.media.history"})
        assert not bad, (path.name, bad)


def test_the_package_writes_no_telemetry_hooks() -> None:
    for path in sorted(PACKAGE.rglob("*.py")):
        imports = _imports(ast.parse(path.read_text(encoding="utf-8")))
        bad = sorted(i for i in imports if i.split(".")[0] in {"sentry_sdk", "posthog", "mixpanel", "segment", "analytics",
                                                              "opentelemetry", "datadog", "newrelic", "rollbar", "amplitude"})
        assert not bad, (path.name, bad)
    assert sys.modules.get("plexiac") is plexiac


def test_the_attribution_check_flags_a_credit_line_and_the_tracked_files_are_clean() -> None:
    import importlib.util
    spec = importlib.util.spec_from_file_location("check_attribution_under_test", ROOT / "scripts" / "check_attribution.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    credit = "Co-" + "authored-by: " + "Cl" + "aude <noreply@" + "anth" + "ropic.com>"      # assembled: this file is scanned too
    assert module.findings("x", credit) and module.findings("x", "Generated " + "with " + "Chat" + "GPT")
    assert not module.findings("x", "A plain sentence about subtitles and FFmpeg.")
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("needs a git checkout")
    run = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_attribution.py")], cwd=ROOT, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr


def test_reindexing_an_item_keeps_exactly_one_search_document(con) -> None:
    from plexiac.index.sqlite_engine import SqliteTextIndex
    from test_index_support import add_item, add_library, index, say
    engine = SqliteTextIndex(con)
    item = add_item(con, add_library(con), "A Film")
    other = add_item(con, 1, "Another Film")
    for lines in (("one two", "three four"), ("one two", "three four", "five six"), ("seven",)):
        index(con, engine, item, say(*lines))
    index(con, engine, other, say("one two"))
    assert con.execute("SELECT count(*) FROM doc").fetchone()[0] == 2
    assert con.execute("SELECT count(*) FROM doc WHERE rowid = ?", (item,)).fetchone()[0] == 1
