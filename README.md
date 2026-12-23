# Plexiac

Search every line of dialogue in your Plex library, pick the frame, and turn it into a captioned picture, a comic
strip or a GIF. Like [Frinkiac](https://frinkiac.com/), but for the shows and films on your own server.

It runs as one Docker container on your own machine, with no login and no cloud service. Share links are optional
and off until you set them up with a bucket of your own.

[![ci](https://github.com/WPTK/Plexiac/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/WPTK/Plexiac/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/WPTK/Plexiac)](https://github.com/WPTK/Plexiac/releases/latest)
[![licence](https://img.shields.io/github/license/WPTK/Plexiac)](LICENSE)

<p>
  <img src="docs/img/results-amber-light-phone.png" width="32%" align="top" alt="A phone showing the search box with a quote typed in and a wall of still frames, each with its matching line under it and the match in bold">
  <img src="docs/img/editor-meme-amber-light-phone.png" width="32%" align="top" alt="A phone showing the editor in Meme mode: a frame with a caption over it, a scrubber of small frames, the caption box, the Share, Copy and Save buttons and the lines of dialogue below">
  <img src="docs/img/editor-gif-amber-light-phone.png" width="32%" align="top" alt="A phone showing the editor in GIF mode: a frame, two handles on a strip of frames marking the start and the end, the caption box and a Make GIF button">
</p>

[Install guide](docs/install.md) · [Upkeep](docs/maintenance.md) · [Changelog](CHANGELOG.md) ·
[Questions and bugs](https://github.com/WPTK/Plexiac/issues)

## What it does

- **Search as you type.** Type a quote, typos and all. A word your library has never seen is corrected against the
  words it has. A phrase can run across neighbouring lines, but never across a scene break.
- **Results are pictures.** Each result is a frame with its line under it, and says how many more lines in the same
  episode match.
- **One editor, three modes.** Meme is one frame and a caption; a scrubber picks the frame. Strip joins two to four
  frames, each with its own caption. GIF has two handles on one strip of frames, for the start and the end, and can
  make a video with sound instead.
- **Tap a line to jump to it.** The lines around the moment are listed under the picture.
- **Share, Copy and Save**, and everything you make is kept in Saved so you can send it again.
- **Nothing is prepared in advance.** Pictures and clips are cut from your original files when you ask. A
  size-limited cache keeps the recent ones.
- **24 colour themes.** Light or dark follows the device.

## Quick start

You need a Plex server with subtitles, Docker with Compose, about 2 GB of free memory and a few GB of disk. The
folder that holds your films and series must be visible to Docker.

This is the short version for Linux. [The install guide](docs/install.md) explains every step, for Linux and for
Windows.

1. Make a folder for Plexiac's data and a folder for the setup file. The container runs as user 10001, which must own
   the data folder.

   ```sh
   sudo mkdir -p /srv/plexiac-data /srv/plexiac
   sudo chown 10001:10001 /srv/plexiac-data
   sudo chown "$USER" /srv/plexiac
   ```

2. Download the setup file.

   ```sh
   cd /srv/plexiac
   curl -fsSLO https://raw.githubusercontent.com/WPTK/Plexiac/main/compose.yaml
   ```

3. Open `compose.yaml` and set the two folders: your media before `:/media:ro`, and the data folder before `:/data`.

   ```yaml
       volumes:
         - /srv/media:/media:ro
         - /srv/plexiac-data:/data
   ```

   There is no `.env` file. Every other setting is in the app, under Settings.

4. Start it.

   ```sh
   docker compose up -d
   ```

5. Open <http://127.0.0.1:7539> on that machine and follow the setup pages: sign in to Plex, choose the server and
   the libraries, and test that Plexiac can open your files.

Search works as soon as the first titles are read. Reading a large library takes a while; the Status page shows how
far it is.

## More pictures

<p>
  <img src="docs/img/saved-amber-light-phone.png" width="32%" align="top" alt="A phone showing Saved: a wall of captioned frames, one of them marked GIF">
  <img src="docs/img/results-amber-dark-wide.png" width="64%" align="top" alt="A wide dark screen showing three search results as still frames with the matching line under each">
</p>

![The same results page in six colour themes, three light and three dark, side by side](docs/img/themes.png)

## How it works

```mermaid
flowchart LR
    B[Your browser] --> P[Plexiac]
    P -- asks for libraries and subtitles --> S[Your Plex server]
    P -- reads, never writes --> M[(Your media folder)]
    P --> D[(Data folder: index, picture cache, Saved)]
```

Plexiac asks Plex for your libraries, then collects each title's subtitles: first the subtitle files and tracks Plex
already holds, then the text subtitles stored inside the video files, which it reads in the background, one file at a
time. It slows down while someone is watching or the machine is busy, and it never stops by itself. Settings has three
speeds for this: Gentle, Normal and Fast.

Each film or episode becomes one searchable document in a SQLite index. Pictures and clips are cut with FFmpeg from
the original files.

## Privacy and safety

- Everything stays on your machine. Plexiac talks to your Plex server and nothing else. The only outside call is to
  plex.tv, during the optional "Sign in with Plex" step, which you can skip by pasting a token.
- No telemetry, no account, no third-party service.
- The one exception is yours to switch on. If you fill in the Links boxes under Settings, Web address, the Copy link
  button uploads the one GIF or video you press it on to your own bucket, and nothing else. Left empty, there is no
  button and no outgoing request. See "Share links" in [docs/install.md](docs/install.md).
- Your media is mounted read-only, so nothing can change or delete it.
- **There is no login.** Plexiac is for a network you trust. Never forward its port from your router to the internet.
  Out of the box it answers only on the machine it runs on.

## Phones and other devices

The install guide shows two ways to reach Plexiac from a phone:
[open it to your home network](docs/install.md#option-a-open-it-to-your-home-network-plain-http), or
[put an HTTPS front on it](docs/install.md#option-b-https-through-a-front). Browsers allow the Share and Copy buttons
only over HTTPS; over plain HTTP you get Save.

Plexiac answers on the machine's address, on one-word names, and on names ending in `.local`, `.lan`, `.home.arpa`,
`.internal` or `.ts.net` (Tailscale). It refuses any other name with a page that says so. To add a name, or to tell it
about a proxy, open **Settings, Web address** in the app.

## Known limits

- English subtitles are searched unless you choose other languages in Settings. Thai is not offered. The picture and
  speech readers understand English only.
- Subtitles stored as pictures (PGS, VobSub) and closed captions inside the video stream are not read
  ([#30](https://github.com/WPTK/Plexiac/issues/30), [#31](https://github.com/WPTK/Plexiac/issues/31)).
- Captions are drawn with fonts that do not cover Chinese, Japanese or Korean
  ([#51](https://github.com/WPTK/Plexiac/issues/51)).

Plexiac is young and changes quickly. The [changelog](CHANGELOG.md) lists what each release does, and progress is
tracked in the [milestones](https://github.com/WPTK/Plexiac/milestones) and in
[`docs/PROJECT_STATE.md`](docs/PROJECT_STATE.md).

## Documentation

- [Install guide](docs/install.md): every step, first-run setup, phones, troubleshooting.
- [Maintenance cheat sheet](docs/maintenance.md): update, roll back, back up, move, clean up, remove.
- [Security](SECURITY.md) and [contributing](CONTRIBUTING.md).

## Versions

Plexiac uses [HashVer](https://miniscruff.github.io/hashver/): a date and a commit, for example
`2026.12.21.ad42335329ec`. The date is the commit date in UTC; the last part is the first 12 characters of the commit
hash. The same string names the git tag, the container image and the version in the app, so a bug report always
points at exact code. A newer date is a newer build.

## For developers

[CONTRIBUTING.md](CONTRIBUTING.md) covers the set-up, the tests and the commit conventions.

`bench/search_bench.py` builds an index through the real indexing code and times the real search, per stage. With the
dependencies installed:

```sh
PYTHONPATH=src python bench/search_bench.py --synthetic 2000 --json bench-result.json
```

It prints a Markdown table of p50, p95 and max per query class, with build time, database size, peak memory and the
cold first query.

## Licence

[MIT](LICENSE)

## Credits

Screenshots show scenes from [Tears of Steel](https://mango.blender.org/), (CC) Blender Foundation |
mango.blender.org, used under the [Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/)
licence.

Built with [FastAPI](https://fastapi.tiangolo.com/), [SQLite](https://sqlite.org/), [FFmpeg](https://ffmpeg.org/),
[htmx](https://htmx.org/) and [Pillow](https://python-pillow.org/).
