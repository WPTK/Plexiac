# Plexiac

Search every line of dialogue in your Plex library, jump to the scene, and turn it into a captioned picture, a
comic strip or a short clip. Like [Frinkiac](https://frinkiac.com/), but for the shows and films on your own server.

It runs as one Docker container on your own machine, with no login and no cloud service.

## What it looks like

Search on a phone: type a quote, typos and all, and every scene that says it appears with the matching line.

![A phone showing the search page with a quote typed in and a list of matching scenes, each with a still frame and the line of dialogue highlighted](docs/img/search-phone.png)

The same page on a wide screen, with the filters (show, season, actor, director, genre, decade) beside the results.

![A wide screen showing the search results with a column of filters on the left and result rows on the right](docs/img/search-wide.png)

A scene: the surrounding dialogue, frame-by-frame stepping, and a control to fix subtitles that run early or late.

![A phone showing one scene with its still frame, the lines of dialogue around it and buttons to make a picture, a strip or a clip](docs/img/scene-phone.png)

Make a captioned picture, or a strip of two to four panels.

![A phone showing the picture maker with a still frame, a caption typed over it and the Copy, Share and Save buttons](docs/img/meme-phone.png)

Trim a clip and choose a size that suits the chat app you will send it to.

![A phone showing the clip maker with a start and end handle on a timeline, a format choice of MP4, WebP or GIF and a preview](docs/img/clip-phone.png)

Many colour themes, each in light and dark, chosen per device.

![A grid of the same search page in several colour themes, in light and dark](docs/img/themes.png)

## What you need

- A **Plex server** with your films and series, and its subtitles (Plexiac reads the ones Plex knows about, and the
  ones stored inside your video files).
- **Docker**: Docker Engine with the Compose plugin on Linux, or Docker Desktop with WSL2 on Windows.
- The media must be **reachable by the container**: a folder on the same machine, or a drive or share mounted on it.
- A few GB of free disk for Plexiac's own data, and about 2 GB of memory to spare.

## Quick start

The short version. [The install guide](docs/install.md) has every step explained, for Linux and for Windows.

1. Make two folders: one for Plexiac's data, one place to keep the setup file.
2. Download [`compose.yaml`](compose.yaml) into the second folder.
3. Open it and change the two folder lines: the folder with your films and series, and the data folder.
4. Start it: `docker compose up -d`
5. Open <http://127.0.0.1:7539> in a browser on that machine and follow the setup pages: sign in to Plex, choose the
   server and libraries, and test that Plexiac can open your files.

## How search works

Plexiac asks Plex for your libraries, then collects each title's subtitles: first the subtitle files and tracks
Plex already holds, then the text subtitles stored inside the video files, which it reads in the background, one
file at a time, and slows down while someone is watching or the machine is busy. It never stops by itself. Each film or episode becomes one searchable
document, so a phrase can run across neighbouring lines of dialogue but never across a scene break. Typing is
forgiving: a word the library has never seen is corrected against the words it has, and a word it does know is never
rewritten. Pictures and clips are not stored in advance: they are cut on demand from your original files with
FFmpeg, and a size-limited cache keeps the recent ones.

## Privacy

Everything stays on your machine. Plexiac talks to your Plex server and nothing else. The only outside call is
to plex.tv, during the optional "Sign in with Plex" step, which you can skip by pasting a token instead. There is no
telemetry, no account and no third-party service. Your media is mounted read-only, so nothing can change or delete it.

## Reaching it from other devices

There is no login: Plexiac is meant for a network you trust, and it should never be forwarded from your router to the
internet. By default it answers only on the machine it runs on. The install guide shows how to open it to your home
network, and how to put an HTTPS front on it for phones (needed for the Copy and Share buttons).

It answers on `127.0.0.1`, on the address of the machine it runs on, and on single-word, `.local`, `.lan`,
`.home.arpa`, `.internal` and `.ts.net` (Tailscale) names. It refuses any other `Host` name with a page that says so
(this stops a web page on the internet from steering your browser at it by pointing its own name at your network
address). For an HTTPS front, such as a reverse proxy or a tunnel, open **Settings, Web address** in the app. The
three fields apply as soon as you save; nothing is set in the compose file or the environment:

- **Extra names**: the names people type, comma-separated. An exact name (`plexiac.example`) or a suffix
  that starts with a dot (`.tail.example`). A lone `*` turns the check off; that is unsafe and only for a front that
  already filters the `Host` header.
- **Proxy address**: the address or range of the proxy (default: this machine only). Only then are
  `X-Forwarded-Host` and `X-Forwarded-Proto` believed, and the forwarded name must be allowed too.
- **Path**: a sub-path the proxy serves it under, such as `/plexiac`.

## Documentation

- [Install guide](docs/install.md): every step, first-run setup, phones, troubleshooting.
- [Maintenance cheat sheet](docs/maintenance.md): update, roll back, back up, move, clean up, remove.
- [Security](SECURITY.md) and [contributing](CONTRIBUTING.md).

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

## Status

Plexiac is young and changes quickly; the changelog lists what each release does. Progress is tracked in the
[milestones](https://github.com/WPTK/Plexiac/milestones) and in [`docs/PROJECT_STATE.md`](docs/PROJECT_STATE.md).

## Licence

[MIT](LICENSE)

## Credits

Screenshots show scenes from [Tears of Steel](https://mango.blender.org/), (CC) Blender Foundation |
mango.blender.org, used under the [Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/)
licence.

Built with [FastAPI](https://fastapi.tiangolo.com/), [SQLite](https://sqlite.org/), [FFmpeg](https://ffmpeg.org/),
[htmx](https://htmx.org/) and [Pillow](https://python-pillow.org/).
