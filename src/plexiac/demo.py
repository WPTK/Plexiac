"""A complete demo data directory with no Plex server: invented shows and films, invented dialogue, generated video.

`build()` writes what `plex/sync.py` and the crawler would have written (library and item rows, cues through the real
`index_item`, the vocabulary), points the path mapping at the demo media and leaves the Plex connection unset.
Everything is seeded, so two builds give the same text and the same ids. It never reads a real library: the only
inputs are the folder it is given and FFmpeg.

`demo_app()` is the one test-only switch that makes the setup check answer "done" without a Plex server. It refuses
to work unless the data directory carries the marker file `build()` writes, so it cannot be turned on for a real one.
"""
from __future__ import annotations

import glob
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from plexiac import db, settings
from plexiac.config import Config
from plexiac.index.sqlite_engine import SqliteTextIndex
from plexiac.index.store import index_item, refresh_vocab
from plexiac.models import Cue
from plexiac.textnorm import display_text

MARKER = "demo-data.json"           # written into the data directory; demo_app() refuses a directory without it
MEDIA_DIR = "demo-media"
PLEX_PREFIX = "/demo"               # the path every item claims; the path mapping translates it to the real folder
BASE_TIME = 1_760_000_000           # fixed "added" time so two builds agree
DURATION_S = 90
GAP_S = 9                           # silence between scenes, longer than the default scene gap (6 s)

# ---- invented content ------------------------------------------------------------------------------------------

CATCHPHRASES = ["Are you kidding?", "That was my seat.", "We should go.", "Not on my watch.", "I told you so.",
                "Give me a minute.", "You can't be serious.", "Let's not do this again."]

# Phrases that run across two cues, so a multi-line match exists in every item.
SPLIT_PAIRS = [("Wait, are you", "kidding me right now?"), ("Excuse me, that was", "my seat."),
               ("It is late, we should", "go before the rain starts."), ("Honestly, are you", "kidding?"),
               ("No, no, that was", "my seat, I put my coat on it.")]

COMMON = [
    "Did you leave the lights on again?", "I made too much soup, so you are staying.", "Where did you park the van?",
    "The kettle is broken, I think.", "Hand me that blue folder, please.", "Nobody told me the shop closed early.",
    "It smells like rain out there.", "I can be ready in ten minutes.", "Have you seen my other glove?",
    "Tell her the delivery is late.", "That is not what I said.", "You always do this on Tuesdays.",
    "Somebody has to count the change.", "I will take the long way round.", "The phone has been ringing all morning.",
    "Please close the window, it is freezing.", "Why is the door open?", "I thought you were asleep.",
    "We still have half a loaf of bread.", "Mind the step, it is loose.", "Let me carry that for you.",
    "The map says left, the sign says right.", "I owe you a coffee.", "He left without his hat.",
    "That cannot be the right number.", "Stop laughing, it is not funny.", "It was only supposed to take an hour.",
    "I will bring the ladder tomorrow.", "She said she would call back.", "We were never meant to find it.",
    "Put it on the table, I will look later.", "You look tired. Sit down.", "Is there any milk left?",
    "The bus leaves in five minutes.", "I have been waiting since noon.", "That is a long story.",
    "Nobody is blaming you.", "Check the back room, just in case.", "I only borrowed it for the weekend.",
    "Hold the line, I am coming.", "He never wrote it down.", "There is a letter for you on the counter.",
    "You promised you would not tell anyone.", "I can fix that by Friday.", "The kids are at the neighbours.",
    "It is colder than yesterday.", "Take the umbrella, just in case.", "This is the third time this week.",
    "Let me think about it overnight.", "I am not angry, just tired.", "Everybody out of the kitchen.",
    "What did the landlord say?", "We could try the other entrance.", "That is the best idea so far.",
    "I heard it from the baker.", "Who ordered the extra chairs?", "The tickets are in my coat.",
    "Say that again, slowly.", "It is only a small leak.", "You can borrow my bicycle.", "Thanks, I needed that.",
]

