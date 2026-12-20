# M2 design: media pipeline

The contract for milestone 2. Frames and clips are cut on demand from the original files with FFmpeg on the
CPU. Nothing is pre-extracted. Shared pieces already exist: `models.py` (`MediaFacts`, `CaptionBox`,
`CaptionStyle`), `db.py` (tables `probe`, `cache_entry`, `saved`), `settings.py` (media settings), `config.py`.

## Rules that apply everywhere

- **Media is read-only.** Every FFmpeg command names the media file only as an input. Outputs go to the cache
  directory or a temporary directory under the data directory, never next to the media.
- **Commands are argument lists**, never shell strings. User text never enters a filter graph: captions are
  drawn by Pillow and handed to FFmpeg as an image.
- **Every FFmpeg run goes through `media/runner.py`**, which enforces the worker limit, the timeout and
  cancellation. Nothing else starts FFmpeg.
- **A render never fails because of colour.** When a special path (Dolby Vision profile 5) fails, fall back
  to the plain path and say so in the result.
- Tests need no media library: build tiny sources with FFmpeg's `lavfi` (`testsrc2`, `smptebars`) in a
  temporary directory. Mark them `@pytest.mark.ffmpeg`.

## `media/runner.py` : the only place that starts FFmpeg

```python
class Cancelled(Exception): ...
class FFmpegError(Exception):        # .returncode, .stderr_tail (last 2 kB), .cmd (with the media path redacted)
class Busy(Exception): ...           # queue full

class Runner:
    def __init__(self, workers: int, queue_limit: int = 24, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe"): ...
    async def run(self, args: list[str], *, timeout_s: float, cancel: asyncio.Event | None = None,
                  key: str | None = None, capture_stdout: bool = False, low_priority: bool = True) -> bytes
    async def probe_json(self, args: list[str], *, timeout_s: float = 15) -> dict
    def stats(self) -> dict          # running, waiting, completed, failed, cancelled
```

- A **semaphore** of `workers` (setting `ffmpeg_workers`) bounds concurrent processes. More than `queue_limit`
  waiting raises `Busy` (the API turns it into HTTP 429).
- **Single flight:** two calls with the same `key` share one process and one result.
- **Cancellation:** when `cancel` is set, or the awaiting task is cancelled, or the timeout passes, the process
  gets `terminate()`, then `kill()` after two seconds. A cancelled shared run is only stopped when every waiter
  has gone.
- Always pass `-nostdin -hide_banner -loglevel error`. `low_priority` runs the process at reduced priority
  where the platform allows it.

## `media/probe.py` : facts about a file

```python
async def facts(con, runner, cfg, item_id: int) -> MediaFacts          # cached in the probe table by fingerprint
async def crop(con, runner, cfg, item_id: int) -> str | None            # "w:h:x:y" or None, cached
```

- Start from the item's `media` JSON (what Plex reported) and resolve the local path with
  `plexiac.plex.sync.map_path`. Confirm with one `ffprobe -show_streams -show_format -of json` call: width,
  height, frame rate, `field_order`, `sample_aspect_ratio`, `color_transfer`, `color_primaries`, and the Dolby
  Vision configuration side data (`dv_profile`, `dv_bl_signal_compatibility_id`).
- `hdr`: `smpte2084` -> `HDR10`; `arib-std-b67` -> `HLG`; Dolby Vision profile 5 -> `DV5`; other Dolby Vision
  profiles by their base layer (`DV-HDR10`, `DV-HLG`, `DV-SDR`), read from the signalled transfer and
  compatibility id, not assumed.
- `interlaced`: field order `tt`, `bb`, `tb` or `bt`. Unknown counts as progressive.
- Crop detection: four 2-second samples at 20, 40, 60 and 80 percent of the runtime with
  `cropdetect=limit=24:round=2:reset=0`; accept only when at least three agree and at least 4 percent of the
  height would go. Otherwise no crop. Honour the `auto_crop` setting.

## `media/chains.py` : pure functions that build FFmpeg arguments

