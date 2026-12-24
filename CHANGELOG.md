# Changelog

Notable changes, newest first. Versions follow [HashVer](https://miniscruff.github.io/hashver/)
(`YYYY.MM.DD.<commit>`); section names follow [Keep a Changelog](https://keepachangelog.com/),
plus a "Maintenance" section for upkeep that users do not see.

## Unreleased

### Added

- Plexiac asks Plex for new, changed and removed titles by itself every 6 hours. Before, that happened only during setup
  and when you pressed Sync libraries, although the guide said otherwise. Status shows when the last sync was.
- A sync of a big library takes minutes instead of over an hour: titles are asked for a hundred at a time.
- Titles that could not be read are tried again a week after their last attempt, and at once with Try again on Status.
- Files whose path is longer than 260 characters on Windows can be read.
- Subtitle files timed in picture frames (MicroDVD) can be read when they do not state their frame rate.
- Before reading subtitles inside a video, Plexiac checks that the track Plex listed is really that track, and finds the
  right one when the file was replaced.
- On a tall enough phone held upright, the picture, the caption box and the buttons stay above the keyboard while you type a
  caption. The frame strip is hidden until you leave the box, so fewer lines of the script show.
- Subtitles in other languages can be searched: choose them under Settings, Languages, which shows how many titles each
  has. English alone stays the default.
  Titles already read are brought up to date by themselves at the first start.
- A GIF or video can show each subtitle line while it is spoken (Options, Captions). One caption stays the default.
- A title's black bars can be detected again, or never cropped, from Options in the editor.
- Settings has a new section, More ways to read, with three switches. All are off until you turn them on, and each
  reads one title at a time, slowly, after the plain subtitles are done:
  - Picture subtitles: reads English subtitles that are pictures (Blu-ray and DVD) with text recognition on this
    machine, so those titles become searchable. Expect a few wrong letters.
  - Closed captions: reads the captions hidden in the video of recordings that have no subtitle track.
  - Speech: transcribes titles that have no subtitles at all, with a small model that ships inside the image and
    runs on this machine. It is slow, loses speech under music, and some words will be wrong.
- Optional hardware decoding on Linux with an Intel or AMD graphics chip: uncomment the device lines in the compose
  file and stills and clips are decoded on it, with the processor taking over for anything it cannot read. It saves
  processor time rather than waiting time. The image is larger by the two drivers.
- The Status page says which colour path Dolby Vision profile 5 titles use.
- Captions draw Arabic, Hebrew and monochrome emoji with real glyphs, in the right reading order.
- Captions can use font files you put in a `fonts` folder inside the data folder, so Chinese, Japanese, Korean and
  other scripts can be drawn. The editor says which caption characters no font can draw.
- Reading subtitles waits until you press Start reading in setup, so nothing is fetched while you are still choosing
  libraries and folders.
- A new command, `plexiac rebuild-index`, throws away the search index and reads subtitles again without touching
  Saved, your settings or your Plex sign-in. The Status page has a "Read all again" button for it.
- Status can save a list of the titles that have no subtitles (or only pictures or captions), with the file name each
  subtitle should have, for use with the subtitle tool you already run.
- Error answers from the API now carry a short code next to the sentence, so a tool can tell a missing file from a
  missing title without reading the words.
- A search for words close together stops when you type the next letter or leave the page. When it runs out of
  time, the results, the filter sheet and a title's lines say "Some results may be missing", and `/api/search`
  reports the answer as incomplete.
- The most common words in the library search faster the first time they are typed.

### Changed

- A GIF or video made before this update is made again the next time it is asked for, with the new caption drawing.
- The database moves to version 5 on first start. Going back to an older version afterwards means restoring the
  backup taken before the update.
- The image is about 150 MB larger: it now carries Tesseract with English data (picture subtitles) and the speech
  program with its model. Both are built in or installed when the image is made; nothing is downloaded when
  Plexiac runs.
- A rebuild sends titles whose text came from one of the optional readers back to that reader, and does not repeat
  a read that found nothing.
- The Status page names both titles when a plain subtitle job and a reader job run together.
- Dolby Vision profile 5 pictures and clips go through FFmpeg's Vulkan tone-mapping filter. The image now carries a
  software Vulkan device for it (about 12 MB). Where no device works, the earlier conversion is used as before.
- Typing a search no longer reads a word's whole list of items to check spelling; the count comes from the stored
  vocabulary.
- Filtering a search by show, genre, actor or year no longer slows down the counts beside the results.
- A search for words close together has a time budget: half a second while you type, two seconds once submitted.
- Thumbnails of 1080p or smaller video no longer wait behind two large 2160p renders.
- Reading subtitles from Matroska and transport-stream video files is faster on slow storage: the file is fed to
  FFmpeg in large pieces instead of FFmpeg's own small reads.

### Fixed

- Searching no longer stalls for a second or more while titles are being read.
- Result cards in one row now end their title row at the same height.
- Saving a setting now shows its words ("Libraries saved.", "Reading pace saved.", "Languages saved.", "Storage saved."
  or, under More ways to read, "Choices saved.") beside the section's heading, and removing a piece shows "Removed" above the Saved
  wall, where before only a screen reader heard them. The Look section shows the new look instead.
- Large and portrait MP4 clips now count their real memory use, so they no longer let more work run at once than the memory budget allows.
- As a result, MP4 clips 640 or 720 wide made from 1080p video, landscape as well as portrait, can now wait in the queue behind other work instead of starting at once.
- MP4 encoding now uses at most four threads, so a higher FFmpeg thread setting no longer makes it take more memory than planned.
- Changing a title's subtitle timing while a followed clip is being saved no longer stores lines at the new timing under the old one.
- The editor stays usable in short windows.
- Pictures that are still loading show a tint and a gentle pulse, and one that fails leaves a plain box.
- The saved limit now counts thumbnails. Nothing already saved is removed by the upgrade, which adds database step 5.
- Pressing Save twice saves once.
- Emptying the search box after a search from the start page needs one Back press.
- Old results cannot be tapped while new ones load.
- A refused setting puts the cursor on the field to fix.
- A mistyped address shows the app's own message.
- Stills and clips from MPEG transport stream (.ts) recordings could fail near the end, show a frame other than the one asked for, or come out empty.
- The Start page no longer says reading is unfinished because titles wait for a reader that is switched off.
- A search repeated just after items were removed or changed no longer answers from the previous result while the index reloads.
- The GIF editor no longer replaces "Making GIF" or "Cancelled" with a late length announcement for screen readers.
- Going Back while a search is still loading no longer flashes "Could not reach the server" in Safari.
- The server no longer keeps a database connection open for every worker thread it has retired. On a server left
  running, the count of open files and the memory in use grew with every burst of searches.
- One damaged subtitle file can no longer freeze the whole server. Subtitle files are now read in a separate process
  with limits on time, size (16 MiB) and memory; a file over any of them fails its own job with a plain reason.
- A very long subtitle line that opens a bracket and never closes it is read in time that grows with its length, not
  with the square of it.
- Long Chinese, Japanese and Korean captions wrap between characters instead of shrinking to the smallest size.
- A subtitle read that was left half-recorded is picked up again after minutes, not hours, for an ordinary-length
  title.
- A damaged subtitle file in TTML form fails with the usual unrecognised-format message instead of a raw XML error.
- A full data folder now says "The data folder is full" instead of a confusing error.
- Two Plexiac processes starting together on an older database no longer fail on the upgrade.
- A result picture that left the page just as it arrived no longer logs a failed load in Safari.
- A search that found nothing no longer runs the close-together match up to three times.
- The demo library's generated videos hold the same pictures on every build. Their colours were picked at random,
  and one video could come out as a single flat colour.
- Leaving the results while a search was still loading (Show in the filter, or a tap on a result) no longer runs the
  "Could not reach the server." answer in Safari.
- In Safari, Back or Forward to another page while a search is still loading no longer leaves "Could not reach the
  server" on the page being left.
- While search is still starting, "Could not reach the server" is no longer written over a moment later, and a page
  you come back to after that error shows the search its results belong to.

### Security

- A release can now only be started by hand from the main branch. The rule is a repository environment, so a tagged
  commit that changes the release workflow cannot get around it. Pushing a tag alone publishes nothing.
- The image no longer contains pip. The app installs nothing at run time, and the libraries bundled inside pip were
  the only fixable high findings in the first scan of the image.

### Maintenance

- The three new readers are tested against the real programs inside the built image: Tesseract on a hand-made
  Blu-ray picture subtitle track, FFmpeg on generated closed captions, and the speech program on a short recording.
  The container gate also runs each reader through the app inside the 2 GB container and checks the text it read,
  the search hit, its temporary folders and its memory.
- The manual browser pass is now eleven browser tests that run at phone and wide size in both engines and write a
  report with pictures. The review rules are written down in CONTRIBUTING.
- One script, `scripts/release_gate.py`, collects every release check into one report and refuses to call a release
  ready while any part is missing or only partly done. CI keeps the files it reads: the dependency audit, the image
  scan, the container gate's figures and the browser pass.
- The container gate fails an image whose Vulkan tone-mapping self-test does not pass.
- Property tests check search, cue lookup, typo correction and subtitle parsing against simple reference answers, and
  send generated input to every route.
- The real-library check retries a black first picture at the next spoken line, reports the first picture of each
  title separately from the speed limits, and never reports a check it could not run as passed.
- A nightly run soaks the built image under its 2 GB limit, watching memory and open files, and fuzzes the subtitle
  readers. A red night opens an issue.
- The fuzz run now runs each input in the reader process: an input that hangs is saved, named and fails the run. It
  used to wait in silence until the job's time ran out.
- `bench/rebuild_bench.py` times a rebuild of a generated index and the searches that run meanwhile.
- Every FFmpeg start now fixes its own thread counts (decode, filter, encode) instead of following the machine's
  processor count, so a render uses the same few threads on a small machine and a large one. The container gate
  records the most processes the container used and has a budget for it.
- Tests upgrade every earlier database version with data and pin the released database steps.
- The browser tests in CI run four files at a time, and each test server holds its port from the moment it is chosen.
- CI audits the Python dependencies and scans the built image for known vulnerabilities, and fails on a high or
  critical finding that has a fix. An accepted finding needs a reason and a last day.
- Adding a search to history no longer makes a throwaway copy of the whole page.
- The browser tests wait for the page to change before they read it, everywhere: 43 places read too early once the
  files ran side by side. A console error now names the request that failed.
- The container gate times twelve 1080p thumbnails requested while two 2160p GIFs render, with a 5 s median budget,
  and fails unless every one answered while both renders were still running.

## 2026.12.21.0135ec44d2ba (2026-12-21)

### Fixed

A sweep of every page at phone, sideways-phone, tablet and desktop sizes looked for controls a person cannot reach
or see. These are its fixes.

- **Editor, on a phone.** The caption box and every button in the pinned block are always whole: the picture gets
  smaller to make room, and three lines of the script stay in view under it, in Strip with four frames too. The block
  no longer scrolls inside itself.
- A tap on a script line while the caption box has the keyboard now lands on that line. Before, the layout jumped as
  the box lost focus and the tap was lost.
- The editor opens with the current line in view, and the first move of the scrubber no longer jumps the page.
- In a window under 640 px high nothing in the editor is pinned. Before, between 521 and 639 px the picture stayed
  put and the caption box and buttons scrolled away behind it.
- In a short or sideways window the picture is brought into view when Make GIF is pressed and when the GIF is ready.
- A GIF is never shorter than half a second, and near the end of a file the first span keeps its usual length.
- In a very narrow window (200 % zoom on a small phone) the editor's top bar wraps, so Random can be reached.
- A very long word in the script, or in "Nothing for ...", wraps instead of running off the screen.
- **Filter.** With a phone on its side (700 to 899 px wide) the sheet stays inside the window; before, Close and half
  of the Show button were off the right edge. In a short window its top row and its Clear and Show buttons stay in
  view and only the choices scroll. Closing it no longer moves the results up the page in Safari.
- Emptying the search box returns to the start page instead of leaving a blank page.
- **Saved.** Back after "Show more" shows every piece that was loaded, not only the first 36. The empty page has a
  Search button. On a sideways phone a saved piece shows Save, Edit and Remove without scrolling.
- **Status.** Pause and Resume no longer move under the finger when pressed: the button now sits above the sentence.

### Maintenance

- A new layer of browser tests checks by finger, not by an automated click, that controls stay on screen and on top:
  every page at two phone sizes, and the editor's flows in each mode. An automated click scrolls a control into view
  first, which is how the faults above passed the older tests.

## 2026.12.21.ede0de276c46 (2026-12-21)

### Added

- Optional share links, off by default. With the five **Links** boxes of Settings, Web address filled in, **Copy link**
  uploads a saved GIF or video, only when you press it, to your own private bucket under a random name and copies the
  address; a separate Worker (`deploy/links-worker.js`) serves the bucket and Plexiac serves nothing public. It is the one
  feature that sends a file to an outside service, and only a file you chose to share. Removing a piece, by hand or by
  the automatic clean-up when Saved is full, ends its link. With nothing set up there is no button and no outgoing request.

### Fixed

- The small pictures in the scrubber, the GIF strip and the Strip frames can no longer be picked up and dragged as
  pictures.

### Maintenance

- The WebKit test job prints each test's name as it starts, and the two browser jobs have 30 and 35 minutes.

## 2026.12.21.8658a5ae8b43 (2026-12-21)

### Fixed

- On a phone the caption box and the buttons stay with the picture, and only the script scrolls under them.
  Before, moving the scrubber scrolled the script and carried the caption box and the buttons out of sight
  behind the picture. The caption box grows to three lines and then scrolls. In a window under 640 px high nothing is
  pinned; there the page no longer scrolls by itself when the scrubber moves, so the script does not follow it.

## 2026.12.21.ad42335329ec (2026-12-21)

### Added

- **A new interface.** Search is one box, and results are pictures with the line under the frame. A new editor at
  `/edit/{item}` replaces the scene page and the three makers: one picture, one caption box and one scrubber, with
  Meme, Strip and GIF modes, and Options for the rest. Saved is a grid of what you made, Settings is plain, and
  Status and first run are redone to match. Every string follows new copy rules, checked by `scripts/check_copy.py`.
- A meme, strip or GIF is kept in Saved when it is made. You no longer choose to keep it.
- Reading subtitles has one control with three speeds, Gentle, Normal (the default) and Fast. Reading never stops
  by itself: it slows down while Plex streams or the machine is busy, speeds up again afterwards, and stops only
  when you press Pause. Status says in one sentence why reading is slow.
- Settings has a Web address page for extra names, the proxy address and the path. A change applies at once.
  Names ending in `.ts.net` are answered without a setting, so a Tailscale HTTPS address works as it is.
- An MP4 clip can carry sound: `sound` on `POST /api/clip` adds one stereo track cut to the same start and end as
  the picture. A source with no audio still makes a clip, without sound.

### Changed

- Everything you make is kept in Saved. When Saved reaches its limit, the oldest pieces are removed to make room;
  earlier releases refused a new piece instead. The default limit is now 5 GB. Raise it under Settings, Storage
  to keep more.
- Old addresses redirect: `/scene/{item}` and the `/make/meme`, `/make/strip` and `/make/clip` pages answer with a
  redirect to `/edit/{item}`, keeping the title and the moment.
- The install is one file. `compose.yaml` holds the media folder, the data folder, the port and the image tag as
  plain lines. No time zone setting is needed.

### Removed

- The `.env` file and every `PLEXIAC_` setting you could change. The extra web names, the proxy address, the path
  and the Plex address and token are no longer read from the environment. The Plex address and token come only from
  the sign-in pages.
- The quiet hours and the stream-count settings of reading subtitles (`quiet_hours`, `slow_at_streams`,
  `pause_at_streams`, `pause_on_transcode`, `slow_readrate`, `idle_workers`), replaced by the three speeds.
- The result layouts. The `default_layout` setting is discarded: a stored value is ignored and a client that still
  sends it is not refused.

### Fixed

- Pause on the Status page stops the reads that are under way, not only the next ones. They start again from the
  beginning of the title when you resume.

### Security

- The host check looks at the name the client itself sent before any header from a trusted proxy is used. A forged
  `X-Forwarded-Host` can no longer stand in for a foreign name when the trusted proxy address also covers ordinary
  clients. A proxy must send the original name or an address as `Host`.

### Upgrading from the previous release

1. Note the values in your `.env`, if you set any.
2. Replace `compose.yaml` with the new one and edit its four plain lines (image, port, media folder, data folder)
   to match your old setup. Delete `.env`. Start the new release.
3. Open Plexiac by its address on your own network and go to Settings, then Web address. Enter the values you had
   in `PLEXIAC_ALLOWED_HOSTS`, `PLEXIAC_TRUSTED_PROXIES` and `PLEXIAC_ROOT_PATH`. An address, a one-word name and a
   name ending in `.ts.net` are answered without any setting.
4. If you set `PLEXIAC_PLEX_URL` and `PLEXIAC_PLEX_TOKEN`, sign in to Plex again when the app asks.
5. Saved now keeps everything you make and removes the oldest pieces when it is full. If you have pieces you want to
   keep for good, raise the limit under Settings, Storage, or save copies of them first.

### Maintenance

- Hardening, first wave: a threat model and a list of invariants whose code and test pointers are checked in CI,
  and a gate that scores a running instance against real media.

## 2026.12.20.d4f91d5389de (2026-12-20)

### Fixed

- Searching no longer pauses for about two seconds on a large library while it is still being indexed. The filter
  tables are now rebuilt in the background and a search is answered from the previous tables meanwhile, so a freshly
  indexed item can take a few seconds longer to show up in results and filter counts.

## 2026.12.20.a782dc938b44 (2026-12-20)

### Fixed

- A library that is switched off is no longer read. Its waiting jobs used to run anyway, so subtitles of a library
  switched off after the first sync were still fetched and indexed (though never shown in results). The jobs are
  kept, and run if the library is switched on again. The Status page no longer counts them as waiting.
- The search page no longer says "Still indexing" once everything has been read. It counted finished work as still
  waiting, so the notice and its "N of M are searchable" figure never went away.

## 2026.12.20.4e27f5319647 (2026-12-20)

The first release.

### Added

- **Search every line of dialogue** in the subtitles of a Plex library, as you type. A phrase can run across
  neighbouring lines but never across a scene break. Typos are corrected against the library's own words (a word the
  library knows is never rewritten), with "search exactly" to turn that off and a "Did you mean" line that never
  changes the search by itself. When the exact phrase is nowhere, words close together are found instead. Filters
  show live counts, and a result says "+N more in this episode".
- **Scene page**: step through the lines, move by one frame, 1 s, 10 s or 30 s, and shift the subtitle timing of one
  episode or film when it runs early or late.
- **Builders**: a captioned still, a strip of 2 to 4 panels, and a short clip as MP4, animated WebP or GIF with size
  presets. A render can be cancelled. Results can be kept in a saved gallery (2000 MB by default).
- **Copy, Share and Save** on every picture and clip. Over plain HTTP browsers allow only Save, and the page says so.
- **Pictures are cut on demand from the original files**, at the exact frame, with deinterlacing, black-bar removal,
  square pixels and HDR tone mapping. Nothing is extracted in advance; a disk cache (5000 MB by default) keeps what
  was made. Dolby Vision profile 5 colours are approximate.
- **Plex**: sign in with a plex.tv code, or type the server's address and a token. Libraries and items come from the
  Plex HTTP API, with path mapping for a server that sees the files under other paths.
- **Subtitles**: English text tracks (SRT, ASS/SSA, WebVTT and other text formats), beside the video or inside it,
  and tracks with no language label when there is no English one. Forced, commentary, signs and songs tracks are
  skipped.
- **A background crawler** that slows down or pauses while Plex is streaming or transcoding, with optional quiet
  hours, and a coverage report of what is searchable and why the rest is not.
- **Interface**: 24 colour themes, each light and dark, following the device or set by hand; three result layouts; a
  bottom bar on phones; a full keyboard map; a setup wizard, a status page and settings with per-field errors.
- **Deployment**: one container and a `compose.yaml` to copy. It stops cleanly in about a second, has a health check,
  says in one sentence why it cannot start when its data folder is unusable, and refuses to open a database written
  by a newer version. Install guide: `docs/install.md`. Upkeep: `docs/maintenance.md`.
- A JSON API and the commands `plexiac serve`, `plexiac sync` and `plexiac index-status`.

### Security

- Media is mounted read-only and never opened for writing. Plex's own database is never read. There is no telemetry,
  and no request goes anywhere but your Plex server and, for the sign-in code, plex.tv.
- There is no login: Plexiac is meant for a home network, and the compose file publishes it on this machine only
  unless you change that. Requests for a host name it was not told about are refused, as are state-changing requests
  from another site; pages carry a strict content security policy; proxy headers count only from trusted addresses.
- The container runs as an ordinary user with a read-only root file system, no capabilities, and memory, CPU and
  process limits.
- FFmpeg may open only local files in single-file container formats, so a playlist dressed as a video cannot make it
  fetch an address or read another file. FFmpeg jobs are admitted by estimated memory, and every build is tested in
  a 2 GB container.
- Uploads to the saved gallery are bounded in size, rate and time.

### Maintenance

- Releases are made by a workflow from a HashVer tag: it refuses a tag that is not its commit's own version or is
  not on `main`, never rebuilds a version that is already published, and fails loudly while the image is not public.

### Known limits

- Only English subtitles are searched (#65). Picture-based subtitles (PGS, VobSub) and closed captions inside the
  video stream are not read (#30, #31), and captions are drawn with fonts that do not cover Chinese, Japanese or
  Korean (#51).
- Not yet tried in Safari or on a real phone.
- Thumbnails wait while two 2160p renders are running (#58). A "words close together" search has no cost ceiling on
  an unusual library (#61). The builders are cramped in windows about 400 px high (#60).
- No command rebuilds the search index yet (#55), and a stored black-bar answer cannot be overridden per item (#57).
