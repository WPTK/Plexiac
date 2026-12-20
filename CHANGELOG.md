# Changelog

Notable changes, newest first. Versions follow [HashVer](https://miniscruff.github.io/hashver/)
(`YYYY.MM.DD.<commit>`); section names follow [Keep a Changelog](https://keepachangelog.com/),
plus a "Maintenance" section for upkeep that users do not see.

## Unreleased

### Added

- An MP4 clip can carry sound: `sound` on `POST /api/clip` adds one stereo track cut to the same start and end as
  the picture. A source with no audio still makes a clip, without sound.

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
