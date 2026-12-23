"""Captions that follow the dialogue: one overlay per line, each timed with `enable`.

The pure builder cases need no FFmpeg. The real cases cut generated sources (flat colour, never real media) through the
public entry point `clip.render_clip` and look at single frames. Times are relative to the start of the clip.
"""
from __future__ import annotations

import io
import re
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from plexiac.media import admission, clip
from plexiac.media.clip import Layer
from plexiac.media.runner import Runner
from plexiac.models import CaptionBox, MediaFacts, TimedCaption
from test_media_clip import COMMON, facts, make_ctx, webp_durations

ffmpeg_only = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]
WORDS = ("ONE", "TWO", "THREE")
LAYERS = [Layer("/tmp/l1.png", 0.0, 1.0), Layer("/tmp/l2.png", 2.0, 3.0), Layer("/tmp/l3.png", 3.5, 4.0)]


def graph_of(cmd: list[str]) -> str:
    return cmd[cmd.index("-filter_complex") + 1]


def input_files(cmd: list[str]) -> list[str]:
    return [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]


def all_builders(f: MediaFacts, **kw) -> dict[str, list[str]]:
    return {
        "mp4": clip.mp4_cmd(f, 5_000, 4_000, "o.mp4", maxrate_kbps=400, **COMMON, **kw),
        "webp": clip.webp_cmd(f, 5_000, 4_000, "o.webp", **COMMON, **kw),
        "palette": clip.gif_palette_cmd(f, 5_000, 4_000, "p.png", **COMMON, **kw),
        "gif": clip.gif_render_cmd(f, 5_000, 4_000, "p.png", "o.gif", **COMMON, **kw),
    }


# --- the command lines --------------------------------------------------------------------------------------------

def test_follow_off_changes_no_command() -> None:
    """No layers: every builder gives what it gave before; one static layer is the same as `caption_png`."""
    for f in (facts(), facts(interlaced=True, codec="mpeg2video"), facts(hdr="HDR10")):
        assert all_builders(f, captions=()) == all_builders(f)
        assert all_builders(f, captions=[Layer("c.png")]) == all_builders(f, caption_png="c.png")
        for cmd in all_builders(f, captions=[Layer("c.png")]).values():
            assert "enable" not in graph_of(cmd)


@pytest.mark.parametrize("name", ["mp4", "webp", "palette", "gif"])
def test_each_line_is_one_overlay_timed_with_enable(name: str) -> None:
    cmd = all_builders(facts(), captions=LAYERS)[name]
    graph = graph_of(cmd)
    assert graph.count("overlay=") == 3
    assert re.findall(r"enable='([^']*)'", graph) == ["gte(t,0.000)*lt(t,1.000)", "gte(t,2.000)*lt(t,3.000)",
                                                       "gte(t,3.500)*lt(t,4.000)"]
    assert input_files(cmd)[1 if name != "gif" else 2:][:3] == ["/tmp/l1.png", "/tmp/l2.png", "/tmp/l3.png"]


def test_input_indexes_follow_the_pass() -> None:
    built = all_builders(facts(), captions=LAYERS)
    assert re.findall(r"\[(\d):v\]overlay", graph_of(built["mp4"])) == ["1", "2", "3"]
    assert re.findall(r"\[(\d):v\]overlay", graph_of(built["palette"])) == ["1", "2", "3"]
    gif = graph_of(built["gif"])
    assert re.findall(r"\[(\d):v\]overlay", gif) == ["2", "3", "4"]          # the palette is input 1
    assert gif.endswith("[o];[o][1:v]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle[g]")
    assert graph_of(built["mp4"]).endswith("[o]") and "[v2][3:v]overlay" in graph_of(built["mp4"])


