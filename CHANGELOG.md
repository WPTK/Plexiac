# Changelog

Notable changes, newest first. Versions follow [HashVer](https://miniscruff.github.io/hashver/)
(`YYYY.MM.DD.<commit>`); section names follow [Keep a Changelog](https://keepachangelog.com/),
plus a "Maintenance" section for upkeep that users do not see.

## Unreleased

### Fixed (search)

- While typing, a corrected word's result opens on the line with that whole word, not on a longer word that starts
  with it.
- A "words close together" search with a filter no longer loses results, the counts beside filter values match what
  you get after ticking them, and such results are no longer cut at 300 items. It is also faster (about 250 ms down
  to 50 ms on an 8,000-item library).
- A keystroke that finds nothing no longer runs a full prefix search of every subtitle to decide whether the last word
  is a typo (about 300 ms down to under 1 ms).
- Thumbnails wait until the result list has settled and share a limit of three loads across result swaps, so typing
  no longer queues pictures for lists that have already been replaced. A refused thumbnail waits and tries again,
  then leaves the placeholder, never a broken picture.
- The warming poll and "Try again" on a numbered results page redraw the results instead of leaving only a "More"
  button.
- An empty search says "Nothing found" once; "Apply filters" appears only without scripts; a "Skip to results" link
  lets keyboard users pass the filters.
- History: every search you settle on is one entry. The first typed change after a settled page adds an entry, more
  typing edits that entry, and Enter settles it without adding another, so Back takes one press per search.
  After Back from a scene (a page restored from the browser's cache), typing no longer overwrites the search you
  left; the warming poll and "Try again" add no duplicate entries; the same search in a different encoding or
  parameter order is still the same entry.
- A "words close together" search reads far fewer transcripts: on a library of about 8,000 items a search for
  three very common words went from about 4,700 transcripts and 1.3 to 5 s to about 350 transcripts and under
  0.5 s. It follows one rule everywhere: every word inside one scene, with at most the set distance between the
  first and the last word. A few results whose words were that close only across a scene gap are gone, and an item
  no longer shows or counts looser windows.
- Search-page thumbnails keep their exact frame but no longer wait for black-bar detection, which runs in the
  background with at most three samples queued. A page of never-opened items no longer fills the render queue or
  answers "busy" (four cold thumbnails took 7 to 9 s with one refused; now 2 to 4 s and none refused).

### Fixed (scene and builders)

- On wide screens the scene page's Meme, Strip and Clip row and the Copy, Share and Save bar no longer overlap the
  picture and scrub controls when the page scrolls.
- On wide screens the builders keep the picture in view while you edit lower fields. On phones the focused field or
  button in the strip builder is never hidden under the sticky preview or the bottom bar, and tall strips get a
  smaller preview. In short windows (about 500 px high or less, such as 200% zoom) the preview is not sticky and
  takes at most a third of the height.
- After Cancel in the clip builder the notice says the clip below is the earlier one and scrolls into view; the
  Ctrl+Enter hint shows only with a mouse or keyboard; the clip range shows tenths of a second everywhere.
- On a phone the builders' preview sits in a full-width solid band, so panels scroll under it and never show beside
  or through it.
- The scene picture dims and shows a moving line (a still one under reduced motion) while a new frame loads, and the
  transcript heading is no longer left half under the pinned picture.
- Share no longer leaves an old "Copied" message; a closed share sheet says "Not shared". The "Subtitles early or
  late?" line states an active adjustment.

### Fixed (media, review round 2)

- Black-bar detection counts each decoded frame once: a file whose samples all land on one keyframe stores no crop
  instead of a wrong one. It now also finds the bars of 10-bit sources (the black limit is scaled to the bit depth).
- A cached picture that eviction takes at the same moment as a request is rendered again instead of answering 502.
- An upload that only trickles is ended with 408, so it can no longer hold the upload slots.
- Cache sweeps start only when the last pin is released, and an accurate still shares a running background
  black-bar detection instead of starting its own.
- Dolby Vision profile 5 stills no longer start with a tone-map attempt that always fails, which halved their time.
- RealMedia, MXF, DV, NUT, WTV, GXF, IVF and the raw video formats are accepted by the input format list again; a
  test decodes a generated file of each container through it.
- A file whose frame size cannot be read is planned as the largest class (2160p, 10-bit, two decoder threads).
- A strip whose panel fails (unknown item, cancelled, busy, a render error) answers with that panel's own error
  instead of a 500.
- Uploads are no longer cut off after a fixed 120 s: after a 10 s grace period a body must average at least
  16 KiB/s, and "too slow" has its own message.
- A file replaced during black-bar detection no longer joins the old file's detection.
- Once a stop begins cancelling media work, new renders are refused with 503 and `Retry-After`.
- `GET /api/cache` reports background black-bar detection counts under `crops`.
- One upload body may take at most 15 minutes in total, whatever its rate.
- Background black-bar detection is not started once a stop has begun.

### Maintenance

- A container gate (`scripts/container_gate.py`, run in CI) boots the built image with a 2 GB memory limit, a
  read-only root and a non-root user, and enforces budgets for memory, first-thumbnail and render times, cancel and
  stop behaviour. It proves its own preconditions: two FFmpeg jobs really overlapped, a live FFmpeg existed at cancel
  and at stop, the sampler was alive to the end, and the daemon's out-of-memory flag is read after the stop.
- The demo library can be built from real films: `scripts/demo_library.py --from-dir` reads video files with a
  `<name>.srt` or `<name>.<lang>.srt` next to them and a `films.json` (title, year, credit line). A film listed with
  `episodes` is cut into parts by stream copy (no re-encode) and shown as a show. `scripts/screenshots.py --set public`
  writes the README pictures into `docs/img/`.

### Fixed (process lifecycle)

- `docker stop` now ends with exit code 0. uvicorn re-raised the stop signal after a clean shutdown, so the process died
  from SIGTERM (exit 143); `plexiac serve` now runs the server itself and returns 0 after a graceful stop. A start-up
  failure or a crash still exits non-zero.
- A stop no longer waits for renders. FFmpeg jobs, running or queued, are cancelled at once, the requests waiting for them
  get 503 with `Retry-After` (or a closed connection), and no FFmpeg process or scratch file is left behind.
- A data folder the process cannot use (missing parent, a file in its place, not writable, almost no free space) now
  prints one sentence that names the folder, the user id and the fix, and exits with code 78, instead of a traceback.

### Fixed (media)

- FFmpeg work is admitted by estimated memory instead of a flat process count: each job states its peak (from the
  frame size, bit depth, decoder threads, tone mapping and job kind) and starts when it fits a 1.1 GB budget, so
  three 2160p renders no longer run together while three 1080p ones still do. Large jobs wait in line without being
  starved, and a job larger than the budget runs alone. 2160p sources decode with 2 threads, which uses about a third
  less memory.

### Security (media)

- Every FFmpeg and ffprobe input is limited to local files and pipes and to the container formats a library uses, so
  a playlist, concat script or other file that only pretends to be a video cannot make FFmpeg open an address or
  another file. Embedded subtitle extraction uses the same command prefix.

### Fixed (web interface)

- Back and Forward no longer break the search page: the history snapshot cache is off, so each step loads the address
  from the server, and no script keeps a reference to a replaced element.
- Typing a word adds no history entries; "More results" puts `?page=N` in the address, moves focus to the first new
  result, and a `?page=N` address shows pages 1 to N.
- Keyboard focus is kept or moved on purpose when Keep, Make clip, Cancel, the timing buttons and filter chips change.
- Single-key shortcuts can be turned off in Appearance.
- Share, Copy and Save start inside the tap with a picture that is already ready, and say "Ready. Tap Share again." when
  the browser still refuses. The scene page always exports the full frame, and file names never contain a colon.
- Save without script on the meme and strip pages downloads the captioned picture.
- Subtitle text and titles use `dir="auto"` so right-to-left lines read correctly.
- The builder preview stays in view on phones while you edit.
- Saved items show show, season, episode (or year) and moment. One wording for "Nothing found" and the make buttons.

### Security

- A Host check on every request stops DNS rebinding: a name that is not an IP address, `localhost`, a single-label
  name or a `.local`, `.lan`, `.home.arpa` or `.internal` name is refused with 421 and a page that names the
  setting to add. Other names are allowed with `PLEXIAC_ALLOWED_HOSTS` (a lone `*` turns the check off).
- State-changing requests with `Sec-Fetch-Site: cross-site` are refused whatever `Origin` says, and every response
  carries `Cross-Origin-Resource-Policy: same-origin`.
- Loading `/setup/libraries` or `/setup/files` no longer calls Plex, rewrites the library table or opens media
  files; "Refresh from Plex" and "Test the files" are buttons that POST.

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

- A saved entry with malformed `params` no longer makes its page answer 500: uploads accept only `t`, `start`, `end`
  and up to four panels, and a bad stored value gives no scene link.
- A very large number in any query, path or form value (or a form key with thousands of digits) is a 422 with the
  normal error page instead of a 500; non-finite numbers in the settings form are a message.
- Typing a misspelled last word (`are you kiding`) now shows the same "Showing results for ..." answer as pressing
  Enter, instead of "Nothing found" until then.
- `GET /saved` was registered twice; the dead copy is gone and a test checks that no route is registered twice.
- The subtitle offset is applied by one helper instead of four copies.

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

- Deployment (M4): `compose.yaml` and `.env.example` to copy. The container runs with a read-only root file system,
  no capabilities, no new privileges, memory, CPU and process limits, media mounted read-only, one data folder, and
  the port published on the loopback address by default. A graceful stop takes under a second.
- Release automation: pushing a HashVer tag builds the image, checks it, publishes
  `ghcr.io/wptk/plexiac:<version>` and `:latest`, labels it with the standard OCI labels and creates the GitHub release
  with the notes from this file. The tag must equal what `scripts/hashver.sh` gives for its commit.
  `scripts/changelog.py` cuts the notes and closes the "Unreleased" section.
- Documentation: a README with an install quick start, a full install guide (`docs/install.md`) and a maintenance
  cheat sheet (`docs/maintenance.md`); the release steps are in `CONTRIBUTING.md`.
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