FLAVOUR = {
    "Harbor Lights": ["The ferry is late again.", "Tie the boat up before the tide turns.", "I can see the lighthouse from here.",
                      "Somebody left the nets on the dock.", "The harbor master wants a word.", "Salt gets into everything.",
                      "Fog is coming in from the east.", "Those crates are not ours.", "The bell rang twice, did you hear it?"],
    "Second Shift": ["The line stopped again at six.", "Punch out before the supervisor comes by.", "Who is covering Saturday?",
                     "The coffee machine ate my coins.", "Wear your badge, they are checking today.", "Overtime is not optional this week.",
                     "That forklift has been broken for a month.", "Lunch is at noon, not a minute later.", "Lock up when you leave."],
    "Night Ferry": ["Last boat is at midnight.", "Hold on to the rail, it gets rough.", "No tickets, no crossing.",
                    "The captain wants everyone inside.", "I have never seen the water this black.", "Count the passengers again.",
                    "The engine is making that noise.", "Which deck is the cafe on?", "We will be there before sunrise."],
    "The Long Weekend": ["The cabin has no signal at all.", "Did anyone pack the sunscreen?", "Three days, no phones, remember?",
                         "The lake looks bigger in the photos.", "Somebody has to light the stove.", "Is that smoke or fog?"],
    "Paper Lanterns": ["The festival starts at dusk.", "Light the lanterns one at a time.", "My grandmother made these by hand.",
                       "Walk slowly, the paper is fragile.", "Make a wish before it floats away.", "The whole street is glowing."],
}

SHOWS = [
    {"title": "Harbor Lights", "seasons": 2, "year": 2019, "genres": ["Drama", "Mystery"], "studio": "Grey Tide Pictures",
     "cast": ["Maren Holloway", "Tobias Quill", "Ines Okafor", "Dale Whitcombe", "Priya Lindqvist"],
     "directors": ["Odette Marsh", "Ruben Calloway"], "collection": "Coastal Stories",
     "episodes": ["The Late Tide", "Salt and Rope", "Lamp Oil", "The Quiet Pier", "Low Water", "Half a Map", "Foghorn", "A Fair Wind"]},
    {"title": "Second Shift", "seasons": 2, "year": 2021, "genres": ["Comedy", "Workplace"], "studio": "Brickwork Television",
     "cast": ["Dale Whitcombe", "Noor Castellano", "Gus Brennagh", "Lena Ostrowski", "Maren Holloway"],
     "directors": ["Ruben Calloway"], "collection": "Office Hours",
     "episodes": ["Clocking In", "The Broken Machine", "Lost Property", "Fire Drill", "The Vending Wars", "Night Inventory", "Swap Day", "Closing Time"]},
    {"title": "Night Ferry", "seasons": 1, "year": 2023, "genres": ["Thriller", "Drama"], "studio": "Grey Tide Pictures",
     "cast": ["Tobias Quill", "Ines Okafor", "Felix Aranda", "Priya Lindqvist"],
     "directors": ["Odette Marsh"], "collection": "Coastal Stories",
     "episodes": ["Last Boat", "Black Water", "The Passenger List", "Engine Room", "Landfall", "Dead Reckoning"]},
]

FILMS = [
    {"title": "The Long Weekend", "year": 2018, "genres": ["Comedy", "Adventure"], "studio": "Open Road Films",
     "cast": ["Gus Brennagh", "Lena Ostrowski", "Noor Castellano"], "directors": ["Ruben Calloway"], "collection": "Road Trips"},
    {"title": "Paper Lanterns", "year": 2022, "genres": ["Drama", "Family"], "studio": "Open Road Films",
     "cast": ["Priya Lindqvist", "Felix Aranda", "Ines Okafor"], "directors": ["Odette Marsh"], "collection": "Road Trips"},
]

