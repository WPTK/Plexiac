# M2 design: media pipeline

The contract for milestone 2. Frames and clips are cut on demand from the original files with FFmpeg on the
CPU. Nothing is pre-extracted. Shared pieces already exist: `models.py` (`MediaFacts`, `CaptionBox`,
`CaptionStyle`), `db.py` (tables `probe`, `cache_entry`, `saved`), `settings.py` (media settings), `config.py`.

## Rules that apply everywhere

- **Media is read-only.** Every FFmpeg command names the media file only as an input. Outputs go to the cache
  directory or a temporary directory under the data directory, never next to the media.
- **Commands are argument lists**, never shell strings. User text never enters a filter graph: captions are
  drawn by Pillow and handed to FFmpeg as an image.
- **Every FFmpeg run goes through `media/runner.py`**, which enforces memory admission, the timeout and
  cancellation. Nothing else starts FFmpeg. The only other process start in the media and subtitle code (embedded
  subtitle extraction) builds its command line with the runner's `ffmpeg_argv`, and `tests/test_ffmpeg_contract.py`
  fails when any other file starts a process.
- **Linux and Windows alike.** Paths are `pathlib`; process priority is set only where the platform has it.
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
    def __init__(self, workers: int, queue_limit: int = 24, ffmpeg: str = "ffmpeg", ffprobe: str = "ffprobe",
                 budget_mb: int = admission.DEFAULT_BUDGET_MB): ...
    async def run(self, args: list[str], *, weight_mb: int, timeout_s: float, cancel: asyncio.Event | None = None,
                  key: str | None = None, capture_stdout: bool = False, low_priority: bool = True,
                  on_start: Callable[[int], None] | None = None) -> bytes
    async def probe_json(self, args: list[str], *, timeout_s: float = 15) -> dict
    def stats(self) -> dict          # running, waiting, memory_mb, completed, failed, cancelled
