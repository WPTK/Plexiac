"""The picture reader: frames drawn by FFmpeg are cropped and read by Tesseract, 40 at a time, and come out as SRT.
Fakes stand in for both processes (the `render` and `recognise` seams); the tests that need the real Tesseract binary
skip when it is not installed and run in the container job."""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from plexiac import settings
from plexiac.crawler.readers import READERS, ReadNow, ReadOpts
from plexiac.media import runner
from plexiac.plex.sync import sync_library
from plexiac.subtitles import ocr
from plexiac.subtitles.extract import ExtractError
from plexiac.subtitles.ocr import Frame, clean_text, crop_picture, read_pictures, read_track, render_command, write_srt
from plexiac.subtitles.parse import parse
from test_crawler_support import FakeDeps
from test_crawler_worker import make, running, states, until
from test_readers_plumbing import add_lib, client_for, picture

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from generators.pgs import make_subtitled  # (shared with the container gate)

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
needs_tesseract = pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract is not installed (runs in the container job)")

W, H = 160, 90
OPTS = ReadOpts(readrate=None, timeout_s=30, threads=2)


def blank(pts: int) -> Frame:
    return Frame(pts, W, H, bytes([255]) * (W * H))


def inked(pts: int, w: int = W, h: int = H, shift: int = 0) -> Frame:
    """A picture; a different `shift` is a different picture (a frame equal to the one before it is a repeat)."""
    canvas = np.full((h, w), 255, dtype=np.uint8)
    canvas[30:44, 20 + shift:90] = 0
    return Frame(pts, w, h, canvas.tobytes())


def frames(*items: Frame):
    async def render(argv):
        for f in items:
            yield f
    return render


class Tess:
    """A fake Tesseract: one call per batch, each page read as 'line N' in order of calls."""

    def __init__(self, texts: list[str] | None = None):
        self.calls: list[tuple[list[str], int]] = []
        self.pages = 0
        self.texts = texts

    async def __call__(self, argv: list[str], threads: int) -> str:
        listing = Path(argv[1]).read_text(encoding="utf-8").split()
        assert all(Path(p).exists() for p in listing)          # the crops are there while Tesseract runs
        self.calls.append((argv, threads))
        out = []
        for _ in listing:
            out.append(self.texts[self.pages] if self.texts else f"line {self.pages}")
            self.pages += 1
        return "\f".join(out)          # Tesseract 5 puts the form feed between pages, none after the last


async def read(items, tess=None, opts=OPTS, **kw) -> bytes:
    return await read_track(Path("/m/a.mkv"), 3, opts, ffmpeg="ffmpeg", tesseract="tesseract", render=frames(*items),
                            recognise=tess or Tess(), **kw)


# ---- pure pieces ---------------------------------------------------------------------------------------------------

def test_cropping_padding_and_enlarging_a_cue_picture():
    canvas = np.full((480, 720), 255, dtype=np.uint8)           # a DVD-sized canvas
    canvas[400:420, 100:300] = 0
    out = crop_picture(canvas)
    assert out is not None
    assert out.shape == ((20 + 2 * ocr.PAD) * 2, (200 + 2 * ocr.PAD) * 2)       # box + margin, enlarged 2x
    assert out[0, 0] == 255 and out.min() == 0
    big = np.full((1080, 1920), 255, dtype=np.uint8)
    big[900:930, 500:900] = 0
    assert crop_picture(big).shape == (30 + 2 * ocr.PAD, 400 + 2 * ocr.PAD)     # 1080p is read at its own size
    big[0, 0] = 0                                                               # ink at the very edge still gets its margin
    assert crop_picture(big).min() == 0


def test_a_blank_frame_has_no_picture():
    assert crop_picture(np.full((90, 160), 255, dtype=np.uint8)) is None
    assert crop_picture(np.full((90, 160), 250, dtype=np.uint8)) is None        # anti-alias haze below the threshold


def test_a_lone_pipe_read_for_a_capital_i_is_repaired_and_other_pipes_are_left():
    measured = {"That's why | like you": "That's why I like you", "| gotta go to work": "I gotta go to work",
                "| can't, man. | got Clayton": "I can't, man. I got Clayton"}
    for page, want in measured.items():
        assert clean_text(page + "\n") == want
    assert clean_text("a|b and || and |x") == "a|b and || and |x"
    assert clean_text("- | think\n\n  so  ") == "- I think\nso"
    assert clean_text("| 'm late") == "I 'm late"