```python
def seek_args(f: MediaFacts, t_ms: int, *, accurate: bool = True) -> tuple[list[str], list[str]]   # (before -i, after -i)
def video_filters(f: MediaFacts, *, height: int | None, crop: str | None, tonemap: str = "hable",
                  dv5_placebo: bool = False) -> str
def still_cmd(f, t_ms, out: str, *, height, crop, accurate=True, tonemap="hable", threads=4, dv5_placebo=False) -> list[str]
```

- **Seeking.** Default: `-ss T` before `-i` (frame-accurate, decodes from the previous keyframe).
  **Hybrid seek** for interlaced sources and for `mpeg2video` and `vc1`: `-ss max(0, T - 10)` before `-i` and
  `-ss min(T, 10)` after it, so the decoder gets a ten-second run-in and lands on the exact frame.
  Scrub previews (`accurate=False`): `-noaccurate_seek -ss T` before `-i`, nearest keyframe.
- **Filter order:** deinterlace (`bwdif=mode=send_frame:parity=auto:deint=interlaced`, only when interlaced) ->
  crop -> square pixels (`scale=trunc(iw*sar/2)*2:ih,setsar=1`, only when `sar != 1`) -> **scale down first** ->
  tone map -> `format=yuv420p`.
- **Tone mapping** for `HDR10`, `HLG`, `DV-HDR10`, `DV-HLG`:
  `zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=<curve>:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p`.
- **Dolby Vision profile 5 (`DV5`):** when `dv5_placebo` is true, the libplacebo chain
  (`libplacebo=tonemapping=bt.2390:colorspace=bt709:color_primaries=bt709:color_trc=bt709:format=yuv420p`, software
  Vulkan). The caller tries it with a longer timeout and, on any failure, retries with the plain tone-mapping
  chain and marks the result `approximate_colour`. Whether the software Vulkan path is usable is decided once
  at startup by a self-test, not per request.
- The functions are pure: same inputs, same argument list. Table-test them.

## `media/cache.py` : bounded disk cache

```python
class DiskCache:
    def __init__(self, con_factory, directory: Path, cap_bytes: int): ...
    def key(self, *parts) -> str                                   # sha256 of the JSON of parts
    def get(self, key: str) -> Path | None                         # touches last_used
    def put(self, key: str, kind: str, data: bytes | Path, suffix: str) -> Path   # temp file, then atomic rename
    def evict(self) -> int                                         # least recently used first, until under the cap
    def usage(self) -> dict                                        # bytes, entries, cap
    def reconcile(self) -> None                                    # at startup: drop rows without files and files without rows
```

The cap is the `cache_cap_mb` setting. `put` calls `evict` when the total passes the cap. Keys include the
file fingerprint, so a replaced media file never serves stale frames.

## `media/frames.py`

```python
async def still(ctx, item_id: int, t_ms: int, *, height: int | None = None, accurate: bool = True,
                cancel: asyncio.Event | None = None) -> FrameResult     # .path, .width, .height, .approximate_colour
async def strip(ctx, item_id: int, center_ms: int, *, span_ms: int = 20000, count: int = 9, height: int = 180,
                cancel=None) -> list[FrameResult]                       # evenly spaced previews around a moment
async def step(ctx, item_id: int, t_ms: int, frames: int) -> int        # the timestamp `frames` frames away
```

`ctx` bundles the config, a connection factory, the runner and the cache. Stills are JPEG (quality 2-3) at
`still_height` by default; previews use keyframe seek and a small height. `t_ms` is clamped to the duration.
The item's subtitle offset is the caller's business; frames take real file times.

## `media/caption.py` and `media/strip.py` : one text renderer (Pillow)

```python
def caption_layer(size: tuple[int, int], boxes: list[CaptionBox], style: CaptionStyle) -> Image.Image   # RGBA, transparent
def compose_still(frame: bytes | Path, boxes: list[CaptionBox], style: CaptionStyle, *, fmt: str = "jpeg") -> bytes
def compose_strip(panels: list[tuple[bytes | Path, list[CaptionBox]]], style: CaptionStyle, *, width: int = 720,
                  gap: int = 6, background: str = "#000000", fmt: str = "jpeg") -> bytes        # 2 to 4 panels, stacked
```

