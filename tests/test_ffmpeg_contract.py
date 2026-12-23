"""The contract every FFmpeg and ffprobe command line of the package keeps, checked on the final argument list.

Commands are collected by calling every builder and entry point with a spy in place of the process start, so what is
checked is what would be executed. A source scan fails when anything starts a process outside the runner.
"""
from __future__ import annotations

import asyncio
import re
import shutil
import socket
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

import plexiac
from plexiac.media import chains, clip, probe, selftest
from plexiac.media import runner as runner_module
from plexiac.media.clip import Shape
from plexiac.media.runner import FFmpegError, Runner
from plexiac.models import MediaFacts
from plexiac.subtitles import extract

WHITELIST = ["-protocol_whitelist", "file,pipe"]
PACKAGE = Path(plexiac.__file__).parent


def facts(**kw) -> MediaFacts:
    base = dict(path="/media/film.mkv", duration_ms=600_000, width=3840, height=2160, fps=24.0, codec="hevc",
                interlaced=False, sar=1.0, hdr="HDR10", fingerprint="fp")
    return MediaFacts(**{**base, **kw})


class Spy:
    """Replaces `asyncio.create_subprocess_exec`: records the argument list and answers like an FFmpeg that worked."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    async def __call__(self, *cmd: str, **kwargs):
        self.commands.append(list(cmd))
        return _Done()


class _Done:
    pid, returncode = 1, 0

    async def communicate(self):
        return b'{"streams": [], "format": {}}', b""

    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    async def wait(self) -> int:
        return 0


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> Spy:
    s = Spy()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", s)
    monkeypatch.setattr(runner_module, "_lower_priority", lambda pid: None)
    return s


SHAPE = Shape(width=480, height=270, fps=15)
VARIANTS = [facts(), facts(hdr="SDR", width=1920, height=1080, codec="h264"), facts(hdr="DV5"),
            facts(codec="mpeg2video", interlaced=True, hdr="SDR", width=720, height=480)]


def built_commands() -> list[tuple[str, list[str]]]:
    """(label, argument list) for every builder, each with representative arguments."""
    out: list[tuple[str, list[str]]] = []
    for f in VARIANTS:
        for accurate in (True, False):
            out.append(("still", chains.still_cmd(f, 5000, "/tmp/o.jpg", height=720, crop="1920:800:0:140", accurate=accurate)))
        for mode in ("placebo", "none"):
            out.append(("still", chains.still_cmd(f, 5000, "/tmp/o.jpg", height=720, crop=None,
                                                  dv5_placebo=mode == "placebo", no_tonemap=mode == "none")))
        for caption in (None, "/tmp/cap.png"):
            common = dict(shape=SHAPE, crop=None, caption_png=caption)
            out.append(("clip", clip.mp4_cmd(f, 3000, 4000, "/tmp/o.mp4", maxrate_kbps=2000, **common)))
            out.append(("clip", clip.webp_cmd(f, 3000, 4000, "/tmp/o.webp", **common)))
            out.append(("clip", clip.gif_palette_cmd(f, 3000, 4000, "/tmp/p.png", **common)))
            out.append(("clip", clip.gif_render_cmd(f, 3000, 4000, "/tmp/p.png", "/tmp/o.gif", **common)))
        timed = dict(shape=SHAPE, crop=None, captions=[clip.Layer("/tmp/a.png", 0.0, 1.0), clip.Layer("/tmp/b.png", 2.0, 3.0)])
        out.append(("clip", clip.mp4_cmd(f, 3000, 4000, "/tmp/o.mp4", maxrate_kbps=2000, **timed)))
        out.append(("clip", clip.webp_cmd(f, 3000, 4000, "/tmp/o.webp", **timed)))
        out.append(("clip", clip.gif_palette_cmd(f, 3000, 4000, "/tmp/p.png", **timed)))
        out.append(("clip", clip.gif_render_cmd(f, 3000, 4000, "/tmp/p.png", "/tmp/o.gif", **timed)))
    for f in VARIANTS:                               # hardware decoding (VA-API)
        hw = dict(shape=SHAPE, crop=None, hw="/dev/dri/renderD128")
        out.append(("still", chains.still_cmd(f, 5000, "/tmp/o.jpg", height=720, crop=None, hw=hw["hw"])))
        out.append(("clip", clip.mp4_cmd(f, 3000, 4000, "/tmp/o.mp4", **hw)))
        out.append(("clip", clip.webp_cmd(f, 3000, 4000, "/tmp/o.webp", **hw)))
        out.append(("clip", clip.gif_palette_cmd(f, 3000, 4000, "/tmp/p.png", **hw)))
        out.append(("clip", clip.gif_render_cmd(f, 3000, 4000, "/tmp/p.png", "/tmp/o.gif", **hw)))
    return out


async def collect(spy: Spy) -> list[tuple[str, list[str]]]:
    """Run every builder's output, and the entry points that build their own arguments, through a real Runner."""
    runner = Runner(workers=2)
    labelled: list[tuple[str, list[str]]] = []
    for label, args in built_commands():
        spy.commands.clear()
        await runner.run(args, weight_mb=10, timeout_s=5, low_priority=False)
        labelled.append((label, spy.commands[-1]))
    for label, call in (
        ("crop", lambda: probe._sample(runner, facts(), 3)),
        ("selftest", lambda: selftest.dv5_placebo_usable(runner)),
        ("selftest", lambda: selftest.hwaccel_device(runner, ["/dev/dri/renderD128"])),
        ("probe", lambda: runner.probe_json(["-show_streams", "-show_format", "-i", "/media/film.mkv"])),
    ):
        spy.commands.clear()
        await call()
        labelled.append((label, spy.commands[-1]))
    labelled.append(("subtitles", extract.build_command("ffmpeg", Path("/media/film.mkv"), 2, 4.0)))
    labelled.append(("subtitles piped", extract.build_command("ffmpeg", Path("/media/film.mkv"), 2, 4.0, container="matroska")))
    return labelled


