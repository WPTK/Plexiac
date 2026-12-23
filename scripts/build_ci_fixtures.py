#!/usr/bin/env python3
"""Build the shape-accurate media fixtures the container gate uses.

    python scripts/build_ci_fixtures.py OUT_DIR [--speech-sample WAV]   # build (idempotent), write OUT_DIR/manifest.json
    python scripts/build_ci_fixtures.py --key [--speech-sample WAV]     # print the cache key

Run it inside the pinned base image so the FFmpeg version is the shipped one. No fonts are needed: every picture comes
from `testsrc2`, which burns in its own timestamp and frame counter. Scenes and per-second colours are encoded in
flat chroma (Cb/Cr) so a still can be identified by colour alone, with no text recognition.

The optional readers' fixtures (picture subtitles, closed captions, speech) come from the generators in
`scripts/generators`. The speech one is built only when a recording is handed in with `--speech-sample`: nothing here
records or downloads a voice. The cache key covers this file, every generator file, the FFmpeg version line and the
recording (its content, or "none").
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

GENERATORS = Path(__file__).resolve().parent / "generators"
sys.path.insert(0, str(GENERATORS.parent))        # `from generators.pgs import ...`, whichever way this file was loaded

LONG_SECONDS = 25 * 60
SCENE_SECONDS = 120                       # the long fixture changes colour every two minutes
SUB_SECONDS = 12                          # the subtitle fixture: one distinct colour per second
READER_SECONDS = 60                       # the picture and caption fixtures: about a minute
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


def cache_key(script_text: str, ffmpeg_version_line: str, extra: str = "") -> str:
    """`extra` is everything else the fixtures are built from (the generator files, the recording); empty adds nothing."""
    text = script_text + "\n" + ffmpeg_version_line.strip() + (("\n" + extra) if extra else "")
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def ffmpeg_version_line() -> str:
    out = subprocess.run(["ffmpeg", "-hide_banner", "-version"], capture_output=True, text=True, check=True).stdout  # noqa: S607 - argument list built by our own code, no shell; the program is found on PATH on purpose
    return out.splitlines()[0]


def sample_tag(speech_sample: Path | None) -> str:
    """What the key says about the recording: its content hash, or "none" when none was handed in."""
    if speech_sample is None:
        return "speech:none"
    return "speech:" + hashlib.sha256(Path(speech_sample).read_bytes()).hexdigest()


def key_extra(speech_sample: Path | None = None, generators: Path = GENERATORS) -> str:
    """The files the readers' fixtures are built from besides this one, and the recording."""
    parts = [f"{p.name}:{hashlib.sha256(p.read_bytes()).hexdigest()}" for p in sorted(generators.glob("*.py"))]
    return "\n".join([*parts, sample_tag(speech_sample)])


def own_key(speech_sample: Path | None = None) -> str:
    return cache_key(Path(__file__).read_text(encoding="utf-8"), ffmpeg_version_line(), key_extra(speech_sample))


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


# ---- the optional readers' fixtures ---------------------------------------------------------------------------------------

PICTURES, CAPTIONS, SPEECH = "reader_pictures.mkv", "reader_captions.m2v", "reader_speech.mkv"
READER_TAGS = {
    PICTURES: ["reader", "picture-subtitles", "pgs", "english", "other-language-decoy"],
    CAPTIONS: ["reader", "closed-captions", "mpeg2", "a53"],
    SPEECH: ["reader", "speech", "recording"],
}
# Each fixture says which lane reads it and which word the gate searches for. The picture file also carries a track tagged
# Japanese whose text is a word the English track never says: if that track were read, the word would be found.
PICTURE_CUES = [(5000, 7500, "Where did you put the keys"), (20000, 22500, "That is not what he said"),
                (40000, 42500, "I think we should go now")]
OTHER_TRACK_CUES = [(12000, 14500, "Zebra quarry whistle")]
CAPTION_LINES = ["THE TRAIN LEAVES AT NOON", "THE LIBRARY OPENS MONDAY", "PLEASE CLOSE THE WINDOW", "WATER THE GARDEN TONIGHT",
                 "THAT IS ALL FOR TODAY"]