```

- **Admission by memory** (`media/admission.py`). One budget in megabytes (`budget_mb`, default 1100: the sum of
  the estimates, which run about 1.3 times the measured memory, so the sum of FFmpeg resident memory stays under
  1 GiB) decides what runs together. Every `run` states `weight_mb`, the estimated peak of that process, computed
  by `admission.estimate_mb(facts, kind=, threads=)`, the one place that knows (decoded width and height, 10-bit for
  every HDR class and for HEVC, AV1 and VP9 files, decoder threads, tone-map chain, deinterlace, still or clip). `workers` (setting
  `ffmpeg_workers`) remains as an upper bound on parallelism, for the CPU; it is not the memory control.
  The rules: (1) first come, first served; (2) a later job may start ahead of the head of the line only when it
  fits now and the head has been passed fewer than 3 times, after which nothing passes, so only completions happen
  and the head runs at the latest when it fits (no starvation); (3) a job larger than the whole budget is clamped to
  it and runs alone, never rejected. The share is returned on every exit: finish, failure, timeout, cancellation
  while waiting and while running. More than `queue_limit` waiting raises `Busy` (the API turns it into HTTP 429).
- **The budget covers renders only.** Stills, previews, black-bar samples, GIF passes and the ffprobe run wait for
  the budget. Embedded-subtitle extraction (`subtitles/extract.py`) starts its own FFmpeg process outside it: it is
  not weighed and not counted against `workers`. What it costs, measured once on a generated 2-hour file (160x120,
  one SRT track, 32 MB): about 20 MB resident, flat whatever the file size, because only the subtitle packets are
  decoded; the real cost is that the demuxer reads the whole file once, so a large remux means gigabytes of
  sequential reading. `readrate` throttles that while someone is watching, and the crawler's own job limit bounds
  how many run together (it is not tied to the render budget). A probe that reports no frame size (width or height 0) is estimated as 2160p 10-bit with the 2-thread cap.
- **Fewer threads on large frames.** The `ffmpeg_threads` count applies to decoding, filtering and encoding alike (every
  FFmpeg start states it, so none follows the host's processor count). Frame threading holds one more decoded frame per thread. At 2160p the
  runner's callers use 2 threads (`admission.decoder_threads`) instead of the `ffmpeg_threads` setting (4): about a
  third less resident memory, about a third more time per job, the same pixels. Measured on the shipped image
  (peak resident MB / seconds, 4 s synthetic HEVC, one process alone): 2160p HDR still 307/2.05, 339/1.20,
  476/0.94 at 1, 2, 4 threads; 2160p HDR 2 s GIF (both passes) 291/5.7, 329/3.3, 449/2.6; 2160p SDR still
  185/1.6, 210/0.93, 280/0.73. Memory times time is lowest at 2 threads. 1080p and below keep the setting.
- **Inputs are whitelisted.** `ffmpeg_argv` and `ffprobe_argv` (the only functions that build a command line) pass
  the arguments through `guard`, which puts `-protocol_whitelist file,pipe` and a `-format_whitelist` before every
  `-i`. Both are per-input options in FFmpeg 7.1 (they apply to the next input only), so one copy at the front would
  cover only the first input; the palette and the caption of a GIF render are the second and third inputs. The
  protocol list refuses `http`, `tcp`, `data`, `subfile`, `concat:` and every other scheme for the input and for
  anything the demuxer opens from it (HLS and DASH segments, playlist entries). The format list names the demuxers a
  media library needs (Matroska/WebM, the MP4 family, MPEG-TS and program streams, AVI, ASF, Ogg, FLV, raw H.264 and
  HEVC); the palette and caption inputs get `image2,png_pipe`; the start-up self-test gets `lavfi`. HLS, DASH, the
  concat demuxer, SDP and image sequences are not on any list, so a playlist or script renamed `.mkv` is refused
  whatever its content says. The MP4 demuxer's external data references (`enable_drefs`) are off by default in
  FFmpeg and stay off (the option cannot be passed to the other demuxers). `-nostdin` stays in the prefix.
- **Single flight (per process):** two calls with the same `key` share one process and one result. Renders no longer
  use this: they are single-flighted as a whole (see `media/flight.py`), and only the crop-detection samples and
  probes pass a `key`.
- **Cancellation:** when `cancel` is set, or the awaiting task is cancelled, or the timeout passes, the process
  gets `terminate()`, then `kill()` after two seconds. A cancelled shared run is only stopped when every waiter
  has gone.
- **A timeout is an `FFmpegError` with `returncode == -1`**, so callers that fall back on failure need one `except`.
- `on_start(pid)` is called once the process exists (for the caller that started a shared run). The benchmark uses
  it to sample the process's memory; nothing else needs it.
- Always pass `-nostdin -hide_banner -loglevel error`. `low_priority` runs the process at reduced priority:
  the Windows creation flag, or `os.setpriority(PRIO_PROCESS, pid, 10)` right after the spawn on POSIX (a failure
  is ignored). There is no `preexec_fn`: it runs between fork and exec and is unsafe in a process with threads.

## `media/flight.py` : one render per cache key

```python
class Flights:
    async def run(self, key: str, work: Callable[[], Awaitable[T]], cancel: asyncio.Event | None = None) -> T
    def active(self) -> int
