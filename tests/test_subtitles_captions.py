"""The closed-caption reader: the command it builds, the safety of the `movie` graph, the link, and the text it returns."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from plexiac import settings
from plexiac.crawler.readers import READERS, ReadNow, ReadOpts
from plexiac.media import runner
from plexiac.subtitles import captions
from plexiac.subtitles.captions import (
    DEMUXERS,
    CaptionsError,
    build_command,
    filter_graph,
    merge_roll_up,
    read_captions,
)
from plexiac.subtitles.select import choose_track
from test_crawler_support import FakeDeps, add_item, add_library
from test_crawler_worker import make, running, states, until

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from generators.a53 import make_captioned, roll_up_script  # (the generators are shared with the container gate)

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg is not installed")


def can_link() -> bool:
    folder = tempfile.mkdtemp()
    try:
        os.symlink(__file__, os.path.join(folder, "l"))
        return True
    except OSError:
        return False
    finally:
        shutil.rmtree(folder, ignore_errors=True)


needs_link = pytest.mark.skipif(not can_link(), reason="this machine does not let a program make a symbolic link (a privilege on Windows)")
real = [needs_ffmpeg, needs_link]


def opts(**kw) -> ReadOpts:
    return ReadOpts(kw.get("readrate"), kw.get("timeout_s", 60.0), kw.get("threads", 1), kw.get("live"))


MKV = {"media": {"container": "mkv", "height": 1080}}

def test_the_reader_is_in_the_table_and_its_switch_is_available():
    assert READERS["captions"] is read_captions
    from plexiac.crawler.readers import readers_available
    assert "captions" in readers_available()


# ---- the command ---------------------------------------------------------------------------------------------------

def test_every_container_in_the_table_names_a_demuxer_on_the_media_list():
    on_list = set(runner.MEDIA_FORMATS.split(","))
    assert set(DEMUXERS.values()) <= on_list
    assert not set(DEMUXERS.values()) & {"hls", "concat", "dash", "image2", "sdp"}
    assert not set(DEMUXERS) & {"hls", "m3u8", "concat", "dash"}


def test_the_filter_command_forces_the_demuxer_and_the_protocol_whitelist():
    cmd = build_command("ffmpeg", "cc1234", "matroska", ReadNow(None, 2))
    graph = cmd[cmd.index("-i") + 1]
    assert graph == ("movie=cc1234:f=matroska:dec_threads=2:"
                     "format_opts='protocol_whitelist=file\\,pipe\\:format_whitelist=matroska'[out0+subcc]")
    assert cmd[cmd.index("-f") + 1] == "lavfi" and cmd[cmd.index("-i") - 1] == runner.SYNTHETIC_FORMATS
    assert "-readrate" not in cmd and cmd[cmd.index("-c:s") + 1] == "text"      # not srt: that leaks font markup
    assert cmd[cmd.index("-map") + 1] == "0:s:0" and cmd[-1] == "pipe:1"
    slow = build_command("ffmpeg", "cc1234", "matroska", ReadNow(2.0, 1))
    assert slow[slow.index("-readrate") + 1] == "2.0" and slow.index("-readrate") < slow.index("-i")
    assert "dec_threads=1:" in slow[slow.index("-i") + 1]


def test_a_demuxer_that_can_name_other_files_never_reaches_the_graph():
    for bad in ("hls", "concat", "dash", "image2", "sdp", "lavfi"):
        with pytest.raises(CaptionsError):
            filter_graph("cc1", bad, 1)


async def test_an_unknown_container_fails_with_a_plain_reason_and_starts_nothing(monkeypatch):
    started = []

    async def fake(*a, **k):
        started.append(a)
    monkeypatch.setattr(captions, "spawn_low_priority", fake)
    for media in ({"container": "m3u8", "height": 480}, {"container": "hls"}, {"container": None}, {}):
        with pytest.raises(CaptionsError, match="this kind of file"):
            await read_captions(None, Path("/m/a.bin"), {"media": media}, opts())
    assert started == []


async def test_a_picture_above_1080p_is_refused_before_any_process_starts(monkeypatch):
    async def fake(*a, **k):
        raise AssertionError("started")
    monkeypatch.setattr(captions, "spawn_low_priority", fake)
    with pytest.raises(CaptionsError, match="too large to decode"):
        await read_captions(None, Path("/m/a.mkv"), {"media": {"container": "mkv", "height": 2160}}, opts())


# ---- the text ------------------------------------------------------------------------------------------------------

ROLL_UP = (b"1\n00:00:00,834 --> 00:00:02,969\n( inaudible radio chatter )\n\n"
           b"2\n00:00:02,970 --> 00:00:04,338\n( inaudible radio chatter )\n>> Safety remains our number one\n\n"
           b"3\n00:00:04,339 --> 00:00:06,000\n>> Safety remains our number one\nthen the weather \n\n"
           b"4\n00:00:06,001 --> 00:00:07,000\nthen the weather\n\n")


def test_roll_up_repeats_are_merged():
    """The shape FFmpeg gives for roll-up captions: each cue repeats the line the cue before it ended with."""
    got = merge_roll_up(ROLL_UP).decode()
    assert got == ("1\n00:00:00,834 --> 00:00:02,969\n( inaudible radio chatter )\n\n"
                   "2\n00:00:02,970 --> 00:00:04,338\n>> Safety remains our number one\n\n"
                   "3\n00:00:04,339 --> 00:00:07,000\nthen the weather\n\n")
    assert merge_roll_up(b"") == b""


def test_three_line_roll_up_repeats_are_merged():
    """RU3: each cue shows the last three lines, so a cue repeats the TWO lines the cue before it ended with."""
    def cue(n, *lines):
        return f"{n}\n00:00:0{n},000 --> 00:00:0{n},900\n" + "\n".join(lines) + "\n\n"
    srt = (cue(1, "ONE") + cue(2, "ONE", "TWO") + cue(3, "ONE", "TWO", "THREE") + cue(4, "TWO", "THREE", "FOUR")).encode()
    text = merge_roll_up(srt).decode()
    for word in ("ONE", "TWO", "THREE", "FOUR"):
        assert text.count(word) == 1, text


def test_a_line_that_is_said_again_later_is_kept():
    srt = (b"1\n00:00:00,000 --> 00:00:01,000\nYES\n\n2\n00:00:01,000 --> 00:00:02,000\nNO\n\n"
           b"3\n00:00:03,000 --> 00:00:04,000\nYES\n\n")
    assert merge_roll_up(srt).decode().count("YES") == 2


# ---- the process, with a fake start --------------------------------------------------------------------------------

class Once:
    """A pipe that gives its bytes and then ends."""

    def __init__(self, data):
        self.data = data

    async def read(self, n=-1):
        data, self.data = self.data, b""
        return data


class FakeProc:
    def __init__(self, out=b"", code=0, hang=False):
        self.out, self.returncode, self.hang, self.killed, self.pid = out, code, hang, False, 1
        self.stderr = Once(b"boom")
        self.stdin = None           # piped input is not used, as with a real Process started without it

    @property
    def stdout(self):
        return self

    async def read(self, n=-1):
        while self.hang and not self.killed:
            await asyncio.sleep(0.01)
        return self.out

    async def wait(self):
        return self.returncode

    def kill(self):
        self.killed = True


@pytest.fixture
def fake_start(monkeypatch, tmp_path):
    state = type("S", (), {})()
    state.runs, state.procs, state.links = [], [], []
    state.make = lambda: FakeProc(ROLL_UP)

    async def start(*argv, **kw):
        state.runs.append((argv, kw))
        state.links.append(Path(kw["cwd"]))
        assert os.path.lexists(Path(kw["cwd"]) / argv[argv.index("-i") + 1].split(":")[0].removeprefix("movie="))
        proc = state.make()
        state.procs.append(proc)
        return proc
    monkeypatch.setattr(captions, "spawn_low_priority", start)
    monkeypatch.setattr(captions, "POLL_S", 0.05)
    monkeypatch.setattr(captions.shutil, "which", lambda name: "ffmpeg")
    return state


@needs_link
async def test_a_path_with_colons_commas_quotes_and_brackets_is_opened_through_a_link(fake_start, tmp_path):
    odd = tmp_path / "Show: A, B 'x' [1];2.mkv"
    odd.write_bytes(b"x")
    out = await read_captions(None, odd, MKV, opts())
    argv, kw = fake_start.runs[0]
    graph = argv[argv.index("-i") + 1]
    assert "Show" not in " ".join(argv) and str(tmp_path) not in " ".join(argv)       # the real path is never in the command
    assert graph.startswith("movie=cc") and ":" not in graph.split(":f=")[0].removeprefix("movie=")
    assert Path(kw["cwd"]).parent != tmp_path and tmp_path not in Path(kw["cwd"]).parents
    assert out.startswith(b"1\n")


@needs_link
@pytest.mark.parametrize("how", ["success", "failure", "cancel", "timeout"])
async def test_the_link_is_removed_on_success_failure_and_cancel(fake_start, tmp_path, how):
    media = tmp_path / "a.mkv"
    media.write_bytes(b"x")
    if how == "failure":
        fake_start.make = lambda: FakeProc(b"", code=1)
    if how in ("cancel", "timeout"):
        fake_start.make = lambda: FakeProc(hang=True)
    task = asyncio.ensure_future(read_captions(None, media, MKV, opts(timeout_s=0.2 if how == "timeout" else 60)))
    if how == "cancel":
        await asyncio.sleep(0.1)
        task.cancel()
    if how == "success":
        await task
    else:
        with pytest.raises((CaptionsError, TimeoutError, asyncio.CancelledError)):
            await task
    assert fake_start.links and not any(p.exists() for p in fake_start.links)
    assert all(p.killed for p in fake_start.procs) or how in ("success", "failure")
    assert media.read_bytes() == b"x"                                                  # the media file is untouched


async def test_a_link_that_cannot_be_made_is_a_plain_failure_that_starts_nothing(monkeypatch, tmp_path):
    started = []

    async def fake(*a, **k):
        started.append(a)
    monkeypatch.setattr(captions, "spawn_low_priority", fake)
    monkeypatch.setattr(captions.shutil, "which", lambda name: "ffmpeg")

    def refuse(*a, **k):
        raise PermissionError(1314, "A required privilege is not held")
    monkeypatch.setattr(captions.os, "symlink", refuse)
    leftovers = set(Path(tempfile.gettempdir()).glob("plexiac-cc-*"))
    with pytest.raises(CaptionsError, match="Could not open the file"):
        await read_captions(None, tmp_path / "a.mkv", MKV, opts())
    assert started == [] and set(Path(tempfile.gettempdir()).glob("plexiac-cc-*")) == leftovers


@needs_link
async def test_a_reader_that_is_slowed_while_it_runs_starts_again_at_the_slower_pace(fake_start, tmp_path):
    media = tmp_path / "a.mkv"
    media.write_bytes(b"x")
    paces = [ReadNow(None, 2)]
    fake_start.make = lambda: FakeProc(hang=len(fake_start.procs) == 0) if len(fake_start.procs) == 0 else FakeProc(ROLL_UP)

    def live() -> ReadNow:
        if fake_start.procs:
            paces[0] = ReadNow(2.0, 1)
        return paces[0]
    await read_captions(None, media, MKV, opts(live=live, threads=2))
    assert len(fake_start.runs) == 2
    first, second = (a[0] for a in fake_start.runs)
    assert "-readrate" not in first and "dec_threads=2" in " ".join(first)
    assert second[second.index("-readrate") + 1] == "2.0" and "dec_threads=1" in " ".join(second)
    assert fake_start.procs[0].killed


async def test_a_run_goes_through_the_low_priority_helper_with_pipes(monkeypatch, fake_start):
    assert captions.spawn_low_priority is not runner.spawn_low_priority      # (replaced by the fixture)
    assert "spawn_low_priority" in Path(captions.__file__).read_text(encoding="utf-8")
    assert "create_subprocess" not in Path(captions.__file__).read_text(encoding="utf-8")


# ---- the title that has captions and nothing else --------------------------------------------------------------------

def test_a_title_with_a_text_track_never_uses_captions():
    from plexiac.models import SubtitleTrack
    track = SubtitleTrack(key="/k/1", index=2, codec="srt", language="eng", forced=False, hearing_impaired=False, title=None, stream_id="1", external=False)
    choice = choose_track([track], has_closed_captions=True)
    assert choice.state == "api" and choice.reader is None


async def test_a_captions_only_title_is_read_when_the_setting_is_on(con, tmp_path, monkeypatch):
    """Before this reader the title kept `captions` with no way to read it; now its job runs and it ends `indexed`."""
    lib = add_library(con)
    item = add_item(con, lib, "Recording", lane="captions", state="captions", file="/m/a.mkv")
    con.execute("UPDATE item SET media = ?, sub_detail = ? WHERE id = ?",
                (json.dumps({"file": "/m/a.mkv", **MKV["media"]}),
                 json.dumps({"state": "captions", "reader": "captions", "track": None}), item))
    seen = []

    async def reader(deps, path, track, o):
        seen.append(track)
        return b"srt"
    monkeypatch.setitem(READERS, "captions", reader)
    settings.set(con, "read_captions", True)
    fake = FakeDeps()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await until(lambda: fake.indexed == [item])
    assert states(tmp_path / "plexiac.db", "item", "sub_state")[item] == "indexed"
    assert states(tmp_path / "plexiac.db", "item", "sub_source")[item] == "captions"
    assert seen[0]["media"]["container"] == "mkv"          # the reader is handed the container and the height


def test_the_switch_is_usable_now_that_the_reader_exists(con):
    settings.set(con, "read_captions", True)
    assert settings.get(con, "read_captions") is True
    settings.set(con, "read_captions", False)


# ---- the real FFmpeg -------------------------------------------------------------------------------------------------

@pytest.fixture
def clip(tmp_path):
    return make_captioned(FFMPEG, tmp_path / "cc.m2v", roll_up_script(["PLEASE CLOSE THE WINDOW", "THE LIBRARY OPENS MONDAY"], 45), seconds=4)


@pytest.mark.parametrize("pace", [ReadNow(None, 1), ReadNow(50.0, 2)])
@pytest.mark.ffmpeg
class TestRealFfmpeg:
    pytestmark = real

    async def test_real_ffmpeg_reads_generated_a53_captions(self, clip, tmp_path, pace):
        media = tmp_path / "Show: 1, 'x' [a].m2v"
        shutil.copy(clip, media)
        srt = await read_captions(None, media, {"media": {"container": "m2v", "height": 64}},
                                  opts(live=lambda: pace, readrate=pace.readrate, threads=pace.threads))
        text = srt.decode()
        assert "PLEASE CLOSE THE WINDOW" in text and "THE LIBRARY OPENS MONDAY" in text
        assert text.count("PLEASE CLOSE THE WINDOW") == 1                       # the roll-up repeat was merged
        assert "<font" not in text and "{\\an" not in text          # plain text, no markup


@pytest.mark.ffmpeg
class TestRealFfmpegRefusesPlaylists:
    pytestmark = needs_ffmpeg

    @pytest.fixture
    def trap(self, tmp_path):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(8)
        hits = []

        def serve():
            while True:
                try:
                    conn, _ = sock.accept()
                except OSError:
                    return
                hits.append(1)
                conn.close()
        threading.Thread(target=serve, daemon=True).start()
        port = sock.getsockname()[1]
        secret = make_captioned(FFMPEG, tmp_path / "secret.m2v", roll_up_script(["SECRET WORDS"], 45), seconds=2)
        head = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXTINF:1.0,\n"
        files = {
            "concat.mkv": f"ffconcat version 1.0\nfile '{secret.as_posix()}'\n",
            "concat_http.mkv": f"ffconcat version 1.0\nfile 'http://127.0.0.1:{port}/x.ts'\n",
            # The one FFmpeg follows with no protection: a relative entry is read from the folder the opened name is in.
            "concat_rel.mkv": "ffconcat version 1.0\nfile 'secret.m2v'\n",
            "list.m3u8": f"{head}file:///{secret.as_posix().lstrip('/')}\n#EXT-X-ENDLIST\n",
            "list_http.mp4": f"{head}http://127.0.0.1:{port}/x.ts\n#EXT-X-ENDLIST\n",
            "list.ts": f"{head}file:///{secret.as_posix().lstrip('/')}\n#EXT-X-ENDLIST\n",
        }
        for name, body in files.items():
            (tmp_path / name).write_text(body)
        yield tmp_path, hits
        sock.close()

    @pytest.fixture
    def copies(self, trap, monkeypatch):
        """The reader opens the media through a link in its own private folder. A relative entry in a script is read
        from the folder the opened name is in, so the link is a copy and the file it names sits beside it: the same
        bare names the reader uses, with the secret within reach."""
        folder, _ = trap

        def copy_instead(src, dst):
            shutil.copy(src, dst)
            shutil.copy(folder / "secret.m2v", Path(dst).parent / "secret.m2v")
        monkeypatch.setattr(captions.os, "symlink", copy_instead)
        return folder

    @pytest.mark.parametrize("name,container", [("concat.mkv", "mkv"), ("concat_http.mkv", "mkv"), ("concat_rel.mkv", "mkv"),
                                                 ("list.m3u8", "mkv"), ("list_http.mp4", "mp4"), ("list.ts", "ts")])
    async def test_a_concat_script_or_playlist_renamed_to_a_video_is_refused(self, trap, copies, name, container):
        folder, hits = trap
        with pytest.raises(CaptionsError):
            out = await read_captions(None, folder / name, {"media": {"container": container, "height": 64}}, opts())
            assert b"SECRET" not in out
        await asyncio.sleep(0.2)
        assert hits == [], "FFmpeg connected to the address named in the file"

    async def test_the_attack_file_is_followed_when_the_graph_is_not_protected(self, trap, copies, monkeypatch):
        """The control: without the forced demuxer and the whitelists FFmpeg reads the file the script names. Without
        this, the refusals above could be FFmpeg's own and prove nothing about the graph."""
        folder, _ = trap
        monkeypatch.setattr(captions, "filter_graph", lambda link, demuxer, threads: f"movie={link}:dec_threads=1[out0+subcc]")
        out = await read_captions(None, folder / "concat_rel.mkv", {"media": {"container": "mkv", "height": 64}}, opts())
        assert b"SECRET" in out

    async def test_a_graph_without_the_forced_demuxer_and_the_whitelists_is_followed(self, trap, copies, monkeypatch):
        """Made from what `filter_graph` returns, so a change to the builder that has the same effect shows here: the
        same attack file is then followed."""
        folder, _ = trap
        real_graph = captions.filter_graph

        def damaged(link, demuxer, threads):
            graph = re.sub(r":format_opts='[^']*'", "", real_graph(link, demuxer, threads).replace(f":f={demuxer}", ""))
            assert graph != real_graph(link, demuxer, threads)
            return graph
        monkeypatch.setattr(captions, "filter_graph", damaged)
        try:
            out = await read_captions(None, folder / "concat_rel.mkv", {"media": {"container": "mkv", "height": 64}}, opts())
        except CaptionsError as err:
            pytest.fail(f"the file was refused without the protection, so this graph proves nothing: {err}")
        assert b"SECRET" in out

    async def test_the_shipped_whitelists_hold_on_their_own_when_the_demuxer_is_wrong(self, trap):
        """Defence in depth: the graph the builder returns, with only the forced demuxer swapped for a playlist one, is
        still held to the format whitelist."""
        folder, _hits = trap
        link_folder = Path(tempfile.mkdtemp())
        try:
            (link_folder / "script.mkv").write_text("ffconcat version 1.0\nfile 'secret.m2v'\n")
            shutil.copy(folder / "secret.m2v", link_folder / "secret.m2v")      # the file the script names, next to it
            shutil.copy(link_folder / "script.mkv", link_folder / "cc1")
            graph = filter_graph("cc1", "matroska", 1).replace(":f=matroska:", ":f=concat:")
            assert "f=concat" in graph and "format_whitelist=matroska" in graph
            cmd = runner.ffmpeg_argv(FFMPEG, ["-f", "lavfi", "-i", graph, "-map", "0:s:0", "-c:s", "text", "-f", "srt", "pipe:1"])
            proc = await asyncio.create_subprocess_exec(*cmd, cwd=link_folder, stdin=asyncio.subprocess.DEVNULL,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await proc.communicate()
        finally:
            shutil.rmtree(link_folder, ignore_errors=True)
        assert proc.returncode != 0 and b"SECRET" not in out
        assert b"not on whitelist" in err, err


def test_real_tests_are_not_skipped_on_linux_ci():
    """On a Linux runner a link can always be made and ffmpeg is installed by the workflow, so nothing above is skipped."""
    if sys.platform.startswith("linux") and os.environ.get("CI"):
        assert FFMPEG is not None and can_link()