def test_the_hybrid_seek_run_in_is_added_to_every_bound() -> None:
    plain = graph_of(all_builders(facts(), captions=LAYERS)["mp4"])
    hybrid_facts = facts(interlaced=True, codec="mpeg2video")
    hybrid = all_builders(hybrid_facts, captions=LAYERS)
    assert re.findall(r"enable='([^']*)'", plain)[0] == "gte(t,0.000)*lt(t,1.000)"
    assert re.findall(r"enable='([^']*)'", graph_of(hybrid["mp4"]))[0] == "gte(t,5.000)*lt(t,6.000)"     # run-in 5 s
    assert re.findall(r"enable='([^']*)'", graph_of(hybrid["webp"]))[2] == "gte(t,8.500)*lt(t,9.000)"
    assert re.findall(r"enable='([^']*)'", graph_of(hybrid["gif"]))[1] == "gte(t,7.000)*lt(t,8.000)"
    # the palette pass seeks plainly (no output-side seek), so its timeline starts at zero
    assert re.findall(r"enable='([^']*)'", graph_of(hybrid["palette"]))[0] == "gte(t,0.000)*lt(t,1.000)"


def test_every_input_has_its_own_threads_option() -> None:
    for f in (facts(), facts(hdr="DV5")):
        for name, cmd in all_builders(f, captions=LAYERS).items():
            for i, a in enumerate(cmd):
                if a == "-i":
                    assert cmd[i - 2] == "-threads", (name, cmd[i - 4:i + 2])     # directly before the input (no device options here)
            assert cmd.count("-i") == len(input_files(cmd)) == (5 if name == "gif" else 4)


def test_the_vulkan_device_arguments_still_precede_the_media_input_with_layers() -> None:
    f = facts(hdr="DV5")
    cmd = clip.mp4_cmd(f, 0, 4_000, "o.mp4", **{**COMMON, "dv5_placebo": True}, captions=LAYERS)
    first = cmd.index("-i")
    assert "-init_hw_device" in cmd[:first] and cmd.count("-init_hw_device") == 1


# --- memory ---------------------------------------------------------------------------------------------------------

def test_a_followed_clip_of_a_2160p_dolby_vision_title_is_admitted() -> None:
    """With 12 layers of 720 x 406: 574 MB on the plain chain; on the libplacebo chain the job is raised to the whole budget and runs
    alone, as it did with no layers (1104 before, 1150 with 12 layers, both clamped to 1100 by `acquire`)."""
    f = facts(width=3840, height=2160, hdr="DV5", codec="hevc")
    plain = admission.estimate_mb(f, kind="clip", threads=2, layers=12, layer_pixels=720 * 406)
    assert admission.estimate_mb(f, kind="clip", threads=2) < plain < admission.DEFAULT_BUDGET_MB
    assert admission.estimate_mb(f, kind="clip", threads=2, placebo=True, layers=12, layer_pixels=720 * 406) >= admission.DEFAULT_BUDGET_MB


# --- real encodes ---------------------------------------------------------------------------------------------------

def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, capture_output=True)


@pytest.fixture(scope="module")
def sources(tmp_path_factory) -> dict[str, Path]:
    """Eight seconds of flat dark colour, a different one each second, as an H.264 file and as interlaced MPEG-2."""
    root = tmp_path_factory.mktemp("linesrc")
    colours = ["0x102040", "0x204010", "0x401020", "0x104040", "0x404010", "0x401040", "0x203030", "0x302030"]
    parts = ";".join(f"color=c={c}:s=320x240:r=25:d=1[c{i}]" for i, c in enumerate(colours))
    graph = parts + ";" + "".join(f"[c{i}]" for i in range(len(colours))) + f"concat=n={len(colours)}:v=1:a=0[v]"
    ffmpeg("-filter_complex", graph, "-map", "[v]", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           "-g", "25", str(root / "plain.mp4"))
    ffmpeg("-filter_complex", graph, "-map", "[v]", "-c:v", "mpeg2video", "-flags", "+ilme+ildct", "-top", "1",
           "-b:v", "2M", str(root / "hybrid.mpg"))
    return {"plain": root / "plain.mp4", "hybrid": root / "hybrid.mpg"}