- Fonts ship inside the package (`plexiac/assets/fonts/`): **Anton** for captions and **Noto Sans** as the
  fallback when Anton lacks a character, each with its licence file (both SIL Open Font Licence). Never Impact.
- Font size scales with the image height. Wrap on word boundaries to `max_width`; shrink the font rather than
  overflow the image; outline with Pillow's stroke.
- The same `caption_layer` output is what clips overlay, so stills, strips and clips match.
- Strip panels are scaled to one width keeping their own aspect ratios; each panel carries its own captions.

## `media/clip.py`

```python
@dataclass(frozen=True)
class Preset: name: str; budget_bytes: int | None; width: int; fps: int
PRESETS = {"discord": Preset("discord", 18_000_000, 640, 20), "universal": Preset("universal", 8_000_000, 480, 15),
           "small": Preset("small", 2_000_000, 360, 12), "full": Preset("full", None, 720, 24)}

async def render_clip(ctx, item_id: int, start_ms: int, end_ms: int, *, fmt: Literal["mp4", "webp", "gif"],
                      preset: str = "universal", boxes: list[CaptionBox] = (), style: CaptionStyle = CaptionStyle(),
                      cancel=None) -> ClipResult      # .path, .bytes, .width, .height, .fps, .attempts, .approximate_colour
```

- Duration is capped per format by the `clip_max_s` setting.
- The caption layer is rendered once by `caption_layer` at the output size, written as a PNG in a temporary
  directory, and composited with `overlay`.
- **MP4:** `libx264 -preset medium -pix_fmt yuv420p -movflags +faststart -an`, CRF 23 with `-maxrate` and
  `-bufsize` derived from the budget; even dimensions.
- **WebP:** `libwebp_anim -lossless 0 -quality 60 -loop 0`.
- **GIF: two passes, palette on disk.** Pass 1 writes `palette.png` with
  `fps=F,scale=W:-2:flags=lanczos,palettegen=stats_mode=diff:max_colors=N` into the temporary directory.
  Pass 2 reads the media and the palette as two inputs and uses `paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle`.
  **Never the single-pass `split` graph:** it buffers every frame in memory and can exceed a 2 GB container.
- **Size loop:** after encoding, compare with the budget; if over, re-encode with a smaller width, frame rate or
  colour count; at most three attempts; report the attempts. If the last attempt is still over, return it marked
  `over_budget`.
- Temporary directories are removed in a `finally` block, also on cancellation.
- Measure and record peak memory of the FFmpeg process for the longest allowed GIF (in the benchmark).

## `media/history.py` : saved gallery

```python
def save(con, cfg, *, kind: str, title: str, item_id: int | None, params: dict, data: bytes | Path, mime: str) -> int
def listing(con, *, limit: int = 60, before_id: int | None = None) -> list[dict]
def get(con, cfg, saved_id: int) -> tuple[dict, Path]
def delete(con, cfg, saved_id: int) -> bool
```

Files live under `<data>/saved/` and are never evicted. A small JPEG thumbnail is written for each entry.

## Web API (added to `web/api.py`)

`GET /api/frame?item=&t=&h=&accurate=`, `GET /api/strip?item=&t=&span=&count=`, `POST /api/meme` (item, t,
boxes, style -> image), `POST /api/strip` (panels -> image), `POST /api/clip` (item, start, end, format, preset,
boxes -> file), `GET/POST/DELETE /api/saved`, `GET /api/saved/{id}/file`. Each handler passes a cancel event
that is set when the client disconnects, so an abandoned request stops its FFmpeg process. `Busy` -> 429 with
`Retry-After`. Responses carry `Cache-Control: private, max-age=...` and an `ETag` from the cache key.

## `bench/media_bench.py`

For a list of items: time one accurate still at three positions (cold, then cached), one preview, one
nine-frame strip, and one clip per format with the `universal` preset; report per codec and HDR kind, plus the
peak FFmpeg memory for the longest GIF. These numbers go in the pull request.
