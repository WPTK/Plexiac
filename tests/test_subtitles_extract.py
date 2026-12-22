from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from plexiac.media import runner
from plexiac.subtitles import extract
from plexiac.subtitles.extract import ExtractError, build_command, extract_embedded
from plexiac.subtitles.parse import parse

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def test_build_command_is_a_list_with_read_only_input():
    cmd = build_command("ffmpeg", Path("/media/a b.mkv"), 3, None)
    assert cmd == ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                   "-threads", "1", "-protocol_whitelist", "file,pipe", "-format_whitelist", runner.MEDIA_FORMATS,
                   "-i", str(Path("/media/a b.mkv")), "-map", "0:3", "-c:s", "srt",
                   "-threads", "1", "-filter_threads", "1", "-filter_complex_threads", "1", "-f", "srt", "pipe:1"]


def test_build_command_readrate_before_input():
    cmd = build_command("ffmpeg", Path("x.mkv"), 1, 16)
    assert cmd[cmd.index("-readrate") + 1] == "16"
    assert cmd.index("-readrate") < cmd.index("-i")


@pytest.fixture
def clip(tmp_path: Path) -> Path:
    media = tmp_path / "media"
    media.mkdir()
    srt = tmp_path / "in.srt"
    srt.write_text("1\n00:00:00,200 --> 00:00:01,000\nHello from the clip.\n\n2\n00:00:01,200 --> 00:00:01,900\nSecond cue.\n")
    out = media / "clip.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=2:r=5",
                    "-i", str(srt), "-map", "0:v", "-map", "1:0", "-c:v", "mpeg4", "-c:s", "srt", str(out)],
                   check=True)
    return out


@pytest.mark.ffmpeg
@needs_ffmpeg
async def test_extract_embedded_round_trip_writes_nothing(clip: Path):
    before = sorted(p.name for p in clip.parent.iterdir())
    data = await extract_embedded(clip, 1, readrate=None, timeout_s=30)
    assert [c.text for c in parse(data, "srt")] == ["Hello from the clip.", "Second cue."]
    assert sorted(p.name for p in clip.parent.iterdir()) == before


@pytest.mark.ffmpeg
@needs_ffmpeg
async def test_extract_embedded_missing_stream_raises(clip: Path):
    with pytest.raises(ExtractError):
        await extract_embedded(clip, 9, readrate=None, timeout_s=30)


@pytest.fixture
def slow_process(monkeypatch):
    """Replace ffmpeg by a process that sleeps; record the processes started."""
    started = []
    real = asyncio.create_subprocess_exec

    async def spawn(*args, **kw):
        proc = await real(sys.executable, "-c", "import time; time.sleep(60)", **kw)
        started.append(proc)
        return proc

    monkeypatch.setattr(extract.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(extract.asyncio, "create_subprocess_exec", spawn)
    return started


async def test_timeout_kills_the_process(slow_process):
    with pytest.raises(TimeoutError):
        await extract_embedded(Path("x.mkv"), 1, readrate=None, timeout_s=0.5)
    assert slow_process[0].returncode is not None


async def test_cancellation_kills_the_process(slow_process):
    task = asyncio.create_task(extract_embedded(Path("x.mkv"), 1, readrate=None, timeout_s=30))
    while not slow_process:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert slow_process[0].returncode is not None


async def test_missing_ffmpeg(monkeypatch):
    monkeypatch.setattr(extract.shutil, "which", lambda _: None)
    with pytest.raises(ExtractError, match="not found"):
        await extract_embedded(Path("x.mkv"), 1, readrate=None, timeout_s=1)


# The piped read ---------------------------------------------------------------------------------------------------

def _srt(path: Path, lines: list[tuple[str, str, str]]) -> Path:
    path.write_text("".join(f"{n}\n{a} --> {b}\n{t}\n\n" for n, (a, b, t) in enumerate(lines, 1)), encoding="utf-8")
    return path


@pytest.fixture
def multi(tmp_path: Path) -> Path:
    """A 60 second Matroska file with three subtitle tracks, each with a cue near the end."""
    media = tmp_path / "media"
    media.mkdir()
    tracks = [_srt(tmp_path / f"t{i}.srt", [("00:00:01,000", "00:00:02,000", f"Track {i} first."),
                                           ("00:00:57,000", "00:00:58,500", f"Track {i} last.")]) for i in range(3)]
    out = media / "multi.mkv"
    args = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=60:r=1"]
    for t in tracks:
        args += ["-i", str(t)]
    args += ["-map", "0:v", *[a for i in range(3) for a in ("-map", f"{i + 1}:0")], "-c:v", "mpeg4", "-c:s", "srt", str(out)]
    subprocess.run(args, check=True)
    return out


@pytest.fixture
def ts_clip(tmp_path: Path) -> Path:
    out = tmp_path / "clip.ts"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=3:r=5",
                    "-c:v", "mpeg2video", "-f", "mpegts", str(out)], check=True)
    return out