def frame_at(path: Path, fmt: str, fps: int, t: float) -> np.ndarray:
    """The picture on screen at `t` seconds of the made file."""
    if fmt == "mp4":
        out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1",
                              "-f", "image2pipe", "-vcodec", "png", "-"], check=True, capture_output=True).stdout
        return np.asarray(Image.open(io.BytesIO(out)).convert("RGB"))
    durations = webp_durations(path) if fmt == "webp" else None      # Pillow does not report an animated WebP's durations
    with Image.open(path) as image:
        elapsed = 0
        for index in range(image.n_frames):
            image.seek(index)
            elapsed += durations[index] if durations else image.info.get("duration", 1000 // fps)
            if elapsed > t * 1000:
                return np.asarray(image.convert("RGB"))
        return np.asarray(image.convert("RGB"))


def text_pixels(frame: np.ndarray) -> int:
    """White caption pixels: the sources hold only dark colours."""
    return int((frame.min(axis=2) > 200).sum())


def box(text: str) -> CaptionBox:
    return CaptionBox(text=text)


@pytest.mark.parametrize("fmt", ["mp4", "webp", "gif"])
@pytest.mark.parametrize("kind", ["plain", "hybrid"])
class TestRealFFmpeg:
    pytestmark = ffmpeg_only

    async def test_a_line_shows_only_while_it_is_spoken(self, tmp_path, sources, fmt, kind) -> None:
        ctx, item = make_ctx(tmp_path, sources[kind])
        lines = [TimedCaption(0, 1000, (box("ONE"),)), TimedCaption(2000, 3000, (box("TWO"),))]
        result = await clip.render_clip(ctx, item, 3000, 7000, fmt=fmt, preset="full", lines=lines)
        seen = {t: text_pixels(frame_at(result.path, fmt, result.fps, t)) for t in (0.5, 1.5, 2.5, 3.5)}
        assert seen[0.5] > 200 and seen[2.5] > 200, seen
        assert seen[1.5] == 0 and seen[3.5] == 0, seen

    async def test_the_two_lines_are_different_pictures(self, tmp_path, sources, fmt, kind) -> None:
        ctx, item = make_ctx(tmp_path, sources[kind])
        lines = [TimedCaption(0, 1000, (box("ONE"),)), TimedCaption(2000, 3000, (box("TWO"),))]
        result = await clip.render_clip(ctx, item, 3000, 7000, fmt=fmt, preset="full", lines=lines)
        one, two = (frame_at(result.path, fmt, result.fps, t) >= 200 for t in (0.5, 2.5))
        assert (one.all(axis=2) != two.all(axis=2)).sum() > 100


class RecordingRunner(Runner):
    """Runs FFmpeg as usual and keeps every argument list it was given."""

    def __init__(self) -> None:
        super().__init__(workers=3)
        self.calls: list[list[str]] = []

    async def run(self, args, **kwargs):
        self.calls.append(list(args))
        return await super().run(args, **kwargs)


@pytest.mark.parametrize("fmt", ["mp4", "webp", "gif"])
async def test_no_caption_word_is_in_any_argument_the_runner_gets(tmp_path, sources, fmt) -> None:
    """Invariant I20: words reach FFmpeg only as pixels. Every argument of every call, filter graph and file names
    included, is searched, for lines and for static boxes."""
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")
    runner = RecordingRunner()
    ctx, item = make_ctx(tmp_path, sources["plain"], runner=runner)
    lines = [TimedCaption(0, 1000, (box("ONE"),)), TimedCaption(2000, 3000, (box("TWO"), box("THREE")))]
    await clip.render_clip(ctx, item, 0, 4000, fmt=fmt, preset="small", lines=lines)
    await clip.render_clip(ctx, item, 0, 3500, fmt=fmt, preset="small", boxes=[box("ONE"), box("TWO"), box("THREE")])
    assert len(runner.calls) >= 2
    for cmd in runner.calls:
        for word in WORDS:
            assert not any(word.lower() in a.lower() for a in cmd), (word, cmd)


async def test_lines_replace_the_static_boxes_and_change_the_cache_key(tmp_path, sources) -> None:
    pytest.importorskip("PIL")
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")
    ctx, item = make_ctx(tmp_path, sources["plain"])
    one = [TimedCaption(0, 1000, (box("ONE"),))]
    other = [TimedCaption(0, 1500, (box("ONE"),))]
    a = await clip.render_clip(ctx, item, 0, 3000, fmt="webp", preset="small", boxes=[box("STATIC")], lines=one)
    b = await clip.render_clip(ctx, item, 0, 3000, fmt="webp", preset="small", boxes=[box("OTHER")], lines=one)
    c = await clip.render_clip(ctx, item, 0, 3000, fmt="webp", preset="small", lines=other)
    plain = await clip.render_clip(ctx, item, 0, 3000, fmt="webp", preset="small")
    assert a.path == b.path, "with lines the static boxes are ignored"
    assert len({a.path, c.path, plain.path}) == 3
    assert a.poster is not None and Image.open(a.poster).size[1] == a.height


@pytest.mark.parametrize("fmt", ["mp4", "gif"])
async def test_timing_of_n_overlays(tmp_path, sources, fmt, capsys) -> None:
    """Prints render seconds for 0, 1 and 8 lines (generated data only): run with `-s`."""
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")
    import time
    ctx, item = make_ctx(tmp_path, sources["plain"])
    out = {}
    for n in (0, 1, 8):
        lines = [TimedCaption(i * 500, i * 500 + 400, (box(f"LINE {i}"),)) for i in range(n)]
        began = time.perf_counter()
        await clip.render_clip(ctx, item, 0, 6000, fmt=fmt, preset="full", lines=lines)
        out[n] = round(time.perf_counter() - began, 2)
    with capsys.disabled():
        print(f"\nlines timing {fmt}: {out}")
    assert out[8] < out[0] * 6 + 3


# --- the route ------------------------------------------------------------------------------------------------------

@pytest.fixture
async def env(tmp_path, sources):
    import json

    import httpx

    from plexiac import settings
    from plexiac.config import Config
    from plexiac.web.app import create_app
    from test_web_api import FakeCrawler, FakeSearcher

    cfg = Config(tmp_path / "data", sources["plain"].parent, "127.0.0.1", 0)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    async with app.router.lifespan_context(app):
        con = app.state.con
        settings.set(con, "auto_crop", False)
        settings.set(con, "clip_max_s", {"gif": 8, "webp": 10, "mp4": 60})
        con.execute("INSERT INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Generated', 'movie')")
        item = con.execute("INSERT INTO item(rating_key, library_id, kind, title, duration_ms, media) VALUES "
                           "('rk', 1, 'movie', 'T', 8000, ?)", (json.dumps({"file": str(sources["plain"])}),)).lastrowid
        for seq, (a, b, text) in enumerate([(500, 1500, "- Hello there."), (2000, 3000, "Second line"),
                                            (3000, 3050, "too short"), (4000, 4900, "Third line")]):
            con.execute("INSERT INTO cue(item_id, seq, start_ms, end_ms, text) VALUES (?, ?, ?, ?, ?)", (item, seq, a, b, text))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=300) as client:
            yield client, item, con


