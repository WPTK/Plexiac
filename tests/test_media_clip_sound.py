"""MP4 clips with sound: one stereo AAC track cut like the picture, optional, counted in the size budget.

Sources are generated with FFmpeg's lavfi (a sine tone, never real media). Every request goes through the public
entry points: the HTTP endpoint and `clip.render_clip`.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import httpx
import numpy as np
import pytest

from plexiac import settings
from plexiac.config import Config
from plexiac.media import clip
from plexiac.web.app import create_app
from test_media_clip import COMMON, facts, make_ctx
from test_web_api import FakeCrawler, FakeSearcher

GOLDEN = Path(__file__).parent / "data" / "clip_argv_golden.json"
ffmpeg_only = [pytest.mark.ffmpeg, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")]
CHANGE_S = 12.0                  # picture changes colour and a 1 kHz tone starts here in the sync sources
SYNC_FROM_MS, SYNC_TO_MS = 11_000, 14_000
H264 = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "25"]
MPEG2 = ["-c:v", "mpeg2video", "-flags", "+ilme+ildct", "-top", "1", "-b:v", "2M", "-c:a", "mp2"]


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, capture_output=True)


def probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-of", "json", "-show_streams", "-show_format", str(path)],
                         check=True, capture_output=True)
    return json.loads(out.stdout)


def kinds(doc: dict, kind: str) -> list[dict]:
    return [s for s in doc["streams"] if s["codec_type"] == kind]


def sync_source(path: Path, codec: list[str], size: str) -> Path:
    """15 s: black and silent for 12 s, then white with a 1 kHz tone."""
    graph = (f"color=c=black:s={size}:r=25:d={CHANGE_S}[b];color=c=white:s={size}:r=25:d=3[w];[b][w]concat=n=2:v=1:a=0[v];"
             f"anullsrc=r=48000:cl=stereo:d={CHANGE_S}[s];sine=f=1000:r=48000:d=3,aformat=channel_layouts=stereo[t];"
             "[s][t]concat=n=2:v=0:a=1[a]")
    ffmpeg("-filter_complex", graph, "-map", "[v]", "-map", "[a]", *codec, str(path))
    return path


def tone_source(path: Path, seconds: int, size: str, *audio: str) -> Path:
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25", *audio, "-t", str(seconds), *H264, "-c:a", "aac",
           "-shortest", str(path))
    return path


@pytest.fixture(scope="module")
def media_dir(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("soundsrc")
    sync_source(root / "sync.mp4", [*H264, "-c:a", "aac"], "160x120")
    sync_source(root / "sync.mpg", MPEG2, "320x240")
    tone_source(root / "tone.mp4", 6, "320x180", "-f", "lavfi", "-i", "sine=f=440:r=48000")
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-t", "6", *H264, str(root / "mute.mp4"))
    # two audio tracks: the first is 5.1 at 1 kHz, the second stereo at 300 Hz
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine=f=1000:r=48000",
           "-f", "lavfi", "-i", "sine=f=300:r=48000", "-filter_complex",
           "[1:a]aformat=channel_layouts=5.1[s];[2:a]aformat=channel_layouts=stereo[t]", "-map", "0:v", "-map", "[s]",
           "-map", "[t]", "-t", "6", *H264, "-c:a", "aac", "-shortest", str(root / "multi.mp4"))
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=480x270:rate=25", "-f", "lavfi", "-i", "anoisesrc=c=pink:r=48000:a=0.5",
           "-t", "60", *H264, "-c:a", "aac", "-b:a", "192k", "-shortest", str(root / "long.mp4"))
    return root


def _add(con: sqlite3.Connection, title: str, file: Path, duration_ms: int) -> int:
    con.execute("INSERT OR IGNORE INTO library(id, plex_key, title, kind) VALUES (1, '1', 'Generated', 'movie')")
    return con.execute("INSERT INTO item(rating_key, library_id, kind, title, duration_ms, media) "
                       "VALUES (?, 1, 'movie', ?, ?, ?)",
                       (f"rk-{title}", title, duration_ms, json.dumps({"file": str(file)}))).lastrowid


@pytest.fixture
async def env(tmp_path, media_dir):
    cfg = Config(tmp_path / "data", media_dir, "127.0.0.1", 0)
    app = create_app(cfg, crawler=FakeCrawler(), searcher_factory=lambda con: FakeSearcher([]))
    async with app.router.lifespan_context(app):
        con = app.state.con
        settings.set(con, "auto_crop", False)
        settings.set(con, "clip_max_s", {"gif": 8, "webp": 10, "mp4": 60})
        ids = {name: _add(con, name, media_dir / f"{name}", dur) for name, dur in
               (("sync.mp4", 15000), ("sync.mpg", 15000), ("tone.mp4", 6000), ("mute.mp4", 6000), ("multi.mp4", 6000),
                ("long.mp4", 60000))}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=300) as client:
            yield client, ids


async def make_clip(client, ids, name: str, tmp_path: Path, start=0, end=4000, **extra) -> tuple[httpx.Response, Path]:
    r = await client.post("/api/clip", json={"item": ids[name], "start": start, "end": end, "format": "mp4", **extra})
    out = tmp_path / "out.mp4"
    out.write_bytes(r.content)
    return r, out


def decode_audio(path: Path) -> np.ndarray:
    out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", "48000",
                          "-f", "f32le", "-"], check=True, capture_output=True)
    return np.frombuffer(out.stdout, dtype="<f4")


def first_white_s(path: Path) -> float:
    out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:v:0", "-vf",
                          "scale=4:4,format=gray", "-f", "rawvideo", "-"], check=True, capture_output=True)
    shots = np.frombuffer(out.stdout, dtype=np.uint8).reshape(-1, 16).mean(axis=1)
    fps = float(kinds(probe(path), "video")[0]["avg_frame_rate"].split("/")[0]) / float(
        kinds(probe(path), "video")[0]["avg_frame_rate"].split("/")[1])
    return int(np.argmax(shots > 128)) / fps


# --- the picture and the sound ----------------------------------------------------------------------------------

pytestmark = ffmpeg_only


async def test_sound_gives_one_stereo_aac_track_and_one_video_stream(env, tmp_path) -> None:
    client, ids = env
    r, out = await make_clip(client, ids, "tone.mp4", tmp_path, sound=True)
    assert r.status_code == 200, r.text
    doc = probe(out)
    audio = kinds(doc, "audio")
    assert len(audio) == 1 and (audio[0]["codec_name"], audio[0]["channels"], audio[0]["sample_rate"]) == ("aac", 2, "48000")
    assert len(kinds(doc, "video")) == 1 and len(doc["streams"]) == 2
    assert 0.9 * 128_000 < int(audio[0]["bit_rate"]) < 1.1 * 128_000
    assert out.read_bytes().index(b"moov") < 4096                      # +faststart


async def test_a_clip_without_the_flag_is_silent(env, tmp_path) -> None:
    client, ids = env
    _, out = await make_clip(client, ids, "tone.mp4", tmp_path)
    assert kinds(probe(out), "audio") == []


async def test_audio_and_video_have_the_requested_length(env, tmp_path) -> None:
    client, ids = env
    r, out = await make_clip(client, ids, "tone.mp4", tmp_path, start=1000, end=4000, sound=True, preset="full")
    assert r.status_code == 200
    doc = probe(out)
    frame = 1 / 24
    audio, video = (float(kinds(doc, k)[0]["duration"]) for k in ("audio", "video"))
    assert abs(audio - video) <= frame
    assert audio == pytest.approx(3.0, abs=frame) and video == pytest.approx(3.0, abs=frame)
    assert len(decode_audio(out)) / 48000 == pytest.approx(3.0, abs=frame)


@pytest.mark.parametrize("name", ["sync.mp4", "sync.mpg"])           # the normal seek and the hybrid seek
async def test_the_tone_starts_with_the_picture_change(env, tmp_path, name) -> None:
    client, ids = env
    r, out = await make_clip(client, ids, name, tmp_path, start=SYNC_FROM_MS, end=SYNC_TO_MS, sound=True, preset="full")
    assert r.status_code == 200, r.text
    expected = CHANGE_S - SYNC_FROM_MS / 1000
    pcm = decode_audio(out)
    tone = int(np.argmax(np.abs(pcm) > 0.1)) / 48000
    picture = first_white_s(out)
    assert abs(tone - picture) < 0.05, (tone, picture)
    assert abs(tone - expected) < 0.06 and abs(picture - expected) < 0.06, (tone, picture, expected)


async def test_a_source_without_audio_gives_a_silent_clip(env, tmp_path) -> None:
    client, ids = env
    r, out = await make_clip(client, ids, "mute.mp4", tmp_path, sound=True)
    assert r.status_code == 200, r.text
    doc = probe(out)
    assert kinds(doc, "audio") == [] and len(kinds(doc, "video")) == 1


async def test_two_tracks_and_surround_become_one_stereo_track_of_the_first(env, tmp_path) -> None:
    client, ids = env
    r, out = await make_clip(client, ids, "multi.mp4", tmp_path, sound=True)
    assert r.status_code == 200, r.text
    audio = kinds(probe(out), "audio")
    assert len(audio) == 1 and audio[0]["channels"] == 2
    pcm = decode_audio(out)[48000:96000 + 48000]
    peak = np.fft.rfftfreq(len(pcm), 1 / 48000)[int(np.argmax(np.abs(np.fft.rfft(pcm))))]
    assert abs(peak - 1000) < 20                                         # the first track, not the 300 Hz one


@pytest.mark.parametrize("fmt", ["gif", "webp"])
async def test_sound_is_refused_for_image_formats(env, fmt) -> None:
    client, ids = env
    r = await client.post("/api/clip", json={"item": ids["tone.mp4"], "start": 0, "end": 2000, "format": fmt, "sound": True})
    assert r.status_code == 422 and "MP4" in r.json()["error"]
    ok = await client.post("/api/clip", json={"item": ids["tone.mp4"], "start": 0, "end": 2000, "format": fmt, "sound": False})
    assert ok.status_code == 200


# --- cache ------------------------------------------------------------------------------------------------------

async def test_the_cache_keeps_sound_and_silence_apart(tmp_path, media_dir) -> None:
    ctx, item = make_ctx(tmp_path, media_dir / "tone.mp4")
    silent = await clip.render_clip(ctx, item, 0, 3000, fmt="mp4")
    loud = await clip.render_clip(ctx, item, 0, 3000, fmt="mp4", sound=True)
    again = await clip.render_clip(ctx, item, 0, 3000, fmt="mp4", sound=True)
    assert silent.path != loud.path and loud.path == again.path
    assert kinds(probe(silent.path), "audio") == [] and len(kinds(probe(loud.path), "audio")) == 1
    assert (await clip.render_clip(ctx, item, 0, 3000, fmt="mp4")).path == silent.path


async def test_sound_is_refused_below_the_endpoint_too(tmp_path, media_dir) -> None:
    ctx, item = make_ctx(tmp_path, media_dir / "tone.mp4")
    with pytest.raises(ValueError, match="mp4"):
        await clip.render_clip(ctx, item, 0, 2000, fmt="gif", sound=True)


# --- size presets -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("preset", ["small", "universal"])
async def test_a_size_preset_holds_with_sound_at_the_longest_span(env, tmp_path, preset) -> None:
    client, ids = env
    r, out = await make_clip(client, ids, "long.mp4", tmp_path, start=0, end=60_000, preset=preset, sound=True)
    assert r.status_code == 200, r.text
    budget = clip.PRESETS[preset].budget_bytes
    assert len(r.content) <= budget and r.headers["x-plexiac-over-budget"] == "0", (len(r.content), budget)
    assert len(kinds(probe(out), "audio")) == 1


def test_the_video_budget_is_the_preset_less_the_audio() -> None:
    for name, p in clip.PRESETS.items():
        for dur in (4_000, 20_000, 60_000):
            audio = clip.audio_kbps(p.budget_bytes, dur)
            assert 32 <= audio <= 128
            if p.budget_bytes is None:
                assert audio == 128 and clip.maxrate_kbps(None, dur, audio) is None
                continue
            total = clip.maxrate_kbps(p.budget_bytes, dur)
            video = clip.maxrate_kbps(p.budget_bytes, dur, audio)
            assert video + audio <= total + 1 and audio <= 0.35 * total + 1, (name, dur)


# --- sound=False leaves every command line as it was ------------------------------------------------------------

def test_silent_command_lines_match_the_ones_before_the_change() -> None:
    golden = json.loads(GOLDEN.read_text())
    now: dict[str, list[str]] = {}
    for fn, f in {"plain": facts(), "hybrid": facts(interlaced=True, codec="mpeg2video"), "hdr": facts(hdr="HDR10")}.items():
        for pname, p in clip.PRESETS.items():
            shape = clip.shape_for(f, None, p)
            rate = clip.maxrate_kbps(p.budget_bytes, 4000)
            for cap in (None, "cap.png"):
                kw = dict(shape=shape, crop=None, caption_png=cap)
                k = f"{fn}/{pname}/{'cap' if cap else 'nocap'}"
                now[k + "/mp4"] = clip.mp4_cmd(f, 5000, 4000, "o.mp4", maxrate_kbps=rate, **kw)
                now[k + "/webp"] = clip.webp_cmd(f, 5000, 4000, "o.webp", **kw)
                now[k + "/palette"] = clip.gif_palette_cmd(f, 5000, 4000, "p.png", **kw)
                now[k + "/gif"] = clip.gif_render_cmd(f, 5000, 4000, "p.png", "o.gif", **kw)
    assert {k: strip_threads(v) for k, v in now.items()} == {k: strip_threads(v) for k, v in golden.items()}


def strip_threads(cmd: list[str]) -> list[str]:
    """`cmd` without its thread options, so the golden keeps proving the rest of each command line is unchanged."""
    out: list[str] = []
    skip = False
    for arg in cmd:
        if skip:
            skip = False
        elif arg in ("-threads", "-filter_threads", "-filter_complex_threads"):
            skip = True
        else:
            out.append(arg)
    return out


@pytest.mark.parametrize("changes", [{}, {"interlaced": True}, {"codec": "mpeg2video"}])
def test_sound_command_follows_the_picture_seek(changes) -> None:
    f = facts(**changes)
    cmd = clip.mp4_cmd(f, 12_000, 3_000, "o.mp4", **COMMON, sound=True)
    assert "-an" not in cmd and cmd[cmd.index("-map", cmd.index("[o]")) + 1] == "0:a:0?"
    assert cmd[cmd.index("-c:a") + 1] == "aac" and cmd[cmd.index("-ac") + 1] == "2" and cmd[cmd.index("-ar") + 1] == "48000"
    assert cmd[cmd.index("-b:a") + 1] == "128k"
    if changes:
        assert cmd.count("-ss") == 2 and cmd.index("-ss", cmd.index("-i")) > cmd.index("-i")   # the output-side seek covers audio
    run_in = "10.000" if changes else "0.000"                      # the hybrid shape's output-side seek
    assert cmd[cmd.index("-af") + 1].endswith(f"atrim=start={run_in}:duration=3.000000")      # 45 frames at 15 fps