def inputs(cmd: list[str]) -> list[int]:
    return [i for i, a in enumerate(cmd) if a == "-i"]


async def test_every_command_carries_the_whitelists_before_each_input(spy: Spy) -> None:
    commands = await collect(spy)
    assert {label for label, _ in commands} == {"still", "clip", "crop", "selftest", "probe", "subtitles", "subtitles piped"}
    for label, cmd in commands:
        positions = inputs(cmd)
        assert positions, (label, cmd)
        for i in positions:
            assert cmd[i - 4:i - 2] == WHITELIST, (label, "protocol whitelist not directly before an input", cmd)
            assert cmd[i - 2] == "-format_whitelist" and cmd[i - 1], (label, cmd)


async def test_every_ffmpeg_command_has_nostdin_and_quiet_logging(spy: Spy) -> None:
    for label, cmd in await collect(spy):
        if label == "probe":
            continue                                    # ffprobe has no -nostdin
        assert "-nostdin" in cmd[:3], (label, cmd)
        assert cmd[cmd.index("-loglevel") + 1] == "error"


def _thread_value(cmd: list[str], opts: list[str], name: str, where) -> int:
    """The single `name N` among `opts` (digits), or a failure naming the command."""
    assert opts.count(name) == 1, (where, name, "must appear exactly once", cmd)
    value = opts[opts.index(name) + 1]
    assert value.isdigit() and int(value) >= 1, (where, name, value, cmd)
    return int(value)


async def test_every_ffmpeg_command_fixes_its_thread_counts(spy: Spy) -> None:
    """No FFmpeg start takes a thread count from the processor count it sees.

    Each input has its own `-threads N` after its seek options and before the guard's whitelist pair (the place a
    hardware-decoding option will take), and the output has encoder and filter thread counts before its name.
    """
    for label, cmd in await collect(spy):
        if label == "probe":
            continue                                    # ffprobe has no thread option
        start = 0
        for i in inputs(cmd):
            opts = cmd[start:i]
            _thread_value(cmd, opts, "-threads", (label, "input"))
            at = opts.index("-threads")
            assert "-ss" not in opts[at:], (label, "seek options come before -threads", cmd)
            assert opts.index("-protocol_whitelist") > at, (label, "-threads comes before the whitelist pair", cmd)
            start = i + 2
        tail = cmd[start:-1]                            # the output's options; the last argument is its name
        counts = {name: _thread_value(cmd, tail, name, (label, "output"))
                  for name in ("-threads", "-filter_threads", "-filter_complex_threads")}
        assert len(set(counts.values())) == 1, (label, counts, cmd)