```

`MediaContext.flights` holds one. `frames` and `clip` run the WHOLE render for a cache key through it (cache check,
every FFmpeg attempt, the size loop, the cache put and, for clips, the poster). The first caller starts the work in
a task; later callers for the same key await the same result or the same error. A caller whose `cancel` event fires
(or whose task is cancelled) leaves alone; the work goes on while another caller still waits, and when the last one
leaves the work is cancelled and `run` returns only after it has stopped. The work gets its own private scratch
directory (`ctx.scratch()`, a `mkdtemp` under `<data>/tmp`), removed when it ends, so two renders can never share or
delete each other's files. Removed with this: the shared per-key scratch directory (`frames._workdir`) and the
per-run runner keys the renders passed. The probe still runs before the key exists (the key contains the file's
fingerprint); concurrent probes share their runs inside `probe`.

## `media/knobs.py` : media settings as the media code reads them

Every media setting is read through `knobs.get(con, name)`, which clamps to the bounds `settings.validate`
enforces (`ffmpeg_workers` 1-8, `ffmpeg_threads` 1-16, `still_timeout_s` 5-120, `clip_timeout_s` 10-600,
`cache_cap_mb` 100-200000, `still_height` 90-1080, `saved_cap_mb` 50-200000, `tonemap` one of `chains.CURVES`,
`clip_max_s` exactly gif, webp and mp4 each 1-60, `auto_crop` a bool) and falls back to the default (any exception while clamping, a wrong type or an integer too large for a float included) when the stored
value is the wrong kind. A bad value left by an older database can therefore neither stop start-up nor lift a cap.

## `media/imagesafe.py` : images that did not come from our own FFmpeg run

`open_image_safely(source)` reads the header first and refuses (`ImageTooLarge`, a `ValueError`) above 40 megapixels
or 16384 pixels on a side before any pixel is decoded; no warning filter is touched (Pillow's own limit is set once at import). For WebP the size claimed by the
RIFF header (VP8X canvas, VP8 or VP8L frame) is checked before `Image.open`, because Pillow builds the animation
decoder at open.
Uploads, saved thumbnails and every caption, meme and strip input go through it (`load_rgb` decodes at reduced size
where the format allows, JPEG `draft`). A 13000 x 13000 PNG of 0.6 MB is refused with no measurable memory growth.

## `media/probe.py` : facts about a file

```python
async def facts(ctx: MediaContext, item_id: int) -> MediaFacts         # cached in the probe table by fingerprint
async def crop(ctx: MediaContext, item_id: int) -> str | None           # "w:h:x:y" or None, cached; waits for detection
async def stored_crop(ctx: MediaContext, item_id: int) -> str | None    # for previews: the stored answer, never waits
```

- Both take the `MediaContext`, which carries `resolve_path` (item row -> local file, or None when unmapped); they open
  their own short connections and hold none while FFmpeg runs. Start from the item's `media` JSON (what Plex
  reported) and resolve the local path with `plexiac.plex.sync.map_path`, wrapped by the context. Confirm with one `ffprobe -show_streams -show_format -of json` call: width,
  height, frame rate, `field_order`, `sample_aspect_ratio`, `color_transfer`, `color_primaries`, and the Dolby
  Vision configuration side data (`dv_profile`, `dv_bl_signal_compatibility_id`).
- `hdr`: `smpte2084` -> `HDR10`; `arib-std-b67` -> `HLG`; Dolby Vision profile 5 -> `DV5`; other Dolby Vision
  profiles by their base layer (`DV-HDR10`, `DV-HLG`, `DV-SDR`), read from the signalled transfer and
  compatibility id, not assumed.
- `interlaced`: field order `tt`, `bb`, `tb` or `bt`. Unknown counts as progressive.
- Crop detection: eight single keyframes, one FFmpeg run each, at 1/9 to 8/9 of the runtime (`-skip_frame nokey`,
  `-noaccurate_seek` so a long keyframe interval leaves no position without a frame, input `-ss`, input `-t 12` as the bound, `-frames:v 1`, `cropdetect=limit=24:round=2:skip=0`), so at most eight
  frames are decoded however long the file. A frame whose rectangle is thinner than a quarter of the picture is a dark
  scene and is ignored. The answer is the bounding box of the remaining rectangles (bright content never lies outside
  the true picture, a dark scene shows only part of it) and counts when at least three frames show that box within
  four pixels and it removes at least 4 percent of the height or of the width (letterbox or pillarbox). Otherwise no
  crop. Honour the `auto_crop` setting. There is one detector, no fallback.
- `probe.crop` stores `''` when detection ran and found nothing to crop; `NULL` means not checked yet. A new file
  fingerprint resets both. A sample that could not run (an FFmpeg error or a timeout) is not a vote for "no bars":
  detection raises, `crop` returns None for this request and stores nothing, so the next request tries again.
- The person can overwrite the stored answer for one file version: `probe.set_crop(ctx, item, "never")` stores `''` and `"detect"` clears it and detects again;
  `probe.crop_state` reads it (`cropped`, `uncropped`, `unknown`, `off`) without detecting. Routes: `GET` and `PUT /api/items/{id}/crop`. A detection fills an empty
  answer only (`_save_crop` writes `WHERE crop IS NULL`), so one that was running cannot undo the person's answer. "Never" follows the file version like a detected answer: a new file resets it. The scrub thumbnails (`GET /api/frame`) may show the old crop for up to a day from the browser cache; the main picture is a POST and does not.
- **Previews never wait for detection.** `frames.still(..., accurate=False)` and `frames.strip` call `stored_crop`: the
  stored answer, or no crop at once plus a request to `ctx.crops` (`media/background.py`, `BackgroundCrops`). That
  runs one detection at a time, one flight per item through `ctx.flights`, drops a request when the FFmpeg queue has
  waiters (the next preview asks again), and is cancelled by `stop_media`. Accurate stills, strips of accurate
  panels, memes and clips still call `crop` and wait (it is cheap now), because they are what people share. The cache
  key includes the crop, so a preview rendered after detection is a new entry.

## `media/chains.py` : pure functions that build FFmpeg arguments

```python
def seek_args(f: MediaFacts, t_ms: int, *, accurate: bool = True) -> tuple[list[str], list[str]]   # (before -i, after -i)
def video_filters(f: MediaFacts, *, height: int | None, crop: str | None, tonemap: str = "hable",
                  dv5_placebo: bool = False) -> str