def test_text_with_no_letter_is_no_text():
    assert clean_text(" - \n ♪ \n") == "" and clean_text("") == ""


def test_srt_numbers_cues_and_leaves_out_empty_ones():
    out = write_srt([(0, 1_500_000, "a"), (2_000_000, 3_000_000, ""), (3_723_004_000, 3_724_000_000, "b\nc")]).decode()
    assert out == "1\n00:00:00,000 --> 00:00:01,500\na\n\n2\n01:02:03,004 --> 01:02:04,000\nb\nc\n"
    assert [c.text for c in parse(out.encode(), "srt")] == ["a", "b c"]       # the parser joins the lines of a cue


# ---- the command ---------------------------------------------------------------------------------------------------

def test_the_render_command_goes_through_the_whitelists_and_only_reads_the_media():
    cmd = render_command("ffmpeg", Path("/m/a b.mkv"), 5, 8.0, 1)
    at = cmd.index("-i")
    assert cmd[at - 4:at] == ["-protocol_whitelist", runner.PROTOCOLS, "-format_whitelist", runner.MEDIA_FORMATS]
    assert cmd[at + 1] == str(Path("/m/a b.mkv")) and cmd.count("-i") == 1
    assert cmd.index("-readrate") < at and cmd[cmd.index("-readrate") + 1] == "8.0"
    assert cmd[-1] == "pipe:1" and cmd[-3:-1] == ["-pix_fmt", "gray"] and "-y" not in cmd
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "-loglevel"] == ["error", "info"]
    assert "[0:5]" in cmd[cmd.index("-filter_complex") + 1] and "showinfo" in cmd[cmd.index("-filter_complex") + 1]
    assert "-readrate" not in render_command("ffmpeg", Path("x.mkv"), 5, None, 1)
    for n in (1, 2):
        c = render_command("ffmpeg", Path("x.mkv"), 5, None, n)
        assert {c[c.index(k) + 1] for k in ("-threads", "-filter_threads", "-filter_complex_threads")} == {str(n)}


def test_tesseract_is_told_english_one_block_and_a_list_file():
    cmd = ocr.recognise_command("tesseract", Path("/t/list.txt"))
    assert cmd == ["tesseract", str(Path("/t/list.txt")), "stdout", "--psm", "6", "-l", "eng"]


async def test_children_start_at_low_priority(monkeypatch):
    started = []

    async def spy(*argv, **kw):
        started.append(argv[0])
        raise ExtractError("stop")
    monkeypatch.setattr(ocr, "spawn_low_priority", spy)
    for call in (ocr.render_frames(["ffmpeg"]).__anext__(), ocr.run_tesseract(["tesseract"], 1)):
        with pytest.raises(ExtractError):
            await call
    assert started == ["ffmpeg", "tesseract"]


# ---- reading a track -----------------------------------------------------------------------------------------------

async def test_a_cue_runs_from_its_picture_to_the_next_frame_and_blank_frames_are_never_read():
    tess = Tess(["First", "Second", "Third"])
    out = await read([blank(0), inked(1_000_000), blank(2_500_000), inked(3_000_000), inked(4_000_000, shift=5)], tess)
    cues = parse(out, "srt")
    assert [c.text for c in cues] == ["First", "Second", "Third"] and tess.pages == 3      # the blank frames were not read
    assert (cues[0].start_ms, cues[0].end_ms) == (1000, 2500)
    assert (cues[1].start_ms, cues[1].end_ms) == (3000, 4000)            # ends where the next picture starts