def test_the_thread_helpers_write_one_count_everywhere() -> None:
    assert chains.input_threads(3) == ["-threads", "3"]
    assert chains.output_threads(3) == ["-threads", "3", "-filter_threads", "3", "-filter_complex_threads", "3"]


async def test_duration_capped_passes_bound_their_input(spy: Spy) -> None:
    """Clips and crop samples read at most a stated span: an input time limit sits before the first input."""
    for label, cmd in await collect(spy):
        if label in ("clip", "crop"):
            first = inputs(cmd)[0]
            assert "-t" in cmd[:first], (label, cmd)


async def test_lavfi_selftest_and_image_inputs_get_their_own_format_lists(spy: Spy) -> None:
    by_label = dict(await collect(spy))
    selftest_cmd = by_label["selftest"]
    assert selftest_cmd[inputs(selftest_cmd)[0] - 1] == runner_module.SYNTHETIC_FORMATS
    gif_render = chains_gif_render()
    lists = [gif_render[i - 1] for i in inputs(gif_render)]
    assert lists == [runner_module.MEDIA_FORMATS, runner_module.IMAGE_FORMATS, runner_module.IMAGE_FORMATS]


def chains_gif_render() -> list[str]:
    return runner_module.ffmpeg_argv("ffmpeg", clip.gif_render_cmd(
        facts(), 3000, 4000, "/tmp/p.png", "/tmp/o.gif", shape=SHAPE, crop=None, caption_png="/tmp/cap.png"))


def test_guard_only_adds_the_whitelists() -> None:
    args = ["-ss", "1", "-i", "a.mkv", "-map", "0:v", "-y", "out.jpg"]
    got = runner_module.guard(args)
    assert [a for a in got if a not in [*WHITELIST, "-format_whitelist", runner_module.MEDIA_FORMATS]] == args


# --- nothing starts a process except through the one prefix ------------------------------------------------------

PROCESS_START = re.compile(r"create_subprocess_exec|create_subprocess_shell|\bsubprocess\.(run|Popen|call|check_output|check_call)"
                           r"|os\.system|os\.popen|spawn_low_priority\(")
# file -> why it may start a process. Anything else that appears here fails the test.
ALLOWED = {
    "media/runner.py": "the one place that starts FFmpeg and ffprobe, through ffmpeg_argv / ffprobe_argv",
    "subtitles/extract.py": "streams one subtitle track to stdout; its command line is built by ffmpeg_argv",
    "subtitles/captions.py": "reads closed captions through the movie filter, so it starts its own FFmpeg (its memory weight is borrowed with Admission.beside, not through the Runner); its command line is built by ffmpeg_argv",
    "subtitles/ocr.py": "draws one picture subtitle track to a pipe (command built by ffmpeg_argv), then runs Tesseract on crops",
    "demo.py": "builds public-domain demo media from lavfi test sources: no input file at all",
    "sysinfo.py": "runs `ffmpeg -version`: no input",
    "subtitles/speech.py": "the speech reader: FFmpeg audio pieces through ffmpeg_argv, then the speech program, both started below normal priority",
    "subtitles/isolated.py": "starts the subtitle reader process: this same Python with fixed arguments, no media file, no FFmpeg",
}


def test_no_process_is_started_outside_the_runner() -> None:
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        rel = path.relative_to(PACKAGE).as_posix()
        if PROCESS_START.search(path.read_text(encoding="utf-8")) and rel not in ALLOWED:
            offenders.append(rel)
    assert not offenders, f"starts a process without going through the FFmpeg command prefix: {offenders}"


def test_the_two_allowed_ffmpeg_starters_use_the_prefix_function() -> None:
    assert "ffmpeg_argv(" in (PACKAGE / "subtitles/extract.py").read_text(encoding="utf-8")
    assert "ffmpeg_argv(" in (PACKAGE / "subtitles/captions.py").read_text(encoding="utf-8")
    runner_src = (PACKAGE / "media/runner.py").read_text(encoding="utf-8")
    assert "ffmpeg_argv(self.ffmpeg, args)" in runner_src and "ffprobe_argv(self.ffprobe, probe_args)" in runner_src
    assert len(re.findall(r"create_subprocess_exec", runner_src)) == 1


