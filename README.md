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

## Reaching it

There is no login: Plexiac is meant for a network you trust. It answers on `127.0.0.1`, on the address of the
machine it runs on, and on single-word, `.local`, `.lan`, `.home.arpa` and `.internal` names. It refuses any other
`Host` name with a page that says so (this stops a web page on the internet from steering your browser at it by
pointing its own name at your network address).

To reach it through an HTTPS front, such as a tailnet proxy, a reverse proxy or a tunnel, set these in the
container's environment:

- `PLEXIAC_ALLOWED_HOSTS`: the names people type, comma-separated. An exact name (`plexiac.example`) or a suffix
  that starts with a dot (`.tail.example`). A lone `*` turns the check off; that is unsafe and only for a front that
  already filters the `Host` header.
- `PLEXIAC_TRUSTED_PROXIES`: the address or range of the proxy (default: loopback only). Only then are
  `X-Forwarded-Host` and `X-Forwarded-Proto` believed, and the forwarded name must be allowed too.
- `PLEXIAC_ROOT_PATH`: a sub-path the proxy serves it under, such as `/plexiac`.

The container's own health check uses `127.0.0.1` and needs no setting.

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