async def test_a_cue_with_no_end_gets_a_fixed_length_and_the_no_end_frame_is_not_read():
    tess = Tess(["Only"])
    out = await read([inked(5_000_000), inked(4_294_967_295_000)], tess)
    (cue,) = parse(out, "srt")
    assert (cue.start_ms, cue.end_ms) == (5000, 5000 + ocr.FIXED_US // 1000) and tess.pages == 1 and ocr.NO_END_US <= 4_294_967_295_000
    last = await read([inked(5_000_000)], Tess(["Last"]))                # a track that ends on a picture
    assert parse(last, "srt")[0].end_ms == 5000 + ocr.FIXED_US // 1000


async def test_two_frames_at_the_same_time_are_both_kept():
    out = await read([inked(1_000_000), inked(1_000_000, shift=5), blank(2_000_000)], Tess(["One", "Two"]))
    cues = parse(out, "srt")
    assert [c.text for c in cues] == ["One", "Two"]                      # keyed by order, never by time
    assert cues[0].end_ms > cues[0].start_ms and cues[1].end_ms == 2000


async def test_it_runs_one_tesseract_process_per_batch_not_per_cue():
    tess = Tess()
    items = []
    for n in range(ocr.BATCH * 2 + 5):
        items += [inked(n * 3_000_000), blank(n * 3_000_000 + 1_000_000)]
    out = await read(items, tess)
    assert len(tess.calls) == 3 and len(parse(out, "srt")) == ocr.BATCH * 2 + 5
    assert [c.text for c in parse(out, "srt")][-1] == f"line {ocr.BATCH * 2 + 4}"
    assert all(a[0] == "tesseract" and a[2:] == ["stdout", "--psm", "6", "-l", "eng"] for a, _ in tess.calls)


async def test_a_track_with_no_pictures_is_empty_and_starts_no_tesseract():
    tess = Tess()
    assert await read([blank(0), blank(1000)], tess) == b"" and not tess.calls
    assert parse(b"", "srt") == []


async def test_a_page_that_reads_as_nothing_leaves_no_cue():
    out = await read([inked(0), blank(1_000_000), inked(2_000_000)], Tess(["♪", "Words"]))
    assert [c.text for c in parse(out, "srt")] == ["Words"]


async def test_fewer_pages_than_pictures_is_an_error():
    async def short(argv, threads):
        return "only one"
    with pytest.raises(ExtractError, match="1 pictures of 2"):
        await read([inked(0), inked(1000, shift=5)], short)


@pytest.mark.parametrize("printed", ["first\fsecond", "first\fsecond\f"],
                         ids=["a form feed between pages (Tesseract 5)", "a form feed after every page (older releases)"])
async def test_each_page_is_matched_to_its_picture_in_both_forms_tesseract_has_printed(printed):
    async def tess(argv, threads):
        return printed
    out = await read([inked(0), inked(1_000_000, shift=5)], tess)      # shifted: an identical picture is a repeat
    assert [c.text for c in parse(out, "srt")] == ["first", "second"]


async def test_the_temporary_folder_is_gone_after_a_batch_and_after_an_error(tmp_path, monkeypatch):
    seen: list[Path] = []
    real = ocr.tempfile.mkdtemp
    monkeypatch.setattr(ocr.tempfile, "mkdtemp", lambda **kw: seen.append(Path(real(dir=tmp_path, **kw))) or str(seen[-1]))

    async def boom(argv, threads):
        assert seen[-1].exists() and (seen[-1] / "000.png").exists() and (seen[-1] / "list.txt").exists()
        raise ExtractError("tesseract failed")
    with pytest.raises(ExtractError):
        await read([inked(0)], boom)
    await read([inked(0)], Tess())
    assert len(seen) == 2 and not any(p.exists() for p in seen) and list(tmp_path.iterdir()) == []


async def test_threads_and_pace_follow_what_the_crawler_says_between_batches():
    answers = iter([ReadNow(4.0, 1)])
    state = {"now": ReadNow(None, 2)}

    def live():
        return state["now"]
    opts = ReadOpts(None, 30, 2, live)
    waits: list[float] = []

    async def sleep(s):
        waits.append(s)
    clock = iter(range(0, 1000, 1))
    items = [f for n in range(ocr.BATCH * 2) for f in (inked(n * 10_000_000), blank(n * 10_000_000 + 1))]

    class Slowing(Tess):
        async def __call__(self, argv, threads):
            out = await super().__call__(argv, threads)
            state["now"] = next(answers, ReadNow(4.0, 1))                               # someone starts watching after the first batch
            return out
    tess = Slowing()
    await read(items, tess, opts, sleep=sleep, clock=lambda: float(next(clock)))
    assert [t for _, t in tess.calls] == [2, 1]                          # the second batch runs with one thread
    assert len(waits) == 1 and waits[0] > 0                              # and waits so the file is read at 4x, not faster


async def test_ffmpeg_is_started_with_what_the_crawler_allows_now():
    cmds = []

    async def render(argv):
        cmds.append(argv)
        return
        yield
    opts = ReadOpts(None, 30, 2, lambda: ReadNow(3.0, 1))
    await read_track(Path("/m/a.mkv"), 3, opts, ffmpeg="ffmpeg", tesseract="tesseract", render=render, recognise=Tess())
    assert cmds[0][cmds[0].index("-readrate") + 1] == "3.0" and cmds[0][cmds[0].index("-threads") + 1] == "1"


# ---- only English ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("language", ["jpn", "fre", None, "", "und"])
async def test_a_track_not_tagged_english_is_refused_by_the_reader(language):
    with pytest.raises(ExtractError, match="English"):
        await read_pictures(None, Path("/m/a.mkv"), {"index": 3, "language": language}, OPTS)


async def test_a_track_with_no_stream_number_is_refused_by_the_reader():
    with pytest.raises(ExtractError, match="English"):
        await read_pictures(None, Path("/m/a.mkv"), {"index": None, "language": "eng"}, OPTS)


async def test_a_picture_track_in_another_language_gets_no_job(con):
    add_lib(con)
    jpn = picture(1)
    jpn["Media"][0]["Part"][0]["Stream"][-1]["languageCode"] = "jpn"
    untagged = picture(2)
    for key in ("languageCode", "language"):
        untagged["Media"][0]["Part"][0]["Stream"][-1].pop(key, None)
    await sync_library(con, client_for([jpn, untagged, picture(3)]), 1)
    jobs = {r["title"]: r["lane"] for r in con.execute("SELECT item.title, job.lane FROM item LEFT JOIN job ON job.item_id = item.id")}
    assert jobs == {"Pictures 1": None, "Pictures 2": None, "Pictures 3": "ocr"}


# ---- through sync and the crawler ----------------------------------------------------------------------------------

class ParseSpy(FakeDeps):
    def __init__(self):
        super().__init__()
        self.data: list[bytes] = []

    def parse(self, data, codec=None, *, strip_sdh=False):
        self.data.append(data)
        return parse(data, codec, strip_sdh=strip_sdh)


@pytest.fixture
def fake_pipeline(monkeypatch):
    monkeypatch.setattr(ocr.shutil, "which", lambda name: f"/usr/bin/{name}")
    spy = {"frames": [inked(1_000_000), blank(2_000_000)], "texts": ["Hello there"], "starts": 0}

    async def render(argv):
        spy["starts"] += 1
        for f in spy["frames"]:
            yield f
    monkeypatch.setattr(ocr, "render_frames", render)
    monkeypatch.setattr(ocr, "run_tesseract", Tess(spy["texts"]))
    return spy


async def _picture_library(con, tmp_path):
    add_lib(con)
    await sync_library(con, client_for([picture(1)]), 1)
    return con.execute("SELECT id FROM item").fetchone()[0]


async def test_a_picture_only_title_is_read_when_the_setting_is_on(con, tmp_path, fake_pipeline):
    item = await _picture_library(con, tmp_path)
    assert con.execute("SELECT sub_state FROM item").fetchone()[0] == "bitmap"
    settings.set(con, "read_pictures", True)
    fake = ParseSpy()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await until(lambda: states(tmp_path / "plexiac.db")[item] == "done")
    row = states(tmp_path / "plexiac.db", "item", "sub_source")
    assert row[item] == "ocr" and states(tmp_path / "plexiac.db", "item", "sub_state")[item] == "indexed"
    assert parse(fake.data[0], "srt")[0].text == "Hello there"
    assert fake.indexed == [item]


async def test_picture_titles_stay_unread_while_the_setting_is_off(con, tmp_path, fake_pipeline):
    item = await _picture_library(con, tmp_path)
    fake = ParseSpy()
    async with running(make(tmp_path / "plexiac.db", fake)):
        await asyncio.sleep(0.2)
    assert states(tmp_path / "plexiac.db")[item] == "pending" and fake_pipeline["starts"] == 0
    assert states(tmp_path / "plexiac.db", "item", "sub_state")[item] == "bitmap"


async def test_a_picture_track_with_no_text_stays_bitmap_and_is_not_retried(con, tmp_path, fake_pipeline):
    item = await _picture_library(con, tmp_path)
    fake_pipeline["frames"] = [blank(0), blank(1000)]
    settings.set(con, "read_pictures", True)
    async with running(make(tmp_path / "plexiac.db", ParseSpy())):
        await until(lambda: states(tmp_path / "plexiac.db")[item] == "done")
    assert states(tmp_path / "plexiac.db", "item", "sub_state")[item] == "bitmap"
    assert fake_pipeline["starts"] == 1
    detail = json.loads(con.execute("SELECT sub_detail FROM item").fetchone()[0])
    assert detail["reason"] == "Read the pictures and found no text."


def test_the_picture_reader_is_in_the_table():
    assert READERS["ocr"] is read_pictures


# ---- the real binary (container job) -----------------------------------------------------------------------------

def _drawn_line(text: str) -> np.ndarray:
    from PIL import ImageFont
    img = Image.new("L", (1920, 1080), 255)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 56)
    except OSError:
        font = ImageFont.load_default(size=56)
    ImageDraw.Draw(img).text((300, 900), text, fill=0, font=font)
    return np.asarray(img)


