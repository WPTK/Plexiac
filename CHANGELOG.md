# Changelog

Notable changes, newest first. Versions follow [HashVer](https://miniscruff.github.io/hashver/)
(`YYYY.MM.DD.<commit>`); section names follow [Keep a Changelog](https://keepachangelog.com/),
plus a "Maintenance" section for upkeep that users do not see.

## Unreleased

### Added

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
- M3 server pieces for the web UI: Plex sign-in and server choice stored in the database (PIN flow, typed address,
  disconnect), library and file-path checks, a setup-step endpoint, version and cache endpoints, search that runs
  off the event loop with a warm-up at start, a Content-Security-Policy with a per-request nonce, a same-origin guard
  for state-changing requests, and proxy header support from trusted addresses only (`PLEXIAC_TRUSTED_PROXIES`,
  `PLEXIAC_ROOT_PATH`).
- Search page: a spelling suggestion ("Did you mean ...? (60 episodes and films)") above the results or the empty
  state, keeping the filters and announced to screen readers, and "at least N" when a near-match count stopped at its
  cap. An exact search offers no suggestion.
- Scene page: a "Subtitles early or late?" control that moves the subtitles in 100 ms and 1 s steps for one episode or
  film, saves each press, and re-reads the lines and the current frame.
- Strip builder: the per-panel frame buttons step by the real frame length of the file, like the meme builder.
- Every setting is validated (bounds and shapes); a bad value answers 422 with the setting's name.
- A setting, `embedded_lane_enabled`, that stops the crawler from reading subtitles inside video files; the status
  page says so while it is off.
- Search hits say which characters matched (offsets, per cue when a phrase runs across cues) and which words were
  corrected, so the page needs no second call per hit.
- `?download=1` on `/api/clip`, `/api/meme`, `/api/strip` and `/api/saved/{id}/file` makes the browser save the file,
  with a readable name; memes and strips now have one too.
- Pages answer errors with a page in the app's own shell (a request that prefers HTML); API paths keep the JSON shape.
- `/api/status` reports `media_ready`.
- "Did you mean": when a query word is in at most 3 items and a neighbour within the usual edit distance is in at
  least 50 times as many (and at least 20), `/api/search` adds a `suggestion` with the swapped query and its item
  count. It is never applied by itself and the typed query's own results are unchanged.

### Fixed

- The near-words fallback reads at most 300 candidate transcripts per query (best score first) and says when its
  total is a lower bound (`total_is_lower_bound`).
- A sync that overlaps the crawler no longer leaves an item's old text searchable when its track goes away.
- Quiet hours with a time zone are refused; a stored bad range is ignored and named in the crawler's status reason
  instead of stopping the crawler.
- A library whose files Plex and Plexiac see at the same paths works with no mapping (the library's own folders count
  as allowed); a symlinked show folder under the media root is accepted; `..` is caught with either separator.
- A crawler job can no longer stay "running" after a failed database write, and a cancellation is never swallowed;
  jobs stuck for longer than an extraction may take are returned to the queue.
- A search longer than 200 characters is cut at a space, not inside a word. Whole-number settings refuse fractions,
  and `slow_at_streams` cannot be set above `pause_at_streams`.
- A changed or unreadable subtitle track now removes the item's old text from search in the same transaction.
- Search queries are capped at 200 characters and 32 words; the match cache no longer outlives a vocabulary
  refresh; the total and per-item occurrence counts follow one rule.