# How each generated file differs. The first two stay plain so a two-item demo is simple.
# Every source names its seed, and the gradient its colours too: left to FFmpeg they are picked at random on each
# build, and two random colours of one brightness make a flat picture.
SOURCES = ["testsrc2=s=640x360:r=15", "gradients=s=640x360:r=15:speed=0.04:c0=0x10243f:c1=0xf2c14e:seed=7",
           "sierpinski=s=640x360:r=15:seed=7", "cellauto=s=640x360:r=15:rule=110:scroll=1:seed=7"]
VARIANTS = {2: "interlaced", 3: "hdr10", 4: "anamorphic"}


@dataclass
class Spec:
    index: int
    kind: str                       # movie | episode
    title: str
    show: str | None = None
    season: int | None = None
    episode: int | None = None
    year: int = 2020
    air_date: str | None = None
    genres: list[str] = field(default_factory=list)
    actors: list[str] = field(default_factory=list)
    directors: list[str] = field(default_factory=list)
    collections: list[str] = field(default_factory=list)
    studio: str | None = None
    file: str = ""
    cues: list[Cue] = field(default_factory=list)
    media: dict[str, Any] = field(default_factory=dict)
    duration_ms: int = DURATION_S * 1000
    hdr: str = "SDR"
    variant: str | None = None


def plan(episodes: int = 3, limit: int | None = None) -> list[Spec]:
    """The invented catalogue, in a fixed order: episodes of every show, then the films."""
    specs: list[Spec] = []
    for show in SHOWS:
        for season in range(1, show["seasons"] + 1):
            for ep in range(1, episodes + 1):
                title = show["episodes"][((season - 1) * episodes + ep - 1) % len(show["episodes"])]
                year = show["year"] + season - 1
                specs.append(Spec(len(specs), "episode", title, show["title"], season, ep, year, f"{year}-{(ep * 3) % 12 + 1:02}-{ep * 5 % 27 + 1:02}",
                                  show["genres"], show["cast"], show["directors"], [show["collection"]], show["studio"]))
    for film in FILMS:
        specs.append(Spec(len(specs), "movie", film["title"], None, None, None, film["year"], f"{film['year']}-06-14", film["genres"],
                          film["cast"], film["directors"], [film["collection"]], film["studio"]))
    # Interleave so a small `limit` still has both a show and a film.
    if limit is not None and limit < len(specs):
        specs = [specs[0], specs[-1], *specs[1:-1]][:limit]
        specs.sort(key=lambda s: s.index)
    for i, s in enumerate(specs):
        s.index = i
        slug = re.sub(r"[^a-z0-9]+", "-", (s.show or s.title).lower()).strip("-")
        tag = f"-s{s.season:02}e{s.episode:02}" if s.kind == "episode" else ""
        s.variant = VARIANTS.get(i)
        ext = {"interlaced": "mpg", "hdr10": "mkv"}.get(s.variant or "", "mp4")
        s.file = f"{slug}{tag}.{ext}"
        s.hdr = "HDR" if s.variant == "hdr10" else "SDR"
    return specs


