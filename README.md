# Plexiac

Search every line of dialogue in your Plex library, jump to the scene, and turn it into a meme, a comic strip
or a GIF. Like [Frinkiac](https://frinkiac.com/), but for the shows and films on your own server.

> **Status: under construction.** Nothing here is ready to install yet. Progress is tracked in the
> [milestones](https://github.com/WPTK/Plexiac/milestones) and in [`docs/PROJECT_STATE.md`](docs/PROJECT_STATE.md).

## What it will do

- **Find the line.** Type a quote, typos and all, and get every scene where it is said, across films and
  series. Narrow the results by show, season, actor, director, genre, decade and more.
- **See the scene.** Step through the surrounding dialogue, scrub frame by frame, nudge the timing when the
  subtitles run early or late.
- **Make the thing.** Captioned stills, two-to-four panel strips, and trimmed GIF, WebP or MP4 clips sized
  for chat apps. Copy, share or download in one tap.

It runs as a single Docker container on your own network. Media is mounted read-only, frames are cut on
demand from the original files, and nothing leaves your network.

## Versions

Plexiac uses [HashVer](https://miniscruff.github.io/hashver/): a date and a commit, for example
`2026.12.19.67092445a1ab`. The date is the commit date in UTC; the last part is the first 12 characters of the
commit hash. The same string names the git tag, the container image and the version in the app footer, so a
bug report always points at exact code. Newer date, newer build; there are no major or minor numbers to
interpret.

## Benchmark

`bench/search_bench.py` builds an index through the real indexing code and times the real search, per stage
(match, rank, facets, cue locator, total). With the dependencies installed:

```sh
PYTHONPATH=src python bench/search_bench.py --synthetic 2000 --json bench-result.json
```

`--synthetic N` generates a deterministic corpus of invented items; the default database is a temporary directory
(`--data-dir` to keep it). It prints a Markdown table of p50, p95 and max per query class, plus build time,
database size, peak memory and the cold first query.

## Licence

[MIT](LICENSE)