@pytest.fixture
def spy(monkeypatch):
    """Record the argument list and the stdin setting of every process started."""
    calls = []
    real = asyncio.create_subprocess_exec

    async def spawn(*args, **kw):
        calls.append((list(args), kw.get("stdin")))
        return await real(*args, **kw)

    monkeypatch.setattr(extract.asyncio, "create_subprocess_exec", spawn)
    return calls


async def _outcome(path: Path, index: int, piped: bool, monkeypatch) -> list[str] | str:
    monkeypatch.setattr(extract, "PIPED_READ", piped)
    try:
        return [c.text for c in parse(await extract_embedded(path, index, readrate=None, timeout_s=60), "srt")]
    except ExtractError:
        return "error"


def test_container_of_recognises_only_what_can_be_read_in_order():
    ts = bytes(([0x47] + [0] * 187) * 3)
    m2ts = bytes(([0, 0, 0, 0, 0x47] + [0] * 187) * 3)[:400]
    assert extract.container_of(b"\x1a\x45\xdf\xa3" + bytes(100)) == "matroska"
    assert extract.container_of(ts + bytes(20)) == "mpegts"
    assert extract.container_of(m2ts + bytes(20)) == "mpegts"
    assert extract.container_of(bytes(4) + b"ftypisom" + bytes(400)) is None   # MP4: index at the end
    assert extract.container_of(b"") is None


def test_build_command_piped_keeps_the_whitelists():
    cmd = build_command("ffmpeg", Path("/media/secret name.mkv"), 2, 8, container="matroska")
    assert cmd == ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-readrate", "8",
                   "-threads", "1", "-f", "matroska", "-protocol_whitelist", "file,pipe",
                   "-format_whitelist", runner.MEDIA_FORMATS, "-i", "pipe:0", "-map", "0:2", "-c:s", "srt",
                   "-threads", "1", "-filter_threads", "1", "-filter_complex_threads", "1", "-f", "srt", "pipe:1"]
    assert "secret" not in " ".join(cmd)


@pytest.mark.ffmpeg
@needs_ffmpeg
async def test_a_matroska_file_is_read_through_a_pipe_and_the_text_is_the_same(multi: Path, spy, monkeypatch):
    before = sorted(p.name for p in multi.parent.iterdir())
    for index in (1, 2, 3):
        spy.clear()
        piped = await _outcome(multi, index, True, monkeypatch)
        argv, stdin = spy[0]
        assert "pipe:0" in argv and str(multi) not in argv and stdin == asyncio.subprocess.PIPE and len(spy) == 1
        assert piped == [f"Track {index - 1} first.", f"Track {index - 1} last."]
        assert piped == await _outcome(multi, index, False, monkeypatch)
        assert str(multi) in spy[-1][0] and spy[-1][1] == asyncio.subprocess.DEVNULL
    assert sorted(p.name for p in multi.parent.iterdir()) == before


