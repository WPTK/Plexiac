# Changelog

Notable changes, newest first. Versions follow [HashVer](https://miniscruff.github.io/hashver/)
(`YYYY.MM.DD.<commit>`); section names follow [Keep a Changelog](https://keepachangelog.com/),
plus a "Maintenance" section for upkeep that users do not see.

## Unreleased

### Security

- Uploads to the saved gallery are bounded while they are read, not only by the `Content-Length` header: a chunked
  upload is cut off at 64 MB, a malformed `Content-Length` is a 400, and only one file and a few small fields are
  accepted.
- Every image that did not come from our own FFmpeg run is checked by its header before it is decoded and refused
  above 40 megapixels, so a small file with a huge canvas can no longer use gigabytes of memory.
- Media settings have bounds (`ffmpeg_workers`, `ffmpeg_threads`, `still_timeout_s`, `clip_timeout_s`,
  `cache_cap_mb`, `still_height`, `tonemap`, `clip_max_s`, `saved_cap_mb`) that `PUT /api/settings` enforces, and the
  media code clamps what it reads, so a stored bad value cannot lift a cap or stop start-up.

### Changed

- Black-bar detection decodes eight single keyframes spread through the file instead of four 2-second runs (about
  3 to 8 s down to 1 to 2 s at 1080p), and also finds side bars. A preview or thumbnail of an item that has never
  been opened no longer waits for it: it renders without a crop and detection runs afterwards in the background, one
  at a time and only when FFmpeg is not busy.

### Fixed

- A detection sample that failed or timed out was counted as "no black bars" and, with enough of them, stored
  "no crop" for that file for good. Nothing is stored now when a sample could not run.
- A new cached still, strip, poster or clip could be deleted by the background eviction pass between being stored and
  being pinned, so a small cache cap made a request fail. Every caller now counts its pin before the render is looked
  up or produced and confirms it afterwards; the retry loops are gone.
- A clip was one frame short on FFmpeg 7.1 for a start between two source frames (and for hybrid seeks): its length is
  now a frame count (`-frames:v`) instead of a time limit. The input limit has a half-second margin, and the GIF
  palette pass trims to the clip inside the filter graph, so the palette still comes only from the clip.
- A request cancelled while it pinned a cached file no longer leaves the pin behind (the entry could never be evicted).
  Pins are counted before the first await and undone on cancellation.
- Releasing a pin no longer waits for an eviction: the pin table has its own lock, and eviction deletes files outside
  it. Eviction no longer deletes a file that was just replaced, and runs once more after the last pin is released
  when the cache is over its cap.
- A bad stored media setting of any type (a list, a huge integer, NaN) falls back to its default instead of raising.
- Concurrent `probe.facts` calls for one item share one ffprobe run.
- `.pending-*` files left in the saved directory by a crash are removed at start-up.
- A GIF clip no longer hangs on a long film: every clip pass now limits its input to the requested range, so the
  palette pass stops after the clip instead of reading the rest of the file (which also gave a palette made from the
  wrong scenes). MP4 and WebP take the same limit.

### Security (follow-up)

- Uploads are copied to disk in chunks instead of being read into memory, at most two are handled at once, Pillow
  decode work is limited to three at a time (429 with `Retry-After` past a short wait), and an upload body that
  stalls for 20 s is dropped (408).
- A WebP whose header claims a canvas above the caps is refused before Pillow opens it, and image opening no longer
  uses the thread-unsafe `warnings.catch_warnings`.

- Two identical clip or still requests at the same time no longer delete each other's scratch files (HTTP 500): the
  whole render now runs once per cache key, with one private scratch directory, and a request that goes away leaves
  the render running while another still waits.
- A cached file being sent or copied is pinned, so a concurrent render cannot evict it between the cache write and the
  response (500, or a delete error on Windows).
- The event loop no longer waits for cache, probe-table, caption or file work, and saving to the gallery no longer
  holds the database writer while it copies a file or makes a thumbnail.
- Scratch directories left by a crash are removed at start-up.
- FFmpeg priority on Linux is lowered after the process starts, not with `preexec_fn` (unsafe with threads).
- A Dolby Vision profile 5 source without a signalled transfer falls back to a render with no tone mapping, marked
  as approximate, instead of failing.

### Added

- A cap on the saved gallery (`saved_cap_mb`, default 2000 MB; 507 when full), with usage in `GET /api/cache` and
  `GET /api/media/limits` as `saved: {bytes, entries, cap}`.
- Project skeleton: licence, contribution guide, issue and pull request templates.
- Media pipeline (M2): frame-accurate stills and keyframe previews cut on demand from the original files, with
  deinterlacing, black-bar removal, square pixels and HDR tone mapping; captions drawn with bundled fonts; multi-panel
  strips; short clips in MP4, animated WebP and GIF with size presets (discord, universal, small, full) and an
  automatic size loop; a saved gallery with thumbnails; a bounded disk cache; an FFmpeg runner with a worker limit,
  timeouts and cancellation; and the web API for it: `/api/frame`, `/api/strip`, `/api/meme`, `/api/clip`,
  the saved gallery (`/api/saved`), `/api/cache` and `/api/media/limits`, with browser caching, 429 when busy and
  FFmpeg stopped when the client disconnects.
- M1, search over subtitles: phrase search across neighbouring cues that never matches across a scene break,
  typo correction against the library's own vocabulary (words the index knows are never rewritten), search-as-you-type
  prefix matching, facets with counts, and a cue locator that reports the best match and "+N more" in the same item.
- Plex sync and sign-in: libraries and items from the Plex HTTP API, one media version per item, path mapping for
  servers on another OS, and plex.tv PIN sign-in with Plexiac's own client identifier.
- Subtitle parsing for SRT, ASS/SSA, WebVTT and other timed text, track selection, and extraction of embedded
  tracks with FFmpeg.
- A throttled background crawler that slows or pauses while Plex is streaming or transcoding, retries failures,
  and indexes off the event loop.
- A coverage report of which items are searchable and why the others are not.
- A JSON API (`/api/search`, items, cues, status, coverage, settings, presets, sync) and the command line
  `plexiac serve`, `plexiac sync` and `plexiac index-status`.
- A search benchmark, `bench/search_bench.py`.