READER_FACTS: dict[str, dict[str, Any]] = {
    PICTURES: {"lane": "ocr", "word": "keys", "other_word": "quarry"},
    CAPTIONS: {"lane": "captions", "word": "library"},
    SPEECH: {"lane": "speech", "word": "country"},       # the recording is a public-domain speech that says it
}


def build_pictures(out: Path, ffmpeg: str = "ffmpeg") -> None:
    """A minute of video with an English picture-subtitle track and one tagged Japanese. The tracks are written by hand
    (FFmpeg cannot encode them from text) and muxed with stream copy."""
    from generators.pgs import make_subtitled, make_sup
    first = out / ".pictures-first.mkv"
    other = make_sup(out / ".pictures-other.sup", OTHER_TRACK_CUES)
    try:
        make_subtitled(ffmpeg, first, PICTURE_CUES, language="eng", seconds=READER_SECONDS)
        subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(first), "-i", str(other), "-map", "0", "-map", "1:s",  # noqa: S603 - argument list built by our own code, no shell
                        "-c", "copy", "-metadata:s:s:1", "language=jpn", str(out / PICTURES)], check=True)
    finally:
        first.unlink(missing_ok=True)
        other.unlink(missing_ok=True)
        first.with_suffix(".sup").unlink(missing_ok=True)


def build_captions(out: Path, ffmpeg: str = "ffmpeg") -> None:
    """A minute of MPEG-2 video with closed captions in its stream (a line every ten seconds)."""
    from generators.a53 import make_captioned, roll_up_script
    make_captioned(ffmpeg, out / CAPTIONS, roll_up_script(CAPTION_LINES, 300), seconds=READER_SECONDS)


def build_speech(out: Path, sample: Path, ffmpeg: str = "ffmpeg") -> None:
    """The recording as the English audio of a short title (a small generated picture, no subtitle track). The video is
    stream 0 and the audio stream 1."""
    subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(sample), "-f", "lavfi", "-i", "testsrc2=s=160x90:r=10",  # noqa: S603 - argument list built by our own code, no shell
                    "-map", "1:v", "-map", "0:a", "-c:v", "libx264", "-preset", "veryfast", "-crf", "40", "-c:a", "aac",
                    "-b:a", "96k", "-metadata:s:a:0", "language=eng", "-shortest", str(out / SPEECH)], check=True)


def build_readers(out: Path, speech_sample: Path | None) -> list[str]:
    """Build the readers' fixtures; the speech one only when a recording was handed in. Returns the names built."""
    build_pictures(out)
    build_captions(out)
    names = [PICTURES, CAPTIONS]
    if speech_sample is not None:
        build_speech(out, speech_sample)
        names.append(SPEECH)
    return names


# ---- manifest ------------------------------------------------------------------------------------------------------

def _rate(text: str) -> float:
    a, _, b = (text or "0/1").partition("/")
    den = float(b or 1)
    return round(float(a) / den, 3) if den else 0.0


def duration_of(path: Path, probe: dict[str, Any], video: dict[str, Any]) -> float:
    """The container's duration; for a bare video stream (which has none) the packet count over the frame rate."""
    for text in ((probe.get("format") or {}).get("duration"), video.get("duration")):
        if text not in (None, "N/A"):
            return float(text)
    out = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0", "-show_entries",  # noqa: S603, S607 - argument list built by our own code, no shell; the program is found on PATH on purpose
                          "stream=nb_read_packets,r_frame_rate", "-of", "json", str(path)], capture_output=True, text=True, check=True)
    s = json.loads(out.stdout)["streams"][0]
    return int(s["nb_read_packets"]) / (_rate(s["r_frame_rate"]) or 1.0)