@pytest.mark.ffmpeg
@needs_ffmpeg
async def test_a_truncated_file_gives_the_same_result_piped_and_direct(multi: Path, tmp_path: Path, monkeypatch):
    cut = multi.parent / "cut.mkv"
    cut.write_bytes(multi.read_bytes()[: multi.stat().st_size // 2])
    for index in (1, 3):
        assert await _outcome(cut, index, True, monkeypatch) == await _outcome(cut, index, False, monkeypatch)


@pytest.mark.ffmpeg
@needs_ffmpeg
async def test_a_transport_stream_is_piped_and_fails_the_same_way_as_the_direct_read(ts_clip: Path, spy, monkeypatch):
    # FFmpeg has no text-subtitle muxing in MPEG-TS, so the comparison is of the outcome for a stream it cannot convert.
    piped = await _outcome(ts_clip, 0, True, monkeypatch)
    assert any("pipe:0" in argv and "mpegts" in argv for argv, _ in spy)
    assert piped == await _outcome(ts_clip, 0, False, monkeypatch) == "error"


async def test_a_transport_stream_reaches_ffmpeg_whole_through_one_pipe(tmp_path: Path, monkeypatch):
    # FFmpeg cannot write a text subtitle into MPEG-TS, so no real file can compare text. A stand-in process that
    # copies standard input to standard output proves every byte of the stream is fed, in order, in one piped run.
    ts = tmp_path / "long.ts"
    ts.write_bytes(bytes(([0x47, *range(187)]) * 3) * (extract.PIECE // 188))   # several pieces, valid sync bytes
    assert ts.stat().st_size > extract.PIECE
    spawned = []
    real = asyncio.create_subprocess_exec
    copier = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"

    async def spawn(*args, **kw):
        spawned.append((list(args), kw.get("stdin")))
        return await real(sys.executable, "-c", copier, **kw)

    monkeypatch.setattr(extract.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(extract.asyncio, "create_subprocess_exec", spawn)
    assert await extract_embedded(ts, 1, readrate=None, timeout_s=60) == ts.read_bytes()
    assert len(spawned) == 1   # one run: the piped read worked, there was no fallback to the direct read
    argv, stdin = spawned[0]
    assert argv[argv.index("-f") + 1] == "mpegts" and "pipe:0" in argv and str(ts) not in argv
    assert stdin == asyncio.subprocess.PIPE


@pytest.mark.ffmpeg
@needs_ffmpeg
async def test_an_mp4_is_still_read_directly(tmp_path: Path, spy):
    srt = _srt(tmp_path / "a.srt", [("00:00:00,200", "00:00:01,000", "Hello.")])
    out = tmp_path / "a.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=2:r=5",
                    "-i", str(srt), "-map", "0:v", "-map", "1:0", "-c:v", "mpeg4", "-c:s", "mov_text", str(out)], check=True)
    data = await extract_embedded(out, 1, readrate=None, timeout_s=30)
    assert [c.text for c in parse(data, "srt")] == ["Hello."]
    assert len(spy) == 1 and str(out) in spy[0][0] and "pipe:0" not in spy[0][0]


@pytest.mark.ffmpeg
@needs_ffmpeg
async def test_a_failed_piped_read_falls_back_to_the_direct_read(multi: Path, spy, monkeypatch):
    real_read = extract._Source.read

    def broken(self):
        raise OSError("share went away")

    monkeypatch.setattr(extract._Source, "read", broken)
    data = await extract_embedded(multi, 1, readrate=None, timeout_s=60)
    monkeypatch.setattr(extract._Source, "read", real_read)
    assert [c.text for c in parse(data, "srt")][-1] == "Track 0 last."
    assert "pipe:0" in spy[0][0] and str(multi) in spy[1][0]


@needs_ffmpeg
@pytest.mark.parametrize("fault", [OSError("share went away"), ValueError("read of closed file")])
async def test_a_read_that_fails_part_way_never_passes_for_the_whole_text(multi: Path, spy, monkeypatch, fault):
    """FFmpeg given the first part of a file and then the end of input can exit cleanly with the lines it found. Whatever
    kind of failure stopped the reading, that short result must not be taken for the file's text."""
    monkeypatch.setattr(extract, "PIECE", 1024)
    real_read = extract._Source.read
    reads = []

    def breaks_on_the_third(self):
        reads.append(1)
        if len(reads) == 3:
            raise fault
        return real_read(self)

    monkeypatch.setattr(extract._Source, "read", breaks_on_the_third)
    data = await extract_embedded(multi, 1, readrate=None, timeout_s=60)
    monkeypatch.setattr(extract._Source, "read", real_read)
    assert len(reads) >= 3, "the file is too small for this test to break part way"
    assert [c.text for c in parse(data, "srt")][-1] == "Track 0 last."
    assert "pipe:0" in spy[0][0] and str(multi) in spy[1][0], "the direct read did not follow the failed piped one"


async def test_the_one_caller_refuses_a_path_outside_the_media_folder_before_any_read(tmp_path):
    """The path guard is local_path, the crawler's one translation; the extractor itself opens whatever it is given.
    So this tests the caller: a path outside the media folder never reaches extract_embedded, piped or direct."""
    from types import SimpleNamespace

    from tests.test_crawler_support import FakeDeps

    from plexiac.crawler.worker import Crawler
    from plexiac.plex.sync import local_path
    reached = []

    async def recorder(path, *args, **kw):
        reached.append(path)
        return b""

    deps = FakeDeps().deps()
    deps.local_path = local_path
    deps.extract_embedded = recorder
    crawler = Crawler(SimpleNamespace(media_root=tmp_path), lambda: None, lambda: None, deps=deps)
    row = {"sub_detail": '{"track": {"index": 1}}', "media": json.dumps({"file": str(tmp_path.parent / "outside.mkv")}),
           "locations": "[]", "duration_ms": 1000}
    with pytest.raises(RuntimeError, match="outside"):
        await crawler._fetch("embedded", row, None, {"path_mappings": []})
    assert reached == []


class _Handles:
    """Counts the sources opened and whether each was closed."""

    def __init__(self, monkeypatch):
        self.sources = []
        real = extract._Source.__init__

        def init(this, p):
            real(this, p)
            self.sources.append(this)

        monkeypatch.setattr(extract._Source, "__init__", init)


@pytest.fixture
def big_mkv(tmp_path: Path) -> Path:
    f = tmp_path / "big.mkv"
    f.write_bytes(b"\x1a\x45\xdf\xa3" + bytes(3 * extract.PIECE))   # bigger than a pipe holds; never read by FFmpeg here
    return f


async def _settled(handles: _Handles) -> None:
    for _ in range(100):
        if all(s.closed and (s._file is None or s._file.closed) for s in handles.sources):
            return
        await asyncio.sleep(0.05)


async def test_timeout_kills_the_process_the_feeder_and_closes_the_file(slow_process, big_mkv, monkeypatch):
    handles = _Handles(monkeypatch)
    tasks_before = len(asyncio.all_tasks())
    with pytest.raises(TimeoutError):
        await extract_embedded(big_mkv, 1, readrate=None, timeout_s=1)
    await _settled(handles)
    assert slow_process[0].returncode is not None
    assert handles.sources and all(s.closed and (s._file is None or s._file.closed) for s in handles.sources)
    assert len(asyncio.all_tasks()) == tasks_before


async def test_cancellation_stops_the_feeder_and_closes_the_file(slow_process, big_mkv, monkeypatch):
    handles = _Handles(monkeypatch)
    tasks_before = len(asyncio.all_tasks())
    task = asyncio.create_task(extract_embedded(big_mkv, 1, readrate=None, timeout_s=60))
    while not slow_process:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _settled(handles)
    assert slow_process[0].returncode is not None
    assert all(s.closed and (s._file is None or s._file.closed) for s in handles.sources)
    assert len(asyncio.all_tasks()) == tasks_before


async def test_a_feeder_stops_when_ffmpeg_exits_early(big_mkv, monkeypatch):
    handles = _Handles(monkeypatch)
    real = asyncio.create_subprocess_exec

    async def spawn(*args, **kw):
        return await real(sys.executable, "-c", "import sys; sys.exit(3)", **kw)

    monkeypatch.setattr(extract.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(extract.asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(ExtractError, match="exited with 3"):
        await extract_embedded(big_mkv, 1, readrate=None, timeout_s=30)
    assert all(s.closed for s in handles.sources)
