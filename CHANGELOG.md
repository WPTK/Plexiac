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

### Fixed

- A GIF clip no longer hangs on a long film: every clip pass now limits its input to the requested range, so the
  palette pass stops after the clip instead of reading the rest of the file (which also gave a palette made from the
  wrong scenes). MP4 and WebP take the same limit.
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