@needs_tesseract
async def test_real_tesseract_reads_a_batch_of_drawn_lines_in_one_process():
    lines = ["I think we should go now", "Where did you put the keys", "That is not what he said"]
    crops = [crop_picture(_drawn_line(t)) for t in lines]
    got = await ocr._recognise_batch(crops, shutil.which("tesseract"), ocr.run_tesseract, 1)
    words = [w.lower() for line in lines for w in line.split()]
    found = sum(w in " ".join(got).lower() for w in words)
    assert found / len(words) >= 0.9, got
    assert len(got) == len(lines) and got[0].startswith("I ")


# ---- render_frames, against a fake FFmpeg process ---------------------------------------------------------------------

class FakeFfmpeg:
    """Stands in for the FFmpeg process: stderr lines as FFmpeg 7 prints them, then raw gray frames on stdout."""

    def __init__(self, lines: list[str], payload: bytes, code: int = 0):
        self.stderr = asyncio.StreamReader()
        self.stdout = asyncio.StreamReader()
        for line in lines:
            self.stderr.feed_data(line.encode() + b"\n")
        self.stderr.feed_eof()
        self.stdout.feed_data(payload)
        self.stdout.feed_eof()
        self.returncode: int | None = None
        self._code = code
        self.killed = False

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = self._code
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def communicate(self) -> tuple[bytes, bytes]:
        out, err = await self.stdout.read(), await self.stderr.read()
        await self.wait()
        return out, err