def test_the_subtitle_reader_process_is_this_python_and_nothing_a_file_can_name() -> None:
    """The one process start outside FFmpeg: its program is the running interpreter and no part of its command line
    comes from a library file (the subtitle bytes go down a pipe)."""
    src = (PACKAGE / "subtitles/isolated.py").read_text(encoding="utf-8")
    starts = re.findall(r"subprocess\.Popen\(\[([^\]]*)\]", src)
    assert starts == ['sys.executable, "-P", "-B", "-c", _BOOT, paths, self.target'], starts
    assert "shell=True" not in src and not re.search(r"os\.system\(|os\.popen\(|create_subprocess", src)


def test_a_run_without_a_weight_is_a_type_error() -> None:
    """A new caller cannot forget to say how much memory it needs."""
    with pytest.raises(TypeError, match="weight_mb"):
        asyncio.run(Runner(workers=1).run(["-i", "x"], timeout_s=1))        # type: ignore[call-arg]


def test_a_new_input_cannot_slip_past_the_guard() -> None:
    """A command with several inputs gets one pair of whitelists per input, whatever builds it."""
    cmd = runner_module.ffmpeg_argv("ffmpeg", ["-i", "a.mkv", "-i", "b.png", "-f", "lavfi", "-i", "color=c=red"])
    assert [cmd[i - 1] for i in inputs(cmd)] == [runner_module.MEDIA_FORMATS, runner_module.IMAGE_FORMATS,
                                                 runner_module.SYNTHETIC_FORMATS]


# --- real FFmpeg: a file that is really a playlist is refused, and nothing it names is opened ----------------------

needs_ffmpeg = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]