def dialogue(spec: Spec, seed: int = 7) -> list[Cue]:
    """40 to 80 invented lines in three or four scenes, with catch-phrases repeated inside the item."""
    rng = random.Random(f"{seed}:{spec.show}:{spec.season}:{spec.episode}:{spec.title}")  # noqa: S311 - seeded so the demo dialogue is repeatable, not for secrets
    n = rng.randint(40, 76)
    own = FLAVOUR.get(spec.show or spec.title, [])
    pool = rng.sample(COMMON, len(COMMON)) + own * 2
    rng.shuffle(pool)
    lines: list[str | tuple[str, str]] = [pool[i % len(pool)] for i in range(n)]
    slots = list(range(n))
    rng.shuffle(slots)
    for phrase in rng.sample(CATCHPHRASES, 3):          # each one three or four times, far apart
        for _ in range(rng.randint(3, 4)):
            lines[slots.pop()] = phrase
    for pair in rng.sample(SPLIT_PAIRS, 2):             # a phrase across two neighbouring cues, twice
        at = slots.pop()
        lines[at] = pair
    flat: list[str] = []
    for line in lines:
        flat.extend(line if isinstance(line, tuple) else [line])
    scenes = rng.choice([3, 4])
    usable = DURATION_S - 3 - GAP_S * (scenes - 1)
    slot = usable / len(flat)
    cues: list[Cue] = []
    t = 1.5
    per_scene = -(-len(flat) // scenes)
    for i, text in enumerate(flat):
        if i and i % per_scene == 0:
            t += GAP_S
        start = int(t * 1000)
        end = int((t + slot * 0.85) * 1000)
        cues.append(Cue(seq=len(cues), start_ms=start, end_ms=end, text=display_text(text)))
        t += slot
    return cues


def srt(cues: list[Cue]) -> str:
    def stamp(ms: int) -> str:
        return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"
    return "".join(f"{c.seq + 1}\n{stamp(c.start_ms)} --> {stamp(c.end_ms)}\n{c.text}\n\n" for c in cues)


# ---- media -----------------------------------------------------------------------------------------------------

_HDR = ("colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:hdr10=1:repeat-headers=1:"
        "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):max-cll=1000,400:log-level=error")


def _ffmpeg_args(spec: Spec, out: Path, seconds: int) -> list[str]:
    hue = (spec.index * 47) % 360
    vf = f"hue=h={hue}:s={1 + (spec.index % 3) * 0.2:.1f}"
    args = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", SOURCES[spec.index % len(SOURCES)],
            "-f", "lavfi", "-i", f"sine=f={180 + spec.index * 23}:r=44100", "-t", str(seconds)]
    if spec.variant == "interlaced":
        return [*args, "-vf", f"{vf},format=yuv420p", "-c:v", "mpeg2video", "-b:v", "1500k", "-flags", "+ildct+ilme", "-top", "1",
                "-c:a", "mp2", "-b:a", "64k", str(out)]
    if spec.variant == "hdr10":
        return [*args, "-vf", f"{vf},format=yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast", "-crf", "34", "-pix_fmt", "yuv420p10le",
                "-x265-params", _HDR, "-c:a", "aac", "-b:a", "48k", str(out)]
    if spec.variant == "anamorphic":
        return [*args, "-vf", f"{vf},scale=480:360,setsar=4/3,format=yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "34",
                "-c:a", "aac", "-b:a", "48k", str(out)]
    return [*args, "-vf", f"{vf},format=yuv420p", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "34", "-c:a", "aac",
            "-b:a", "48k", str(out)]


def _make_file(spec: Spec, folder: Path, seconds: int) -> None:
    out = folder / spec.file
    result = subprocess.run(_ffmpeg_args(spec, out, seconds), capture_output=True, text=True)  # noqa: S603 - argument list built by our own code, no shell
    if result.returncode != 0 and spec.variant == "hdr10":
        # shortcut: FFmpeg builds without libx265 get a plain 8-bit file here; upgrade when CI needs an HDR file
        spec.variant, spec.hdr = None, "SDR"
        out.unlink(missing_ok=True)
        spec.file = Path(spec.file).with_suffix(".mp4").name
        out = folder / spec.file
        result = subprocess.run(_ffmpeg_args(spec, out, seconds), capture_output=True, text=True)  # noqa: S603 - argument list built by our own code, no shell
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg could not make {spec.file}: {result.stderr.strip()[-300:]}")
    spec.media = {"container": out.suffix[1:] if out.suffix != ".mkv" else "mkv", "size": out.stat().st_size, "file": f"{PLEX_PREFIX}/{spec.file}",
                  "video_codec": {"interlaced": "mpeg2video", "hdr10": "hevc"}.get(spec.variant or "", "h264"),
                  "width": 480 if spec.variant == "anamorphic" else 640, "height": 360}
    if spec.variant == "interlaced":
        spec.media["scan_type"] = "interlaced"
    if spec.variant == "anamorphic":
        spec.media["pixel_aspect"] = "1.333"