def showinfo(pts: int, pts_time: str, w: int, h: int) -> str:
    return (f"[Parsed_showinfo_6 @ 0x55d] n:   0 pts: {pts:>7} pts_time:{pts_time} duration:      1 "
            f"duration_time:1e-06 fmt:gray cl:left sar:1/1 s:{w}x{h} i:P iskey:1 type:I")


async def frames_from(monkeypatch, proc: FakeFfmpeg) -> list[Frame]:
    async def spawn(*argv, **kw):
        return proc
    monkeypatch.setattr(ocr, "spawn_low_priority", spawn)
    return [f async for f in ocr.render_frames(["ffmpeg"])]


async def test_frames_pair_with_their_showinfo_lines_and_time_is_read_in_microseconds_not_the_rounded_text(monkeypatch):
    lines = ["Input #0, matroska", showinfo(1_500_000, "1.5", 2, 2), "noise Parsed_other line",
             showinfo(4_294_967_295_000, "4.29497e+06", 2, 2)]
    got = await frames_from(monkeypatch, FakeFfmpeg(lines, bytes([1, 2, 3, 4]) + bytes([5, 6, 7, 8])))
    assert [(f.pts_us, f.width, f.height, f.gray) for f in got] == [
        (1_500_000, 2, 2, bytes([1, 2, 3, 4])), (4_294_967_295_000, 2, 2, bytes([5, 6, 7, 8]))]


async def test_a_showinfo_line_that_cannot_be_read_is_an_error_and_not_an_endless_wait(monkeypatch):
    bad = "[Parsed_showinfo_6 @ 0x55d] n: 0 pts: soon pts_time:4.29497 duration: 1 s:2x2 i:P"
    with pytest.raises(ExtractError, match="showinfo"):
        async with asyncio.timeout(5):
            await frames_from(monkeypatch, FakeFfmpeg([bad], bytes([1, 2, 3, 4])))


