#!/usr/bin/env python3
"""Build the shape-accurate media fixtures the container gate uses.

    python scripts/build_ci_fixtures.py OUT_DIR        # build (idempotent) and write OUT_DIR/manifest.json
    python scripts/build_ci_fixtures.py --key          # print the cache key (script text + FFmpeg version line)

Run it inside the pinned base image so the FFmpeg version is the shipped one. No fonts are needed: every picture comes
from `testsrc2`, which burns in its own timestamp and frame counter. Scenes and per-second colours are encoded in
flat chroma (Cb/Cr) so a still can be identified by colour alone, with no text recognition.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

LONG_SECONDS = 25 * 60
SCENE_SECONDS = 120                       # the long fixture changes colour every two minutes
SUB_SECONDS = 12                          # the subtitle fixture: one distinct colour per second
BITEXACT = ["-fflags", "+bitexact", "-flags:v", "+bitexact", "-map_metadata", "-1"]

MANIFEST_FIELDS = ("name", "tags", "duration", "width", "height", "codec", "pix_fmt", "frame_rate", "field_order", "sar",
                   "color_transfer", "color_primaries", "subtitles", "bytes")


def palette(n: int, radius: float = 80.0) -> list[tuple[int, int]]:
    """n flat chroma pairs (Cb, Cr) spread round the colour circle; strong, well separated hues."""
    return [(round(128 + radius * math.cos(2 * math.pi * i / n + 0.5)), round(128 + radius * math.sin(2 * math.pi * i / n + 0.5)))
            for i in range(n)]


def long_scenes() -> list[dict[str, Any]]:
    pal = palette(7)
    count = -(-LONG_SECONDS // SCENE_SECONDS)
    return [{"start": i * SCENE_SECONDS, "end": min((i + 1) * SCENE_SECONDS, LONG_SECONDS), "cb": pal[i % 7][0], "cr": pal[i % 7][1]}
            for i in range(count)]


def second_colours() -> list[dict[str, int]]:
    return [{"second": s, "cb": cb, "cr": cr} for s, (cb, cr) in enumerate(palette(SUB_SECONDS))]


def _geq_tint(period: int, pal: list[tuple[int, int]]) -> str:
    """geq keeping the luma and replacing chroma by a palette entry chosen from the time (T, in seconds)."""
    idx = f"mod(floor(T/{period}),{len(pal)})"

    def pick(k: int) -> str:
        expr = str(pal[-1][k])
        for i in range(len(pal) - 2, -1, -1):
            expr = f"if(eq({idx},{i}),{pal[i][k]},{expr})"
        return expr
    return f"geq=lum='lum(X,Y)':cb='{pick(0)}':cr='{pick(1)}'"


def cache_key(script_text: str, ffmpeg_version_line: str) -> str:
    return hashlib.sha256((script_text + "\n" + ffmpeg_version_line.strip()).encode()).hexdigest()[:16]


def ffmpeg_version_line() -> str:
    out = subprocess.run(["ffmpeg", "-hide_banner", "-version"], capture_output=True, text=True, check=True).stdout
    return out.splitlines()[0]


def own_key() -> str:
    return cache_key(Path(__file__).read_text(encoding="utf-8"), ffmpeg_version_line())


# ---- one command per fixture ---------------------------------------------------------------------------------------

def _hdr_x265(transfer: str) -> str:
    base = f"colorprim=bt2020:transfer={transfer}:colormatrix=bt2020nc:repeat-headers=1:frame-threads=1:pools=1:log-level=error"
    if transfer == "smpte2084":
        return base + (":hdr10=1:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):"
                       "max-cll=1000,400")
    return base


def commands(out: Path, srt: Path, ass: Path) -> dict[str, list[str]]:
    base = ["ffmpeg", "-v", "error", "-y", "-nostdin"]
    tint_long = _geq_tint(SCENE_SECONDS, palette(7))
    tint_sub = _geq_tint(1, palette(SUB_SECONDS))
    hdr_tags = "setparams=color_primaries=bt2020:color_trc={trc}:colorspace=bt2020nc:range=tv"
    return {
        "long_letterbox.mkv": [*base, "-f", "lavfi", "-i", f"testsrc2=s=256x108:r=5:d={LONG_SECONDS}",
                               "-vf", f"{tint_long},pad=256:144:0:18:black,setsar=1,format=yuv420p", *BITEXACT, "-c:v", "libx264",
                               "-preset", "veryslow", "-crf", "42", "-g", "250", "-threads", "1", "-an", str(out / "long_letterbox.mkv")],
        "uhd_hdr10.mkv": [*base, "-f", "lavfi", "-i", "testsrc2=s=3840x2160:r=24:d=3",
                          "-vf", hdr_tags.format(trc="smpte2084") + ",format=yuv420p10le", *BITEXACT, "-c:v", "libx265", "-preset",
                          "ultrafast", "-crf", "32", "-pix_fmt", "yuv420p10le", "-x265-params", _hdr_x265("smpte2084"), "-an",
                          str(out / "uhd_hdr10.mkv")],
        "uhd_hlg.mkv": [*base, "-f", "lavfi", "-i", "testsrc2=s=3840x2160:r=24:d=3",
                        "-vf", hdr_tags.format(trc="arib-std-b67") + ",format=yuv420p10le", *BITEXACT, "-c:v", "libx265", "-preset",
                        "ultrafast", "-crf", "32", "-pix_fmt", "yuv420p10le", "-x265-params", _hdr_x265("arib-std-b67"), "-an",
                        str(out / "uhd_hlg.mkv")],
        "hd_sdr.mkv": [*base, "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=24:d=3", "-vf", "format=yuv420p", *BITEXACT, "-c:v", "libx264",
                       "-preset", "veryfast", "-crf", "30", "-an", str(out / "hd_sdr.mkv")],
        # 60 progressive pictures a second woven into 30 interlaced frames: every frame holds two moments, so motion combs
        "interlaced_mpeg2.ts": [*base, "-f", "lavfi", "-i", "testsrc2=s=720x480:r=60000/1001:d=3",
                                "-vf", "interlace=scan=tff,setsar=8/9,format=yuv420p", *BITEXACT, "-c:v", "mpeg2video", "-b:v", "3000k",
                                "-flags", "+ildct+ilme", "-top", "1", "-an", "-f", "mpegts", str(out / "interlaced_mpeg2.ts")],
        "anamorphic.mkv": [*base, "-f", "lavfi", "-i", "testsrc2=s=720x480:r=24:d=3", "-vf", "setsar=32/27,format=yuv420p", *BITEXACT,
                           "-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-an", str(out / "anamorphic.mkv")],
        # frames kept on an irregular pattern, stamps preserved, so frame durations really differ
        "vfr.mp4": [*base, "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=8", "-vf",
                    "select='lt(mod(n,7),4)+eq(mod(n,11),0)',format=yuv420p", "-fps_mode", "vfr", *BITEXACT, "-c:v", "libx264",
                    "-preset", "veryfast", "-crf", "30", "-an", str(out / "vfr.mp4")],
        "subs_ass_srt.mkv": [*base, "-f", "lavfi", "-i", f"testsrc2=s=320x240:r=10:d={SUB_SECONDS}", "-i", str(srt), "-i", str(ass),
                             "-vf", tint_sub + ",format=yuv420p", "-map", "0:v", "-map", "1:s", "-map", "2:s", *BITEXACT, "-c:v", "libx264",
                             "-preset", "veryfast", "-crf", "30", "-c:s:0", "srt", "-c:s:1", "ass", "-metadata:s:s:0", "language=eng",
                             "-metadata:s:s:1", "language=eng", str(out / "subs_ass_srt.mkv")],
    }


TAGS = {
    "long_letterbox.mkv": ["long", "letterbox", "scenes", "low-res", "h264"],
    "uhd_hdr10.mkv": ["4k", "hdr10", "hevc", "main10"],
    "uhd_hlg.mkv": ["4k", "hlg", "hevc", "main10"],
    "hd_sdr.mkv": ["1080p", "sdr", "h264", "small-job"],
    "interlaced_mpeg2.ts": ["interlaced", "mpeg2", "transport-stream", "480i"],
    "anamorphic.mkv": ["anamorphic", "non-square-pixels"],
    "vfr.mp4": ["variable-frame-rate"],
    "subs_ass_srt.mkv": ["embedded-subtitles", "ass", "srt", "per-second-colour"],
}

SUB_WORDS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven"]


def sub_lines() -> list[tuple[int, str]]:
    """One line per second; the text names the second, so a search hit can be checked against the picture."""
    return [(s, f"The marker is at second {SUB_WORDS[s]} exactly.") for s in range(SUB_SECONDS)]


def _stamp(sec: float, sep: str) -> str:
    ms = round(sec * 1000)
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02}{sep}{ms % 1000:03}"


def srt_text() -> str:
    return "".join(f"{i + 1}\n{_stamp(s, ',')} --> {_stamp(s + 0.9, ',')}\n{t}\n\n" for i, (s, t) in enumerate(sub_lines()))


def ass_text() -> str:
    def at(sec: float) -> str:
        cs = round(sec * 100)
        return f"{cs // 360000}:{cs // 6000 % 60:02}:{cs // 100 % 60:02}.{cs % 100:02}"
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 320\nPlayResY: 240\n\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,Sans,16,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    return head + "".join(f"Dialogue: 0,{at(s)},{at(s + 0.9)},Default,,0,0,0,,Ass line {SUB_WORDS[s]}\n" for s, _ in sub_lines())


# ---- manifest ------------------------------------------------------------------------------------------------------

def _rate(text: str) -> float:
    a, _, b = (text or "0/1").partition("/")
    den = float(b or 1)
    return round(float(a) / den, 3) if den else 0.0


def describe(path: Path) -> dict[str, Any]:
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                                      capture_output=True, text=True, check=True).stdout)
    streams = probe["streams"]
    v = next(s for s in streams if s["codec_type"] == "video")
    return {"name": path.name, "tags": TAGS.get(path.name, []), "duration": round(float(probe["format"]["duration"]), 3),
            "width": v["width"], "height": v["height"], "codec": v["codec_name"], "pix_fmt": v.get("pix_fmt"),
            "frame_rate": _rate(v.get("avg_frame_rate", "0/1")), "field_order": v.get("field_order", "unknown"),
            "sar": v.get("sample_aspect_ratio", "1:1"), "color_transfer": v.get("color_transfer"),
            "color_primaries": v.get("color_primaries"),
            "subtitles": [{"index": s["index"], "codec": s["codec_name"], "language": (s.get("tags") or {}).get("language")}
                          for s in streams if s["codec_type"] == "subtitle"],
            "bytes": path.stat().st_size}


def extras() -> dict[str, dict[str, Any]]:
    return {"long_letterbox.mkv": {"scenes": long_scenes(), "letterbox": {"bar_top": 18, "bar_bottom": 18, "frame_height": 144}},
            "subs_ass_srt.mkv": {"second_colours": second_colours(), "lines": [{"second": s, "text": t} for s, t in sub_lines()]}}


def validate_manifest(m: dict[str, Any]) -> list[str]:
    """Problems with a manifest, empty when it is well formed."""
    problems: list[str] = []
    if not isinstance(m.get("key"), str) or not m["key"]:
        problems.append("key missing")
    if not isinstance(m.get("ffmpeg"), str):
        problems.append("ffmpeg version line missing")
    files = m.get("files")
    if not isinstance(files, list) or not files:
        return [*problems, "files missing"]
    for f in files:
        for field in MANIFEST_FIELDS:
            if field not in f:
                problems.append(f"{f.get('name', '?')}: {field} missing")
    return problems


def verify(files: list[dict[str, Any]]) -> list[str]:
    """The facts each fixture exists to show, checked on the real files."""
    by = {f["name"]: f for f in files}
    bad: list[str] = []

    def need(ok: bool, text: str) -> None:
        if not ok:
            bad.append(text)
    for name, trc in (("uhd_hdr10.mkv", "smpte2084"), ("uhd_hlg.mkv", "arib-std-b67")):
        f = by[name]
        need((f["width"], f["height"], f["codec"]) == (3840, 2160, "hevc"), f"{name}: not 4K HEVC")
        need(f["pix_fmt"] == "yuv420p10le", f"{name}: not 10-bit")
        need(f["color_transfer"] == trc and f["color_primaries"] == "bt2020", f"{name}: colour tags missing ({f['color_transfer']})")
    need(by["interlaced_mpeg2.ts"]["field_order"] in ("tt", "tb"), "interlaced_mpeg2.ts: not top-field-first interlaced")
    need(by["interlaced_mpeg2.ts"]["codec"] == "mpeg2video", "interlaced_mpeg2.ts: not MPEG-2")
    need(by["anamorphic.mkv"]["sar"] == "32:27", f"anamorphic.mkv: SAR {by['anamorphic.mkv']['sar']}")
    need(len(by["subs_ass_srt.mkv"]["subtitles"]) == 2, "subs_ass_srt.mkv: expected two subtitle tracks")
    need(abs(by["long_letterbox.mkv"]["duration"] - LONG_SECONDS) < 2, "long_letterbox.mkv: wrong duration")
    return bad


def distinct_gaps(stamps: list[float]) -> int:
    """How many different gaps lie between consecutive presentation times (more than one means variable frame rate)."""
    ordered = sorted(stamps)
    return len({round(b - a, 4) for a, b in itertools.pairwise(ordered)})


def vfr_distinct_durations(path: Path) -> int:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time", "-of", "csv=p=0",
                          str(path)], capture_output=True, text=True, check=True).stdout.split()
    return distinct_gaps([float(x.strip(",")) for x in out if x.strip(",")])


def build(out: Path) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    key, version = own_key(), ffmpeg_version_line()
    manifest_path = out / "manifest.json"
    if manifest_path.is_file():
        old = json.loads(manifest_path.read_text(encoding="utf-8"))
        if old.get("key") == key and not validate_manifest(old) and all((out / f["name"]).is_file() for f in old["files"]):
            return old
    srt, ass = out / ".subs.srt", out / ".subs.ass"
    srt.write_text(srt_text(), encoding="utf-8")
    ass.write_text(ass_text(), encoding="utf-8")
    try:
        for name, cmd in commands(out, srt, ass).items():
            print(f"building {name}", file=sys.stderr, flush=True)
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                raise SystemExit(f"FFmpeg failed for {name}:\n{r.stderr[-1500:]}")
    finally:
        srt.unlink(missing_ok=True)
        ass.unlink(missing_ok=True)
    ex = extras()
    files = [{**describe(out / name), **ex.get(name, {})} for name in sorted(TAGS)]
    manifest = {"key": key, "ffmpeg": version, "files": files}
    problems = validate_manifest(manifest) + verify(files)
    if vfr_distinct_durations(out / "vfr.mp4") < 2:
        problems.append("vfr.mp4: every frame has the same duration")
    if problems:
        raise SystemExit("fixture check failed:\n  " + "\n  ".join(problems))
    manifest_path.write_text(json.dumps(manifest, indent=1, sort_keys=True), encoding="utf-8")
    return manifest


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("out", nargs="?", type=Path)
    p.add_argument("--key", action="store_true", help="print the cache key and exit")
    a = p.parse_args()
    if a.key:
        print(own_key())
        return 0
    if a.out is None:
        p.error("an output directory is required unless --key is given")
    m = build(a.out)
    for f in m["files"]:
        print(f"{f['name']:<22}{f['bytes']:>10} bytes  {f['width']}x{f['height']} {f['codec']} {f['pix_fmt']}")
    print(f"fixtures ready in {a.out} (key {m['key']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