def still_cmd(f, t_ms, out: str, *, height, crop, accurate=True, tonemap="hable", threads=4, dv5_placebo=False) -> list[str]
```

- **Stills use `-fps_mode passthrough`.** With a keyframe seek FFmpeg would otherwise pad the timeline with copies
  of the first frame, so a preview could show a frame from before the requested time.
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
  Vulkan). The filter finds a software device only when the command creates it, so every command that uses the filter
  (the still, each clip pass and the self-test) carries `-init_hw_device vulkan=vk -filter_hw_device vk`
  (`chains.VULKAN_DEVICE`, from `chains.device_args`, written after `-threads N` and before the guard's pair and `-i`).
  The caller tries it with a longer timeout and, on any failure, retries with no tone mapping and marks the result
  `approximate_colour`; without the device the commands are unchanged. Whether the software Vulkan path is usable is
  decided once at startup by `media/selftest.py` (`async def dv5_placebo_usable(runner) -> bool`: a one-frame
  libplacebo render of a generated source with a short timeout; any failure means False) and stored on the context as
  `dv5_placebo`; the Status page shows which path is in use. A render through the filter is estimated with
  `admission.PLACEBO_MB_PER_MPIXEL` (scaled by frame size) in place of `TONEMAP_MB`; a 2160p frame peaked near 600 MB, so
  that size is raised to the whole budget and runs alone, which keeps it under the container gate's FFmpeg limit.
  `frames.py` and `clip.py` own the retry; a render without the filter is approximate.
- **Hardware decoding (VA-API).** When a render device is in the container and a one-frame upload to it works at
  start (`selftest.hwaccel_device`), stills and clips of H.264, HEVC and VP9 add `-hwaccel vaapi
  -hwaccel_device <node>` to the media input (`chains.hw_input_args`, after `-threads N` and the Vulkan options).
  AV1, interlaced, MPEG-2, VC-1 and Dolby Vision profile 5 files and the black-bar samples stay on the processor.
  Frames come back to system memory, so the filters do not change. For the three codecs FFmpeg itself falls back to
  software decoding when the chip refuses a format, and the command then succeeds; its AV1 VA-API decoder has no such
  fallback, which is why AV1 is left out. `context.HwDecode.run` repeats a failed attempt (a still with no picture
  included) without the device, and switches the device off after three such failures in a row or one timeout. The
  pictures are the same up to decoder rounding, so the cache key does not say which decoded them.
  `admission.HW_MB_PER_MPIXEL` is the driver's share of the memory estimate.
- The functions are pure: same inputs, same argument list. Table-test them.

## `media/cache.py` : bounded disk cache

```python
class DiskCache:
    def __init__(self, con_factory, directory: Path, cap_bytes: int): ...
    def key(self, *parts) -> str                                   # sha256 of the JSON of parts
    def get(self, key: str) -> Path | None                         # touches last_used
    def put(self, key: str, kind: str, data: bytes | Path, suffix: str) -> Path   # temp file, then atomic rename
    def evict(self, keep: str | None = None) -> int                # least recently used first, until under the cap
    def pin(self, key) -> bool; def unpin(self, key); def pinned(self, *keys)   # context manager; KeyError if gone
    def holder(self) -> Pins                                       # pins taken for one request; release() lets go
    def usage(self) -> dict                                        # bytes, entries, cap
    def reconcile(self) -> None                                    # at startup: drop rows without files and files without rows