# ---- the data directory ----------------------------------------------------------------------------------------

def _probe(path: Path) -> dict[str, Any]:
    """Duration, size and shape of a real file through ffprobe; empty when ffprobe is missing."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",  # noqa: S603, S607 - argument list built by our own code, no shell; the program is found on PATH on purpose
                              "stream=codec_name,width,height,field_order:format=duration,format_name", "-of", "json", str(path)],
                             capture_output=True, text=True, timeout=60, check=True).stdout
        data = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    v = (data.get("streams") or [{}])[0]
    return {"duration_s": float(data.get("format", {}).get("duration") or 0), "codec": v.get("codec_name"),
            "width": v.get("width"), "height": v.get("height"), "interlaced": v.get("field_order") not in (None, "progressive", "unknown")}


VIDEO_SUFFIXES = {".mp4", ".mkv", ".mov", ".avi", ".m4v", ".mpg", ".ts"}


def _sidecar(video: Path) -> Path | None:
    """`<name>.srt`, else the first `<name>.<lang>.srt` (sorted, so the choice is stable)."""
    plain = video.with_suffix(".srt")
    if plain.is_file():
        return plain
    return next(iter(sorted(video.parent.glob(glob.escape(video.stem) + ".*.srt"))), None)


def _keyframes(path: Path) -> list[float]:
    """Keyframe times of the first video stream, ascending; empty when ffprobe is missing."""
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey", "-show_entries",  # noqa: S603, S607 - argument list built by our own code, no shell; the program is found on PATH on purpose
                              "frame=pts_time", "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=300, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted(float(x.strip(", ")) for x in out.split() if x.strip(", "))


def _cut(video: Path, start: float, length: float, out: Path) -> None:
    """A stream copy of one range: no re-encode, so it takes a moment and the picture is untouched."""
    args = ["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-i", str(video), "-t", f"{length:.3f}", "-map", "0:v:0", "-map", "0:a:0?",
            "-c", "copy", "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(out)]
    result = subprocess.run(args, capture_output=True, text=True)  # noqa: S603 - argument list built by our own code, no shell
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg could not cut {out.name}: {result.stderr.strip()[-300:]}")


def _place(video: Path, folder: Path) -> Path:
    """The file inside the demo media folder without copying its bytes when the volume allows a hard link."""
    target = folder / video.name
    target.unlink(missing_ok=True)
    try:
        os.link(video, target)
    except OSError:
        shutil.copy2(video, target)     # shortcut: a copy across volumes; films are small enough for a demo
    return target


def _spec(index: int, video: Path, cues: list[Cue], note: dict[str, Any], probe: dict[str, Any], duration_ms: int) -> Spec:
    show = note.get("show")
    spec = Spec(index, "episode" if show else "movie", note.get("title", video.stem.replace("_", " ").replace("-", " ")), show,
                note.get("season"), note.get("episode"), int(note.get("year") or 2020), note.get("air_date"),
                list(note.get("genres", [])), list(note.get("actors", [])), list(note.get("directors", [])),
                list(note.get("collections", [])), note.get("studio"))
    spec.file, spec.cues, spec.duration_ms = video.name, cues, duration_ms
    spec.media = {k: v for k, v in {"container": video.suffix[1:], "size": video.stat().st_size, "file": f"{PLEX_PREFIX}/{video.name}",
                                    "video_codec": probe.get("codec"), "width": probe.get("width"), "height": probe.get("height"),
                                    "scan_type": "interlaced" if probe.get("interlaced") else None}.items() if v is not None}
    return spec


def _from_dir(source: Path, folder: Path | None = None) -> tuple[list[Spec], Path]:
    """Real video files with a sidecar .srt (`<name>.srt` or `<name>.<lang>.srt`) next to them.

    `films.json` (or the older `demo.json`) describes each file by base name: title, year, genres, directors, studio and a
    `credit` line. A film with `episodes` ([{"title", "start", "end"}, seconds]) becomes a show of that name: each range is a
    stream-copy cut written to `folder`, snapped down to a keyframe, with the cues shifted to match. Without `folder` (no
    splitting wanted) the files are served from where they are; returns the specs and the folder the media path maps to.
    """
    from plexiac.subtitles.parse import parse
    notes: dict[str, dict] = {}
    for name in ("films.json", "demo.json"):
        if (source / name).is_file():
            notes = json.loads((source / name).read_text(encoding="utf-8"))
            break
    split = folder is not None and any(n.get("episodes") for n in notes.values())
    if split and folder:
        folder.mkdir(parents=True, exist_ok=True)
    specs: list[Spec] = []
    for video in sorted(p for p in source.iterdir() if p.suffix.lower() in VIDEO_SUFFIXES):
        srt_file = _sidecar(video)
        if srt_file is None:
            continue
        note = notes.get(video.stem, {})
        probe = _probe(video)
        cues = parse(srt_file.read_bytes(), "srt")
        total_ms = int((probe.get("duration_s") or (cues[-1].end_ms / 1000 + 5 if cues else DURATION_S)) * 1000)
        ranges = note.get("episodes") or []
        if folder is None or not (split and ranges):
            if split and folder:
                video = _place(video, folder)
            specs.append(_spec(len(specs), video, cues, note, probe, total_ms))
            continue
        keys = _keyframes(video) or [0.0]
        bounds = [max(k for k in keys if k <= float(r["start"])) if float(r["start"]) > 0 else 0.0 for r in ranges]
        ends = [*bounds[1:], total_ms / 1000]
        for n, (r, start, end) in enumerate(zip(ranges, bounds, ends, strict=True), 1):
            out = folder / f"{re.sub(r'[^a-z0-9]+', '-', note.get('show', video.stem).lower()).strip('-')}-s01e{n:02}.mp4"
            _cut(video, start, end - start, out)
            part = [Cue(seq=0, start_ms=c.start_ms - int(start * 1000), end_ms=min(c.end_ms, int(end * 1000)) - int(start * 1000), text=c.text)
                    for c in cues if start * 1000 <= c.start_ms < end * 1000]
            part = [Cue(seq=i, start_ms=c.start_ms, end_ms=c.end_ms, text=c.text) for i, c in enumerate(part)]
            ep_note = {**note, "show": note.get("show") or note.get("title", video.stem), "season": 1, "episode": n, "title": r["title"]}
            specs.append(_spec(len(specs), out, part, ep_note, {**probe, **_probe(out)}, int((end - start) * 1000)))
    if not specs:
        raise SystemExit(f"No video files with a matching .srt were found in {source}.")
    return specs, (folder if split and folder else source)


def build(data_dir: Path | str, *, episodes: int = 3, limit: int | None = None, from_dir: Path | str | None = None,
          seed: int = 7, seconds: int = DURATION_S) -> dict[str, Any]:
    """Build (or rebuild) the demo data directory. Returns a short summary. Existing demo data is replaced; a directory
    that is not demo data is never touched."""
    data = Path(data_dir)
    if data.exists() and any(data.iterdir()) and not (data / MARKER).exists():
        raise SystemExit(f"{data} is not empty and is not demo data; pick a new folder.")
    data.mkdir(parents=True, exist_ok=True)
    for stale in ("plexiac.db", "plexiac.db-wal", "plexiac.db-shm"):
        (data / stale).unlink(missing_ok=True)
    shutil.rmtree(data / "cache", ignore_errors=True)
    if from_dir:
        shutil.rmtree(data / MEDIA_DIR, ignore_errors=True)
        specs, folder = _from_dir(Path(from_dir).resolve(), data / MEDIA_DIR)
    else:
        folder = data / MEDIA_DIR
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir()
        specs = plan(episodes, limit)
        for spec in specs:
            spec.cues = dialogue(spec, seed)
            spec.duration_ms = seconds * 1000
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda s: _make_file(s, folder, seconds), specs))
        for spec in specs:
            (folder / Path(spec.file).with_suffix(".srt")).write_text(srt(spec.cues), encoding="utf-8")
    con = db.open_database(data / "plexiac.db")
    try:
        _write(con, specs, folder)
    finally:
        con.close()
    (data / MARKER).write_text(json.dumps({"demo": True, "media": str(folder), "items": len(specs)}), encoding="utf-8")
    return {"items": len(specs), "cues": sum(len(s.cues) for s in specs), "media": str(folder)}


def _write(con: sqlite3.Connection, specs: list[Spec], folder: Path) -> None:
    gap = settings.get(con, "scene_gap_ms")
    engine = SqliteTextIndex(con)
    with db.transaction(con):
        libs: dict[str, int] = {}
        for key, title, kind in (("demo-shows", "TV Shows", "show"), ("demo-films", "Films", "movie")):
            if any((s.kind == "episode") == (kind == "show") for s in specs):
                libs[kind] = con.execute("INSERT INTO library(plex_key, title, kind, enabled, locations, path_ok, synced_at) VALUES (?, ?, ?, 1, ?, 1, ?)",
                                         (key, title, kind, json.dumps([PLEX_PREFIX]), BASE_TIME + 3600)).lastrowid or 0  # always set after an INSERT
        for s in specs:
            facets: dict[str, Any] = {"genre": s.genres, "actor": s.actors, "director": s.directors, "collection": s.collections}
            if s.studio:
                facets["studio"] = s.studio
            fingerprint = f"demo:{s.file}"
            cur = con.execute(
                "INSERT INTO item(rating_key, library_id, kind, title, show_title, season, episode, year, air_date, duration_ms, added_at, "
                "plex_updated_at, last_viewed_at, watched, facets, resolution, hdr, media, gone, sub_state, sub_source, sub_detail, "
                "sub_fingerprint) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'indexed', 'sidecar', ?, ?)",
                (f"demo-{s.index + 1}", libs["show" if s.kind == "episode" else "movie"], s.kind, s.title, s.show, s.season, s.episode,
                 s.year, s.air_date, s.duration_ms, BASE_TIME + s.index * 86400, BASE_TIME + s.index * 86400,
                 BASE_TIME + s.index * 43200 if s.index % 3 == 0 else None, int(s.index % 3 == 0), json.dumps(facets, sort_keys=True),
                 "SD" if (s.media.get("height") or 0) < 720 else "720p", s.hdr, json.dumps(s.media, sort_keys=True),
                 json.dumps({"state": "api", "reason": "demo sidecar", "track": None}), fingerprint))
            item_id = cast(int, cur.lastrowid)  # set by the INSERT above
            index_item(con, engine, item_id, s.cues, gap_ms=gap)
        con.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    ("setting:path_mappings", json.dumps([[PLEX_PREFIX, str(folder)]])))
        settings.mark_reading_started(con)         # the demo is a finished read: its server does not wait for Start
        refresh_vocab(con, engine)


# ---- the test-only setup override --------------------------------------------------------------------------------

def demo_config(data_dir: Path | str, *, host: str = "127.0.0.1", port: int = 0) -> Config:
    data = Path(data_dir)
    info = json.loads((data / MARKER).read_text(encoding="utf-8"))
    return Config(data_dir=data, media_root=Path(info["media"]), host=host, port=port)


def demo_app(data_dir: Path | str):
    """The real app on demo data, with the setup check forced to "done" (there is no Plex server to connect).

    Test-only: it raises unless `data_dir` holds the marker file `build()` writes, and nothing in the product imports
    it. The override is one `app.state` flag that `api.setup_step` reads; everything else is the real app.
    """
    from plexiac.web.app import create_app
    data = Path(data_dir)
    if not (data / MARKER).is_file():
        raise RuntimeError(f"{data} is not a demo data directory; demo_app() only runs on one made by demo.build().")
    app = create_app(demo_config(data))

    app.state.setup_step_override = "done"    # read by api.setup_step, for the JSON route and the pages alike
    return app