def describe(path: Path) -> dict[str, Any]:
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],  # noqa: S603, S607 - argument list built by our own code, no shell; the program is found on PATH on purpose
                                      capture_output=True, text=True, check=True).stdout)
    streams = probe["streams"]
    v = next(s for s in streams if s["codec_type"] == "video")
    return {"name": path.name, "tags": {**TAGS, **READER_TAGS}.get(path.name, []), "duration": round(duration_of(path, probe, v), 3),
            "width": v["width"], "height": v["height"], "codec": v["codec_name"], "pix_fmt": v.get("pix_fmt"),
            "frame_rate": _rate(v.get("avg_frame_rate", "0/1")), "field_order": v.get("field_order", "unknown"),
            "sar": v.get("sample_aspect_ratio", "1:1"), "color_transfer": v.get("color_transfer"),
            "color_primaries": v.get("color_primaries"),
            "subtitles": [{"index": s["index"], "codec": s["codec_name"], "language": (s.get("tags") or {}).get("language")}
                          for s in streams if s["codec_type"] == "subtitle"],
            "audio": [{"index": s["index"], "codec": s["codec_name"], "language": (s.get("tags") or {}).get("language")}
                      for s in streams if s["codec_type"] == "audio"],
            "bytes": path.stat().st_size}


def extras() -> dict[str, dict[str, Any]]:
    return {"long_letterbox.mkv": {"scenes": long_scenes(), "letterbox": {"bar_top": 18, "bar_bottom": 18, "frame_height": 144}},
            "subs_ass_srt.mkv": {"second_colours": second_colours(), "lines": [{"second": s, "text": t} for s, t in sub_lines()]},
            **{name: {"reader": facts} for name, facts in READER_FACTS.items()}}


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
    if PICTURES in by:
        tracks = [(t["codec"], t["language"]) for t in by[PICTURES]["subtitles"]]
        need(tracks == [("hdmv_pgs_subtitle", "eng"), ("hdmv_pgs_subtitle", "jpn")], f"{PICTURES}: tracks are {tracks}")
    if CAPTIONS in by:
        need(by[CAPTIONS]["codec"] == "mpeg2video" and not by[CAPTIONS]["subtitles"], f"{CAPTIONS}: not a plain MPEG-2 stream")
    if SPEECH in by:
        need([(a["index"], a["language"]) for a in by[SPEECH]["audio"]] == [(1, "eng")], f"{SPEECH}: audio is {by[SPEECH]['audio']}")
        need(not by[SPEECH]["subtitles"], f"{SPEECH}: has a subtitle track")
    return bad


def distinct_gaps(stamps: list[float]) -> int:
    """How many different gaps lie between consecutive presentation times (more than one means variable frame rate)."""
    ordered = sorted(stamps)
    return len({round(b - a, 4) for a, b in itertools.pairwise(ordered)})


def vfr_distinct_durations(path: Path) -> int:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time", "-of", "csv=p=0",  # noqa: S603, S607 - argument list built by our own code, no shell; the program is found on PATH on purpose
                          str(path)], capture_output=True, text=True, check=True).stdout.split()
    return distinct_gaps([float(x.strip(",")) for x in out if x.strip(",")])


def build(out: Path, speech_sample: Path | None = None) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    if speech_sample is not None and not Path(speech_sample).is_file():
        raise SystemExit(f"the speech recording {speech_sample} does not exist")
    key, version = own_key(speech_sample), ffmpeg_version_line()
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
            r = subprocess.run(cmd, capture_output=True, text=True)  # noqa: S603 - argument list built by our own code, no shell
            if r.returncode != 0:
                raise SystemExit(f"FFmpeg failed for {name}:\n{r.stderr[-1500:]}")
    finally:
        srt.unlink(missing_ok=True)
        ass.unlink(missing_ok=True)
    reader_names = build_readers(out, speech_sample)
    ex = extras()
    files = [{**describe(out / name), **ex.get(name, {})} for name in [*sorted(TAGS), *reader_names]]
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
    p.add_argument("--speech-sample", type=Path, default=None,
                   help="a recording of English speech: with it the speech fixture is built, without it that fixture is left out")
    a = p.parse_args()
    if a.key:
        if a.speech_sample is not None and not a.speech_sample.is_file():
            p.error(f"the speech recording {a.speech_sample} does not exist")
        print(own_key(a.speech_sample))
        return 0
    if a.out is None:
        p.error("an output directory is required unless --key is given")
    m = build(a.out, a.speech_sample)
    for f in m["files"]:
        print(f"{f['name']:<22}{f['bytes']:>10} bytes  {f['width']}x{f['height']} {f['codec']} {f['pix_fmt']}")
    print(f"fixtures ready in {a.out} (key {m['key']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