```

**Pins.** A pinned entry is skipped by `evict` and `clear`, so a file being sent or copied cannot vanish (or, on
Windows, raise on delete). `frames.still(..., hold=h)` and `clip.render_clip(..., hold=h)` pin what they return. The
pin is counted BEFORE the render is looked up or produced (`Pins.reserve`, memory only), then the single flight runs,
then `Pins.confirm` checks the file; on any failure or cancellation the reservation is undone (`Pins.undo`). An entry
with a reserved pin is skipped by eviction from the moment `put` stores it, so no gap exists in which the new entry is
unpinned and a background pass can delete it; there is no retry loop. Routes hold the pins until the
response is finished: `PinnedFileResponse` releases them after the file has been sent, byte responses release in a
`finally`, and save-from-cache holds them across the copy. `evict` and `clear` catch `OSError` per file and carry on;
a file that cannot be deleted keeps its row for the next try. Pins are in memory only.

The pin table has its own small lock, never held across file or SQLite work. `Pins.reserve` counts the pin and
records the key synchronously; `Pins.add` (for an entry that exists already) reserves, checks the file in a thread
(`confirm`) and undoes the pin if that fails or the task is cancelled, so a cancelled request cannot leak a pin. `evict` and `clear` claim one victim at a
time under that lock (skipping pinned, being-written and already-claimed keys), delete its row only if the row still
has the tick and path that were chosen, then delete the file outside the lock; a `pin` of a key being deleted fails
cleanly and a `put` of it waits for the deletion. The last `unpin` starts one background eviction pass when the cache
is over its cap. Ticks come from a lock-guarded counter.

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

`ctx` is a `MediaContext` (`media/context.py`): the config, a connection factory, the runner, the cache,
`resolve_path`, `dv5_placebo: bool = False` and a `tmp_dir` property (`<data>/tmp`, scratch space that is never next
to the media). Stills are JPEG (quality 2-3) at
`still_height` by default; previews use keyframe seek and a small height. `t_ms` is clamped to the duration.
A render whose colours are approximate (Dolby Vision profile 5 without the placebo path) is cached under a name
ending `.approx.jpg`, so a cache hit still reports `approximate_colour`.
A Dolby Vision profile 5 render tries the Vulkan path (when available), then, as the last resort, no tone mapping at all
(`chains.render_modes`); the second is marked `approximate_colour`. The plain tone-map chain is not tried for profile 5:
it needs a signalled transfer, profile 5 has none, and on real files it failed after a full decode every time. Cache, probe-table and image work run in worker threads, never on the event loop.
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
                      preset: str = "universal", boxes: list[CaptionBox] = (), style: CaptionStyle | None = None,
                      cancel=None) -> ClipResult
# ClipResult: path, bytes, width, height, fps, attempts, approximate_colour, over_budget, poster
# Pure builders (table-tested): mp4_cmd, webp_cmd, gif_palette_cmd, gif_render_cmd; shape_for, next_shape, maxrate_kbps
```

