# Plexiac

Search every line of dialogue in your Plex library, jump to the scene, and turn it into a captioned picture, a
comic strip or a short clip. Like [Frinkiac](https://frinkiac.com/), but for the shows and films on your own server.

It runs as one Docker container on your own machine, with no login and no cloud service. Share links are optional
and off until you set them up with a bucket of your own.

## What it looks like

Type a quote, typos and all. Results are a wall of pictures with the line under each frame. A result says how many
more lines in the same episode match.

![A phone showing the search box with a quote typed in and a wall of still frames, each with its matching line under it and the match in bold](docs/img/results-amber-light-phone.png)

On a wide screen the wall has more pictures to a row.

![A wide dark screen showing three search results as still frames with the matching line under each](docs/img/results-amber-dark-wide.png)

Pick a frame to open the editor. In Meme mode you move a scrubber to choose the frame and edit the caption. The lines
around that moment are listed below; tap one to jump to it and use its words. Share, Copy and Save are under the
caption.

![A phone showing the editor in Meme mode: a frame with a caption over it, a scrubber of small frames, the caption box, the Share, Copy and Save buttons and the lines of dialogue below](docs/img/editor-meme-amber-light-phone.png)

Strip mode joins two to four frames, each with its own caption. GIF mode has two handles on one strip of frames, for
the start and the end. Under Options you can make a video with sound instead of a GIF (Video with sound).

![A phone showing the editor in GIF mode: a frame, two handles on a strip of frames marking the start and the end, the caption box and a Make GIF button](docs/img/editor-gif-amber-light-phone.png)

Everything you make is kept in Saved, so you can send it again later.

![A phone showing Saved: a wall of captioned frames, one of them marked GIF](docs/img/saved-amber-light-phone.png)

There are 24 colour themes. Light or dark follows the device, and you choose the theme in Settings.

![The same results page in six colour themes, three light and three dark, side by side](docs/img/themes.png)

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
3. Open it and change the four install values: the image, the port and the two folder lines (your films and series,
   and the data folder). There is no `.env` file. Everything else is in Settings after it starts.
4. Start it: `docker compose up -d`
5. Open <http://127.0.0.1:7539> in a browser on that machine and follow the setup pages: sign in to Plex, choose the
   server and libraries, and test that Plexiac can open your files.

## How search works

Plexiac asks Plex for your libraries, then collects each title's subtitles: first the subtitle files and tracks
Plex already holds, then the text subtitles stored inside the video files, which it reads in the background, one
file at a time. It slows down while someone is watching or the machine is busy, and it never stops by itself. Settings has
three speeds for this: Gentle, Normal and Fast. Each film or episode becomes one searchable
document, so a phrase can run across neighbouring lines of dialogue but never across a scene break. Typing is
forgiving: a word the library has never seen is corrected against the words it has, and a word it does know is never
rewritten. Pictures and clips are not stored in advance: they are cut on demand from your original files with
FFmpeg, and a size-limited cache keeps the recent ones.

## Privacy

Everything stays on your machine. Plexiac talks to your Plex server and nothing else. The only outside call is
to plex.tv, during the optional "Sign in with Plex" step, which you can skip by pasting a token instead. There is no
telemetry, no account and no third-party service. Your media is mounted read-only, so nothing can change or delete it.

The one exception is yours to switch on. If you fill in the Links boxes under Settings, Web address, the Copy link
button uploads the one GIF or video you press it on to your own bucket, and nothing else. Left empty, there is no
button and no outgoing request. See "Share links" in [docs/install.md](docs/install.md).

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
