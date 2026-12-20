# Changelog

Notable changes, newest first. Versions follow [HashVer](https://miniscruff.github.io/hashver/)
(`YYYY.MM.DD.<commit>`); section names follow [Keep a Changelog](https://keepachangelog.com/),
plus a "Maintenance" section for upkeep that users do not see.

## Unreleased

### Added

- Project skeleton: licence, contribution guide, issue and pull request templates.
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