- Start and end are clamped to the file and the length is capped per format by the `clip_max_s` setting; an empty
  result raises `ValueError`.
- **One colour and geometry path with stills.** `chains.seek_args` (hybrid seek for interlaced, MPEG-2 and VC-1 sources,
  with the second `-ss` placed after every input) and `chains.video_filters` (deinterlace, crop, square pixels, scale
  down first, tone map). Then `fps`, an exact `scale=W:H` so the caption layer matches the output size, and `overlay`.
- The output is never wider than the source picture, never upscaled, and both sides are even.
- The caption layer is rendered once by `caption_layer` at the output size and written as a PNG in a temporary
  directory under `ctx.tmp_dir`; a clip with no caption has no overlay input. User text never enters a filter graph.
  A followed clip (`follow`) has one such PNG per subtitle line and one `overlay` per PNG, each with
  `enable=gte(t,A)*lt(t,B)` (seconds, plus the hybrid seek's run-in). The server reads the lines from the cues itself
  (`timing.cues_between`, offset applied once), at most 12; a line ends where the next begins. A clip with the option
  off keeps its single static layer and its command line.
- **MP4:** `libx264 -preset medium -pix_fmt yuv420p -movflags +faststart -an`, CRF 23 with `-maxrate` and
  `-bufsize` (twice the rate) derived from the budget and the duration (92 percent of it, as a rate cap).
- **WebP:** `libwebp_anim -lossless 0 -quality 60 -loop 0`.
- **GIF: two passes, palette on disk.** Pass 1 writes `palette.png` (`fps=F`, `scale=W:H:flags=lanczos`, then
  `palettegen=stats_mode=diff:max_colors=N`) into the temporary directory. Pass 2 reads the media, the palette and
  (when captioned) the caption PNG as separate inputs and uses
  `paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle`. **Never the single-pass `split` graph:** it buffers
  every frame in memory and can exceed a 2 GB container; a test asserts that no built command contains `split`.
  The palette pass uses a plain input seek: `palettegen` emits its one frame at the end of the stream with an early
  timestamp, so an output-side `-ss` (the second half of a hybrid seek) would discard it.
  **Every clip pass bounds its input:** `-t` sits before `-i` and equals the decoder run-in (`min(T, 10 s)` for a hybrid
  seek, else 0) plus the clip length plus a 0.5 s margin, so no filter that waits for end of stream (`palettegen`) can
  pull in the rest of the file (`clip._inputs`). The input limit is a safety bound, not the exact one. The exact length
  is `-frames:v` (whole frames at the output rate; a `-t` is off by one frame on FFmpeg 7.1 for a start between two
  frames, because the fps filter's first frame lands on a grid point that depends on where the seek ended) and, for the
  palette pass, `trim=duration=` in the graph before `palettegen`, so the palette comes from the clip and nothing else.
- **Size loop:** after encoding, compare with the preset budget. If over, re-encode with a smaller width (attempt 2),
  then a smaller width, a lower frame rate and, for GIF, 128 colours (attempt 3). At most three attempts in all; the
  result reports `attempts`; if the last is still over it is returned with `over_budget=True`.
- **Cache:** `DiskCache`, keyed on the file fingerprint and every parameter. The cached name records the result
  (`<key>.<W>x<H>.<fps>fps.a<attempts>[.approx][.over].<fmt>`), so a hit reports the same fields. Identical concurrent
  requests share one scratch directory and one run per step (runner `key`).
- **Dolby Vision profile 5** follows the same placebo-then-plain rule as stills and marks `approximate_colour`.
- **Clean-up:** the scratch directory is removed in a `finally`, on success, error, timeout and cancellation; the
  runner returns only once a stopped process is gone.
- **Poster:** `ClipResult.poster` is a captioned JPEG cut from the middle of the clip (a cached still), so the saved
  gallery can show a thumbnail for an MP4 that Pillow cannot read; `None` if the frame cannot be cut.
- Peak memory of the FFmpeg process for the longest allowed GIF is recorded by the benchmark.

## `media/history.py` : saved gallery

```python
def save(con, cfg, *, kind: str, title: str, item_id: int | None, params: dict, data: bytes | Path, mime: str,
         thumb: bytes | Path | None = None) -> int
def listing(con, *, limit: int = 60, before_id: int | None = None) -> list[dict]
def get(con, cfg, saved_id: int) -> tuple[dict, Path]
def delete(con, cfg, saved_id: int) -> bool
```

Files live under `<data>/saved/`; the oldest entries are removed to make room when the gallery passes its cap. A small JPEG thumbnail is written for each entry.
The copy and the thumbnail are made under temporary names before the write transaction opens; the transaction holds
only the cap check, the row insert and two renames, and the files are removed if it fails. The gallery has a total cap,
`saved_cap_mb` (default 5000, 50 to 200000): past it `save` removes the oldest entries (rows and files) until the new one fits, never the one being written;
the gallery is never "full" except that one file larger than the whole cap is refused (422) before anything is removed. `history.find_same` finds an entry with the same kind, item and params, and saving from JSON
answers with that entry instead of storing a copy (the check runs inside the write transaction: `save(..., reuse=True)`). `history.usage(con)` is `{bytes, entries, cap}`. Pillow cannot read an MP4, so a clip passes
`thumb` (the poster frame from `render_clip`, as bytes or a file); other types may pass one too.

## Web API (`web/api_media.py`, wired by `web/media_wiring.py`)

Routes live in their own router, included by `web/app.py`. `start_media(app, cfg)` builds the runner (`ffmpeg_workers`),
the disk cache (`cache_cap_mb`, `<data>/cache`) and the `MediaContext` (`app.state.media`), reconciles the cache and
empties `<data>/tmp` (scratch left by a crash; only that folder, links are removed, never followed) before the first
request, and starts the Dolby Vision 5 self-test as a background task (the flag is false until it answers). `stop_media(app)` cancels
running requests and the self-test and waits for their FFmpeg processes to exit. Item files come from
`media/paths.py` (`resolve`): the `file` key of the item's media JSON, translated by the path mappings, which must stay
inside the media root or a mapped folder.

Errors are JSON `{"error": "<plain sentence>", "code": "<short code>"}` (the codes are listed in `src/plexiac/web/errors.py`) and never contain a path or a command line: 404 no such item or the
file is missing, 409 the file is outside the folders Plexiac may read, 422 validation (names the field, for example
`The value for 'boxes.0.text' is not valid: ...`), 429 busy (`Retry-After: 2`), 502 FFmpeg failed, 504 timeout, 499 the
client went away. Every route that can start FFmpeg watches `request.is_disconnected()` and sets the cancel event, so
an abandoned request stops its process (a run shared with another request keeps going until every waiter has left).

| Route | Request | Response |
|---|---|---|
| `GET /api/frame` | `item`, `t` (ms), `h` (90 to 1080, default `still_height`), `accurate` (default true) | JPEG. `ETag` (cache key), `Cache-Control: private, max-age=86400`, `X-Plexiac-Approximate-Colour: 1` when set; `If-None-Match` gives 304 |
| `GET /api/strip` | `item`, `t`, `span` (1000 to 120000, default 20000), `count` (1 to 24, default 9), `h` (default 180) | JSON `[{"t": ms, "url": "/api/frame?item=..&t=..&h=..&accurate=false"}]`; nothing is rendered here |
| `POST /api/meme` | `{item, t, boxes[], style, height?}` | JPEG |
| `POST /api/strip` | `{panels: [{item, t, boxes[]}] (2 to 4), style, width? (240 to 1440, default 720)}` | JPEG |
| `POST /api/clip` | `{item, start, end, format: mp4\|webp\|gif, preset: discord\|universal\|small\|full, boxes[], style, sound?: bool}` (`sound` defaults to false and is accepted only with `mp4`, else 422: the clip then carries one stereo AAC track, 128 kbit/s at 48 kHz or less on a size preset, cut with the picture; a source with no audio gives a silent clip) | the file; `Content-Type` by format, `Content-Disposition: inline` with a name like `Show S01E02 Title 00m12s.mp4`, `X-Plexiac-Attempts`, `X-Plexiac-Over-Budget` (0 or 1), `X-Plexiac-Approximate-Colour` |
| `GET /api/saved` | `limit` (1 to 200, default 60), `before` (id) | `{items: [entry], next_before: id\|null}` |
| `POST /api/saved` | multipart: `file`, `kind` (meme\|strip\|clip), `title?`, `item?`, `params?` (JSON object); or JSON `{from: "meme"\|"strip"\|"clip", title?, ...the render body}` | 201 entry |
| `GET /api/saved/{id}` | | entry |
| `GET /api/saved/{id}/file`, `/thumb` | | the file (`nosniff`), the JPEG thumbnail (404 when none) |
| `DELETE /api/saved/{id}` | | 204 |
| `GET /api/cache` | | `{usage: {bytes, entries, cap}, entries: [{key, kind, bytes, created_at, last_used}], runner: {running, waiting, completed, failed, cancelled}, saved: {bytes, entries, cap}}` |
| `POST /api/cache/clear` | | `{removed: n}`; saved items are untouched |
| `GET /api/media/limits` | | `{presets: [{name, budget_bytes, width, fps}], clip_max_s: {gif, webp, mp4}, still_height, saved: {bytes, entries, cap}, frame_height: {min, max}, max_boxes, max_text, strip_panels: {min, max}, upload_limit_bytes, runner: {workers, queue_limit}, dv5_placebo}` |

Box: `{text (at most 300 characters), position: top\|bottom\|custom, x, y (0 to 1), size (0.3 to 3), align: left\|center\|right}`;
at most 6 per image. Style: `{font: anton\|noto, fill, stroke ("#rrggbb"), stroke_ratio (0 to 0.2), uppercase, max_width (0.3 to 1)}`,
all optional. A clip longer than `clip_max_s` for its format is a 422 that names the cap. Entry:
`{id, kind, item, title, params, mime, bytes, created_at, file_url, thumb_url|null}`. Uploads are limited to 64 MB
and to the mimes `history.save` accepts (413 and 415 otherwise); image uploads must decode and may not exceed 40
megapixels (422). The limit is enforced while reading: the body is wrapped in a running byte counter and parsed from
that bounded stream (one file part, at most 8 small fields), so a chunked upload with no `Content-Length` is cut off
at 64 MB plus about 1 MB of framing (413) instead of being spooled to disk; a `Content-Length` that is not a plain
number is a 400, and a second file part or too many fields is a 422. Saving from JSON renders
(or reads the cache) on the server and stores the result, with the clip's poster frame as its thumbnail.

Upload handling is limited to two at a time (`MediaContext.gates.upload`) and Pillow decode and compose work
(memes, strips, thumbnails, upload checks) to three (`gates.decode`); a request that waits more than two seconds for
a slot gets 429 with `Retry-After`. The multipart parser spools the file to disk; the handler copies it in chunks to a
`.pending-upload-*` file in the saved directory, checks and thumbnails it from there, and removes it. A body that
sends no chunk for 20 s is dropped (408). `.pending-*` files left by a crash are removed at start-up.
Pillow composition and file writes run in worker threads; database access uses short per-call connections.

## `bench/media_bench.py`

`python bench/media_bench.py --data-dir DIR (--items 1,2 | --auto N) [--json FILE]` or `--lavfi` (generated sources,
no library). For each item: probe and crop (cold), one accurate still at three positions (cold, then cached), one
keyframe preview, one nine-frame strip, one 6 second clip per format with the `universal` preset, and the longest
GIF the settings allow with the peak resident memory of the FFmpeg process sampled every 50 ms through the runner's
`on_start` hook. Output is a Markdown table grouped by codec, HDR kind and interlacing, labelled by codec and
resolution only (no paths or titles), and optionally JSON. These numbers go in the pull request.