@pytest.mark.usefixtures("env")
class TestRoute:
    pytestmark = ffmpeg_only

    async def test_follow_makes_a_clip_and_the_subtitle_timing_is_applied_once(self, env) -> None:
        client, item, _ = env
        body = {"item": item, "start": 0, "end": 5000, "format": "webp", "preset": "small", "follow": True,
                "boxes": [{"text": "", "position": "top"}]}
        first = await client.post("/api/clip", json=body)
        assert first.status_code == 200, first.text
        again = await client.post("/api/clip", json=body)
        assert again.content == first.content                           # same lines, same cache entry
        moved = await client.put(f"/api/items/{item}/offset", json={"sub_offset_ms": 1000})
        assert moved.status_code == 200
        after = await client.post("/api/clip", json=body)
        assert after.status_code == 200 and after.content != first.content

    async def test_follow_off_is_the_single_caption_clip(self, env) -> None:
        client, item, _ = env
        body = {"item": item, "start": 0, "end": 4000, "format": "webp", "preset": "small",
                "boxes": [{"text": "STATIC"}]}
        a = await client.post("/api/clip", json=body)
        b = await client.post("/api/clip", json={**body, "follow": False})
        assert a.status_code == b.status_code == 200 and a.content == b.content

    async def test_a_span_with_no_line_is_a_normal_clip(self, env) -> None:
        client, item, _ = env
        r = await client.post("/api/clip", json={"item": item, "start": 6000, "end": 7500, "format": "webp",
                                                 "preset": "small", "follow": True})
        assert r.status_code == 200, r.text

    async def test_more_than_twelve_lines_is_refused_in_plain_words(self, env) -> None:
        client, item, con = env
        for seq in range(10, 30):
            con.execute("INSERT INTO cue(item_id, seq, start_ms, end_ms, text) VALUES (?, ?, ?, ?, ?)",
                        (item, seq, 5000 + (seq - 10) * 100, 5000 + (seq - 10) * 100 + 90 + 10, f"line {seq}"))
        r = await client.post("/api/clip", json={"item": item, "start": 4900, "end": 7000, "format": "webp",
                                                 "preset": "small", "follow": True})
        assert r.status_code == 422 and "shorter" in r.text, r.text


    async def test_a_clip_saved_before_follow_existed_is_still_the_same_piece(self, env) -> None:
        """Rows saved before the field was added hold no 'follow' key: saving the same clip again must find them."""
        import json
        client, item, con = env
        body = {"from": "clip", "item": item, "start": 0, "end": 2000, "format": "webp", "preset": "small",
                "boxes": [{"text": "SAME"}]}
        first = await client.post("/api/saved", json=body)
        assert first.status_code == 201, first.text
        row = con.execute("SELECT id, params FROM saved").fetchone()
        old = json.loads(row["params"])
        old.pop("follow", None)          # what a row saved before the field existed holds
        con.execute("UPDATE saved SET params = ? WHERE id = ?", (json.dumps(old), row["id"]))
        again = await client.post("/api/saved", json=body)
        assert again.status_code == 200 and again.json()["id"] == row["id"], again.text

    async def test_two_cues_that_start_together_are_both_shown(self, env, monkeypatch) -> None:
        client, item, con = env
        con.execute("INSERT INTO cue(item_id, seq, start_ms, end_ms, text) VALUES (?, 9, 500, 1200, 'Who is there?')", (item,))
        seen: list[TimedCaption] = []
        real = clip.render_clip

        async def record(*args, **kwargs):
            seen.extend(kwargs["lines"])
            return await real(*args, **kwargs)

        monkeypatch.setattr(clip, "render_clip", record)
        r = await client.post("/api/clip", json={"item": item, "start": 0, "end": 1800, "format": "webp",
                                                 "preset": "small", "follow": True})
        assert r.status_code == 200, r.text
        assert [(line.start_ms, line.end_ms, line.boxes[0].text) for line in seen] == [
            (500, 1500, "Hello there.\nWho is there?")]

    async def test_a_followed_clip_saved_again_after_a_timing_change_is_a_new_piece(self, env) -> None:
        client, item, _ = env
        body = {"from": "clip", "item": item, "start": 0, "end": 3000, "format": "webp", "preset": "small",
                "follow": True}
        first = await client.post("/api/saved", json=body)
        assert first.status_code == 201, first.text
        assert (await client.put(f"/api/items/{item}/offset", json={"sub_offset_ms": 750})).status_code == 200
        after = await client.post("/api/saved", json=body)
        assert after.status_code == 201 and after.json()["id"] != first.json()["id"], after.text

    async def test_a_timing_change_during_a_followed_save_cannot_mix_the_two_offsets(self, env, monkeypatch) -> None:
        """The timing changes after the save noted its offset and before it renders: what is stored must hold the lines
        of the offset it is recorded under."""
        import json

        from plexiac.web import api_media

        client, item, con = env
        seen: list[TimedCaption] = []
        real_render, real_serve = clip.render_clip, api_media._serve

        async def record(*args, **kwargs):
            seen.extend(kwargs["lines"])
            return await real_render(*args, **kwargs)

        async def change_then_serve(request, work):
            monkeypatch.setattr(api_media, "_serve", real_serve)
            assert (await client.put(f"/api/items/{item}/offset", json={"sub_offset_ms": 750})).status_code == 200
            return await real_serve(request, work)

        monkeypatch.setattr(clip, "render_clip", record)
        monkeypatch.setattr(api_media, "_serve", change_then_serve)
        r = await client.post("/api/saved", json={"from": "clip", "item": item, "start": 0, "end": 3000,
                                                  "format": "webp", "preset": "small", "follow": True})
        assert r.status_code == 201, r.text
        assert "offset_ms" not in json.loads(con.execute("SELECT params FROM saved").fetchone()["params"])
        assert seen[0].start_ms == 500                   # the first cue's time under the recorded offset, 0

    @pytest.mark.parametrize(("threads", "measured"), [(4, 388), (8, 418), (16, 477)])
    async def test_a_portrait_mp4_is_admitted_for_at_least_what_it_takes(self, env, sources, monkeypatch, threads,
                                                                         measured) -> None:
        """1080 x 1920 to 720 x 1280 in the shipped image, x264 held at 4 threads whatever the setting (uncapped it
        took 458 MB at 8 and 616 at 16, more than the estimate)."""
        import json
        import subprocess

        from plexiac import settings
        from plexiac.media.runner import Runner

        client, _, con = env
        settings.set(con, "ffmpeg_threads", threads)
        src = sources["plain"].parent / "portrait.mp4"      # inside the media root
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=24:duration=2",
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(src)], check=True)
        item = con.execute("INSERT INTO item(rating_key, library_id, kind, title, duration_ms, media) VALUES "
                           "('tall', 1, 'movie', 'Tall', 2000, ?)", (json.dumps({"file": str(src)}),)).lastrowid
        weights: list[int] = []
        encoder: list[int] = []
        real = Runner.run

        async def record(self, args, **kwargs):
            if "libx264" in args:
                weights.append(kwargs["weight_mb"])
                encoder.append(int(args[len(args) - 1 - args[::-1].index("-threads") + 1]))
            return await real(self, args, **kwargs)

        monkeypatch.setattr(Runner, "run", record)
        r = await client.post("/api/clip", json={"item": item, "start": 0, "end": 1000, "format": "mp4",
                                                 "preset": "full"})
        assert r.status_code == 200, r.text
        assert weights and min(weights) >= measured, weights
        assert max(encoder) <= 4, encoder

    @staticmethod
    async def followed_lines(env, monkeypatch, cues, start, end) -> list[tuple[int, int, str]]:
        client, item, con = env
        for seq, (a, b, text) in enumerate(cues, start=40):
            con.execute("INSERT INTO cue(item_id, seq, start_ms, end_ms, text) VALUES (?, ?, ?, ?, ?)", (item, seq, a, b, text))
        seen: list[TimedCaption] = []
        real = clip.render_clip

        async def record(*args, **kwargs):
            seen.extend(kwargs["lines"])
            return await real(*args, **kwargs)

        monkeypatch.setattr(clip, "render_clip", record)
        r = await client.post("/api/clip", json={"item": item, "start": start, "end": end, "format": "webp",
                                                 "preset": "small", "follow": True})
        assert r.status_code == 200, r.text
        return [(line.start_ms, line.end_ms, line.boxes[0].text) for line in seen]

    async def test_a_cue_starting_a_moment_later_does_not_drop_the_first(self, env, monkeypatch) -> None:
        got = await self.followed_lines(env, monkeypatch, [(5200, 6200, "First"), (5250, 6500, "Second")], 5000, 7000)
        assert got == [(200, 1500, "First\nSecond")]

    async def test_cues_already_on_screen_at_the_start_are_not_glued(self, env, monkeypatch) -> None:
        got = await self.followed_lines(env, monkeypatch, [(5000, 7000, "Old"), (5900, 7500, "New")], 6000, 7500)
        assert got == [(0, 1500, "New")]
