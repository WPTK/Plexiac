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
  timeouts and cancellation.