async def test_a_picture_cut_short_or_a_failed_exit_is_an_error_and_the_process_is_stopped(monkeypatch):
    proc = FakeFfmpeg([showinfo(0, "0", 2, 2)], bytes([1, 2]))
    with pytest.raises(ExtractError, match="middle of a picture"):
        await frames_from(monkeypatch, proc)
    assert proc.killed
    failing = FakeFfmpeg([showinfo(0, "0", 1, 1), "Conversion failed!"], bytes([9]), code=1)
    with pytest.raises(ExtractError, match=r"exited with 1.*Conversion failed"):
        await frames_from(monkeypatch, failing)


async def test_tesseract_gets_its_thread_limit_without_the_app_reading_the_environment(monkeypatch):
    seen = {}

    async def spy(*argv, **kw):
        seen.update(kw)
        raise ExtractError("stop")
    monkeypatch.setattr(ocr, "spawn_low_priority", spy)
    with pytest.raises(ExtractError):
        await ocr.run_tesseract(["tesseract"], 3)
    assert seen["env"] == {"OMP_THREAD_LIMIT": "3"}


async def test_the_time_base_showinfo_states_scales_the_times_and_its_other_lines_are_not_frames(monkeypatch):
    """A millisecond build (1/1000) gave 1000 times too small a time, and its 'config' and colour lines were read as
    frames and refused. The base is read from the line FFmpeg prints before the first frame."""
    lines = ["[Parsed_showinfo_5 @ 0x55d] config in time_base: 1/1000, frame_rate: 0/1",
             "[Parsed_showinfo_5 @ 0x55d] config out time_base: 0/0, frame_rate: 0/0",
             showinfo(1500, "1.5", 2, 2),
             "[Parsed_showinfo_5 @ 0x55d] color_range:unknown color_space:unknown"]
    got = await frames_from(monkeypatch, FakeFfmpeg(lines, bytes([1, 2, 3, 4])))
    assert [(f.pts_us, f.width, f.height) for f in got] == [(1_500_000, 2, 2)]


async def test_a_picture_repeated_just_before_the_next_change_is_not_a_second_cue():
    """FFmpeg re-sends the picture on screen one tick before it is replaced or cleared."""
    out = await read([blank(0), inked(1_000_000), inked(2_499_000), blank(2_500_000), inked(3_000_000, shift=5)],
                     Tess(["One", "Two"]))
    cues = parse(out, "srt")
    assert [(c.text, c.start_ms, c.end_ms) for c in cues] == [("One", 1000, 2500), ("Two", 3000, 7000)]


@needs_ffmpeg
async def test_real_ffmpeg_gives_the_picture_cues_the_right_times_with_a_stand_in_for_tesseract(tmp_path):
    """The generated track through the real render; only the recogniser is a fake, so this runs where Tesseract is absent."""
    cues = [(1000, 2500, "First"), (3000, 4500, "Second")]
    path = make_subtitled(shutil.which("ffmpeg"), tmp_path / "m.mkv", cues)
    out = await read_track(path, 1, OPTS, ffmpeg=shutil.which("ffmpeg"), tesseract="tesseract", recognise=Tess(["First", "Second"]))
    assert [(c.text, c.start_ms, c.end_ms) for c in parse(out, "srt")] == [("First", 1000, 2500), ("Second", 3000, 4500)]


async def test_a_frame_larger_than_a_4k_picture_is_refused_before_it_is_read(monkeypatch):
    proc = FakeFfmpeg([showinfo(0, "0", 4097, 2304)], b"")
    with pytest.raises(ExtractError, match="larger than"):
        await frames_from(monkeypatch, proc)
    assert proc.killed


async def test_a_batch_is_read_early_when_its_pictures_hold_too_many_bytes(monkeypatch):
    monkeypatch.setattr(ocr, "BATCH_BYTES", 1, raising=False)           # every picture is over it
    tess = Tess()
    out = await read([inked(1_000_000), blank(2_000_000), inked(3_000_000, shift=5), blank(4_000_000)], tess)
    assert len(tess.calls) == 2 and len(parse(out, "srt")) == 2