class Listener:
    """A TCP port on the loopback that records every connection made to it."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.connections = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            conn.close()

    def close(self) -> None:
        self.sock.close()


@pytest.fixture
def trap(tmp_path: Path):
    """Crafted files under innocent and playlist names, a real media file outside the media folder, and a listener."""
    listener = Listener()
    media, outside = tmp_path / "media", tmp_path / "outside"
    media.mkdir()
    outside.mkdir()
    secret = outside / "secret.ts"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=5:duration=1",
                    "-c:v", "mpeg2video", "-y", str(secret)], check=True)
    head = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXTINF:1.0,\n"
    over_http = f"{head}http://127.0.0.1:{listener.port}/x.ts\n#EXT-X-ENDLIST\n"
    to_file = f"{head}file:///{secret.as_posix().lstrip('/')}\n#EXT-X-ENDLIST\n"
    concat = f"ffconcat version 1.0\nfile 'http://127.0.0.1:{listener.port}/x.ts'\n"
    files = {}
    for name, body in (("http.m3u8", over_http), ("file.m3u8", to_file), ("http.mkv", over_http), ("file.mp4", to_file),
                       ("concat.mkv", concat)):
        files[name] = media / name
        files[name].write_text(body)
    yield SimpleNamespace(listener=listener, files=files, secret=secret, tmp=tmp_path)
    listener.close()


@pytest.mark.parametrize("path_name", ["http.m3u8", "file.m3u8", "http.mkv", "file.mp4", "concat.mkv"])
class TestCraftedInputsAreRefused:
    pytestmark = needs_ffmpeg

    async def settle(self, trap) -> None:
        await asyncio.sleep(0.3)
        assert trap.listener.connections == 0, "FFmpeg connected to the address named in the file"

    async def test_still(self, trap, path_name) -> None:
        f = facts(path=str(trap.files[path_name]), hdr="SDR")
        out = trap.tmp / "o.jpg"
        with pytest.raises(FFmpegError):
            await Runner(workers=1).run(chains.still_cmd(f, 0, str(out), height=72, crop=None), weight_mb=10, timeout_s=20)
        assert not out.exists()
        await self.settle(trap)

    async def test_clip_both_gif_passes(self, trap, path_name) -> None:
        f = facts(path=str(trap.files[path_name]), hdr="SDR")
        shape = Shape(64, 64, 5)
        runner = Runner(workers=1)
        with pytest.raises(FFmpegError):
            await runner.run(clip.gif_palette_cmd(f, 0, 1000, str(trap.tmp / "p.png"), shape=shape, crop=None),
                             weight_mb=10, timeout_s=20)
        with pytest.raises(FFmpegError):
            await runner.run(clip.mp4_cmd(f, 0, 1000, str(trap.tmp / "o.mp4"), shape=shape, crop=None),
                             weight_mb=10, timeout_s=20)
        assert not (trap.tmp / "p.png").exists() and not (trap.tmp / "o.mp4").exists()
        await self.settle(trap)

    async def test_probe(self, trap, path_name) -> None:
        with pytest.raises(FFmpegError):
            await Runner(workers=1).probe_json(["-show_streams", "-show_format", "-i", str(trap.files[path_name])])
        await self.settle(trap)

    async def test_crop_detection(self, trap, path_name) -> None:
        with pytest.raises(FFmpegError):
            await probe._sample(Runner(workers=1), facts(path=str(trap.files[path_name]), hdr="SDR"), 3)
        await self.settle(trap)

    async def test_embedded_subtitles(self, trap, path_name) -> None:
        with pytest.raises(extract.ExtractError):
            await extract.extract_embedded(trap.files[path_name], 0, readrate=None, timeout_s=20)
        await self.settle(trap)


class TestTheAttackIsReal:
    """Without the whitelists, and with the playlist protocols a careless caller might enable, the same file does
    reach the listener: so the zero above comes from the guard and not from a broken listener."""
    pytestmark = needs_ffmpeg

    async def test_control_reaches_the_listener(self, trap) -> None:
        cmd = ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,http,tcp,crypto",
               "-i", str(trap.files["http.m3u8"]), "-frames:v", "1", "-f", "null", "-"]
        await asyncio.to_thread(subprocess.run, cmd, capture_output=True, timeout=30)
        await asyncio.sleep(0.3)
        assert trap.listener.connections >= 1


class TestGoodInputsStillWork:
    pytestmark = needs_ffmpeg

    async def test_every_container_and_the_lavfi_selftest_pass_the_guard(self, tmp_path) -> None:
        runner = Runner(workers=1)
        for name, codec in (("a.mkv", "mpeg4"), ("a.mp4", "mpeg4"), ("a.avi", "mpeg4"), ("a.ts", "mpeg2video"),
                            ("a.mpg", "mpeg2video"), ("a.flv", "flv"), ("a.wmv", "wmv2"), ("a.ogv", "theora"),
                            ("a.mov", "mpeg4"), ("a.webm", "libvpx")):
            path = tmp_path / name
            made = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                                   "testsrc2=size=64x64:rate=5:duration=1", "-c:v", codec, "-y", str(path)])
            if made.returncode:
                continue                                  # this FFmpeg build lacks the encoder
            data = await runner.probe_json(["-show_streams", "-i", str(path)])
            assert data["streams"], name
            await runner.run(["-i", str(path), "-frames:v", "1", "-f", "null", "-"], weight_mb=10, timeout_s=20)
        await runner.run(["-f", "lavfi", "-i", "testsrc2=size=64x64:rate=1", "-frames:v", "1", "-f", "null", "-"],
                         weight_mb=10, timeout_s=20)

    # (file name, generator arguments). A container missing from `MEDIA_FORMATS` fails here; a build without the
    # encoder or muxer skips that row. -g 5 gives short files a keyframe to seek to.
    CONTAINERS = (
        ("a.mkv", ["-c:v", "mpeg4"]), ("a.webm", ["-c:v", "libvpx"]), ("a.mp4", ["-c:v", "mpeg4"]),
        ("a.mov", ["-c:v", "mpeg4"]), ("a.m4v", ["-c:v", "mpeg4", "-f", "mp4"]), ("a.3gp", ["-c:v", "h263", "-s", "176x144"]),
        ("a.avi", ["-c:v", "mpeg4"]), ("a.divx", ["-c:v", "mpeg4", "-f", "avi"]),
        ("a.ts", ["-c:v", "mpeg2video", "-g", "5"]), ("a.m2ts", ["-c:v", "mpeg2video", "-g", "5", "-f", "mpegts",
                                                                 "-mpegts_m2ts_mode", "1"]),
        ("a.mpg", ["-c:v", "mpeg2video", "-g", "5", "-f", "mpeg"]), ("a.vob", ["-c:v", "mpeg2video", "-g", "5", "-f", "vob"]),
        ("a.flv", ["-c:v", "flv"]), ("a.wmv", ["-c:v", "wmv2"]), ("a.asf", ["-c:v", "wmv2", "-f", "asf"]),
        ("a.ogv", ["-c:v", "libtheora"]), ("a.ogm", ["-c:v", "libtheora", "-f", "ogg"]),
        ("a.rm", ["-c:v", "rv20", "-s", "176x144"]), ("a.mxf", ["-c:v", "mpeg2video", "-pix_fmt", "yuv422p", "-b:v", "1M",
                                                              "-g", "5"]),
        ("a.dv", ["-vf", "scale=720:480,setsar=8/9", "-r", "30000/1001", "-c:v", "dvvideo", "-pix_fmt", "yuv411p",
                  "-f", "dv"]),
        ("a.nut", ["-c:v", "mpeg4"]), ("a.wtv", ["-c:v", "mpeg2video", "-g", "5", "-f", "wtv"]),
        ("a.ivf", ["-c:v", "libvpx"]), ("a.m2v", ["-c:v", "mpeg2video", "-g", "5", "-f", "mpeg2video"]),
        ("a.gxf", ["-c:v", "mpeg2video", "-g", "5", "-s", "720x576", "-r", "25"]),
        ("a.y4m", ["-c:v", "rawvideo", "-pix_fmt", "yuv420p", "-f", "yuv4mpegpipe"]),
    )

    @pytest.mark.parametrize(("name", "gen"), CONTAINERS, ids=[c[0] for c in CONTAINERS])
    async def test_a_generated_container_is_probed_and_decoded_through_the_guard(self, tmp_path, name, gen) -> None:
        path = tmp_path / name
        made = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                               "testsrc2=size=320x240:rate=25:duration=3", *gen, "-y", str(path)], capture_output=True)
        if made.returncode or not path.is_file():
            pytest.skip("this FFmpeg build cannot make that container")
        runner = Runner(workers=1)
        data = await runner.probe_json(["-show_streams", "-i", str(path)])
        assert data["streams"], name
        await runner.run(["-ss", "1", "-i", str(path), "-frames:v", "1", "-f", "null", "-"], weight_mb=50, timeout_s=30)

    def test_no_container_that_can_name_another_file_or_an_address_is_allowed(self) -> None:
        allowed = set(runner_module.MEDIA_FORMATS.split(","))
        assert not allowed & {"hls", "dash", "concat", "image2", "image2pipe", "sdp", "rtp", "rtsp", "imf", "dvdvideo",
                              "avisynth", "vobsub", "webm_dash_manifest", "ffmetadata", "lavfi", "data"}

    async def test_three_inputs_all_work_with_the_guard(self, tmp_path) -> None:
        """The media, the palette and the caption are three inputs of one command: each has its own whitelist."""
        src = tmp_path / "s.mkv"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=5:duration=2",
                        "-c:v", "mpeg4", "-y", str(src)], check=True)
        cap = tmp_path / "cap.png"
        Image.new("RGBA", (64, 64), (255, 0, 0, 128)).save(cap)
        f = facts(path=str(src), hdr="SDR", width=64, height=64, codec="mpeg4", duration_ms=2000, fps=5.0)
        shape = Shape(64, 64, 5)
        runner = Runner(workers=1)
        await runner.run(clip.gif_palette_cmd(f, 0, 1000, str(tmp_path / "p.png"), shape=shape, crop=None,
                                              caption_png=str(cap)), weight_mb=10, timeout_s=30)
        await runner.run(clip.gif_render_cmd(f, 0, 1000, str(tmp_path / "p.png"), str(tmp_path / "o.gif"), shape=shape,
                                             crop=None, caption_png=str(cap)), weight_mb=10, timeout_s=30)
        assert (tmp_path / "o.gif").stat().st_size > 100
