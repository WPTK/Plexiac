# Install guide

This guide takes you from nothing to a working Plexiac, one step at a time. You do not need to be a programmer.
Where a step differs, there is a **Linux** version and a **Windows** version (Docker Desktop with WSL2). Anything in a
grey box is typed into a terminal: on Linux, the Terminal app; on Windows, PowerShell.

Words you may meet:

- **Docker** runs programs in sealed boxes called *containers*, so they do not mix with the rest of your machine.
- **Compose** is Docker's way of describing a container in a small text file (`compose.yaml`).
- **Image** is the ready-made program Docker downloads. Plexiac's image is published on GitHub.
- **Port** is a numbered door on your machine. Plexiac uses door 7539.

## Contents

1. [Before you start](#1-before-you-start)
2. [Make the folders](#2-make-the-folders)
3. [Write the `.env` file](#3-write-the-env-file)
4. [Start it](#4-start-it)
5. [First-run setup](#5-first-run-setup)
6. [Reaching it from a phone](#6-reaching-it-from-a-phone)
7. [What the first crawl does](#7-what-the-first-crawl-does)
8. [The Status page](#8-the-status-page)
9. [Troubleshooting](#9-troubleshooting)

## 1. Before you start

You need:

- A **Plex server** that already has your libraries, running and reachable from the machine that will run Plexiac.
  It can be the same machine or another one on your network.
- A machine to run Plexiac on, with about **2 GB of free memory** and a few GB of disk. It can be the Plex machine.
- **Docker with Compose.**
  - **Linux:** install Docker Engine and the Compose plugin by following the instructions for your distribution on
    [docs.docker.com/engine/install](https://docs.docker.com/engine/install/). Check with:

    ```
    docker --version
    docker compose version
    ```

    Both must print a version. (If `docker` says "permission denied", put `sudo` in front of the commands in this
    guide, or add yourself to the `docker` group as the Docker instructions describe.)
  - **Windows:** install [Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/) and choose the
    **WSL 2** backend when it asks (it is the default). Start Docker Desktop and wait until it says it is running.
    Check in PowerShell with `docker --version` and `docker compose version`.
- **Your media reachable by Docker.** Plexiac reads video files directly (to cut pictures and clips), so the folder
  that holds them must be visible to Docker.
  - Linux: a normal folder, or a mounted drive or network share, such as `/srv/media`.
  - Windows: a drive letter such as `Z:\`. Docker Desktop can use any local drive. Mapped network drives work only
    if they are connected (and shown in File Explorer) before Docker Desktop starts.
- A **web browser** on the same machine for the first setup.

> **No login.** Plexiac has no password screen. It is meant for a home network you trust. Anyone who can open its
> address can search your subtitles and make pictures from your media. Never forward its port from your router.

## 2. Make the folders

You need two folders: one **for Plexiac's own data** (the index, the picture cache, your saved gallery), and one **for
the setup files** (`compose.yaml` and `.env`). Your media folder already exists.

The examples use `/srv/plexiac-data` and `/srv/plexiac` on Linux, and `C:\plexiac-data` and `C:\plexiac` on Windows.
Use other places if you like.

**Linux**

```
sudo mkdir -p /srv/plexiac-data /srv/plexiac
sudo chown 10001:10001 /srv/plexiac-data
sudo chown "$USER" /srv/plexiac
```

The `chown 10001:10001` line matters. Plexiac runs inside its box as an ordinary, non-administrator user whose number
is 10001, and it can only write to a data folder that user owns. Without that line the container stops at start-up,
keeps trying again, and each time the log says `Plexiac cannot use its data folder /data: it cannot be written to`.

If you have no `sudo`, this does the same with Docker alone (run it after the folders exist):

```
docker run --rm --user 0 -v /srv/plexiac-data:/data --entrypoint chown ghcr.io/wptk/plexiac:latest 10001:10001 /data
```

**Windows (PowerShell)**

```
mkdir C:\plexiac-data
mkdir C:\plexiac
```

Docker Desktop hands the folder to the container with the right permissions by itself, so no `chown` is needed. Keep
the data folder on a local drive such as `C:`, not on a network drive: the index database does not work reliably on
network shares.

Now put the two setup files in the setup folder. They are in the repository, in the files
[`compose.yaml`](../compose.yaml) and [`.env.example`](../.env.example).

**Linux**

```
cd /srv/plexiac
curl -fsSLO https://raw.githubusercontent.com/WPTK/Plexiac/main/compose.yaml
curl -fsSL https://raw.githubusercontent.com/WPTK/Plexiac/main/.env.example -o .env
```

**Windows (PowerShell)**

```
cd C:\plexiac
Invoke-WebRequest https://raw.githubusercontent.com/WPTK/Plexiac/main/compose.yaml -OutFile compose.yaml
Invoke-WebRequest https://raw.githubusercontent.com/WPTK/Plexiac/main/.env.example -OutFile .env
```

(Or open those two pages in your browser, copy the text into files with those names, and save them in the setup
folder. Make sure the second one is saved as `.env`, not `.env.txt`.)

## 3. Write the `.env` file

`.env` is a plain text file next to `compose.yaml`. It holds the settings that belong to *your* machine. Open it in
any text editor (Notepad is fine) and change the lines you need. Lines that start with `#` are notes and are ignored.

| Setting | What it is | Example | When you need it |
|---|---|---|---|
| `PLEXIAC_MEDIA` | The folder that holds your films and series, as this machine sees it. Plexiac only reads it. | Linux `/srv/media`<br>Windows `Z:/media` | Always. Use forward slashes (`/`) even on Windows. |
| `PLEXIAC_DATA` | The folder from step 2 where Plexiac keeps its index, picture cache and saved gallery. | Linux `/srv/plexiac-data`<br>Windows `C:/plexiac-data` | Always. |
| `PLEXIAC_VERSION` | Which release to run. `latest` is the newest. A full version such as `2026.12.20.0123456789ab` stays on that release until you change it. | `latest` | Optional. Pin a version if you want updates only when you choose (see the [maintenance sheet](maintenance.md)). |
| `PLEXIAC_PORT` | The port on this machine. | `7539` | Only if something else already uses 7539. |
| `TZ` | Your time zone, so quiet hours and times in the log match your clock. | `America/Chicago`, `Europe/Paris` | Recommended. The [list of names](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) is on Wikipedia. |
| `PLEXIAC_ALLOWED_HOSTS` | The web addresses (names, not numbers) people will type to reach Plexiac, separated by commas. | `plexiac.example` or `.tail.example` | Only when you reach Plexiac by a name through a front (step 6). See also troubleshooting problem 1. |
| `PLEXIAC_TRUSTED_PROXIES` | The address, or range of addresses, of the HTTPS front that sits in front of Plexiac. | `172.18.0.0/16` | Only with an HTTPS front on another machine or container (step 6). |
| `PLEXIAC_ROOT_PATH` | A sub-path the front serves Plexiac under. | `/plexiac` | Only if the front puts Plexiac at `https://example/plexiac/` instead of its own name. |

A finished `.env` for a Linux machine with an HTTPS front might read:

```
PLEXIAC_MEDIA=/srv/media
PLEXIAC_DATA=/srv/plexiac-data
PLEXIAC_VERSION=latest
PLEXIAC_PORT=7539
TZ=America/Chicago
PLEXIAC_ALLOWED_HOSTS=plexiac.example
PLEXIAC_TRUSTED_PROXIES=172.18.0.0/16
PLEXIAC_ROOT_PATH=
```

If you leave `PLEXIAC_MEDIA` or `PLEXIAC_DATA` out, Docker refuses to start and tells you which one is missing.

## 4. Start it

In the setup folder (the one with `compose.yaml` and `.env`):

```
docker compose up -d
```

The first run downloads the image (several hundred megabytes; about 1 GB on disk) and then starts it. `-d` means "in the background".

Check that it is healthy (this takes about ten seconds after it starts):

```
docker compose ps
```

The line for `plexiac` should say `Up` and, after a few seconds, `(healthy)`. If it says `Restarting` or never becomes
healthy, read [troubleshooting](#9-troubleshooting) problem 5.

Now open <http://127.0.0.1:7539> in a browser on that machine (or the port you chose). You land on the **Set up**
page. If you do, the install worked.

Two things about how the container is set up, for the curious. Your media folder is attached **read-only**, so
nothing Plexiac does can change or delete a file. And the container itself cannot write anywhere except your data
folder and a small scratch space in memory, which also means a bug cannot damage the rest of the machine.

## 5. First-run setup

The setup pages walk you through four steps. You can come back and change any of them later under **Settings**.

### Connect to Plex

Choose one of two ways.

- **Sign in with Plex (easiest).** Press **Sign in with Plex**. Plexiac shows a short code. Open
  [plex.tv/link](https://plex.tv/link) on any device, sign in to Plex there, and type the code. A couple of seconds
  later the page moves on by itself. Plexiac never sees your Plex password. This is the only time Plexiac contacts
  plex.tv.
- **Paste a token.** A token is a long code that lets an app talk to your server. If you would rather not use plex.tv,
  enter your server's address (for example `http://192.168.1.10:32400`) and the token. In Plex, open any item, choose
  **Get Info**, then **View XML**; the token is at the end of the address in the browser bar, after `X-Plex-Token=`.
  It is stored on your machine only.

If your Plex server runs **on the same machine as Docker**, use the address `http://host.docker.internal:32400`:
the compose file makes that name point at the machine from inside the container. (`127.0.0.1` would mean "inside the
Plexiac box", which is not where Plex is.)

### Choose the server

If your account has more than one server, choose the one with your media. Prefer an address marked as local over a
remote or relay one: it is faster and stays on your network.

### Choose libraries

Every video library is listed with a switch. Turn off any library that has no subtitles or that you do not want
searchable. Press **Refresh from Plex** to read the library list again.

### Test the files (the path test)

Plex stores file locations as *it* sees them, such as `/data/movies/Example Film (2020)/Example Film (2020).mkv`
or `Z:\Movies\Example Film (2020)\...`. Plexiac must find the same file under the folder you mounted at `/media`.
Press **Test the files**: Plexiac opens one video from each library, read-only, and says whether it could.

If every library says **All files can be opened**, press **Continue**. If one says **Some files cannot be opened**,
the two machines call the same folder by different names, and you tell Plexiac how they match with a **folder
mapping**: *Plex says the files are in* (the start of the path as Plex reports it) becomes *On this machine they are
in* (the matching start of the path inside the container, which always begins with `/media`).

Work it out with this rule: whatever you set as `PLEXIAC_MEDIA` appears inside the container as `/media`.

| Where Plex keeps the files | `PLEXIAC_MEDIA` in `.env` | Plex says the files are in | On this machine they are in |
|---|---|---|---|
| Linux, Plex and Plexiac on one machine: `/srv/media/Movies/...` | `/srv/media` | `/srv/media` | `/media` |
| Plex in its own container, which sees the same folder as `/data`: `/data/Movies/...` | `/srv/media` | `/data` | `/media` |
| Windows Plex, files on a drive: `Z:\Movies\...` | `Z:/` | `Z:\` | `/media` |
| Windows Plex, files in a subfolder: `Z:\Media\Movies\...` | `Z:/Media` | `Z:\Media` | `/media` |
| Plex on another machine, which sees a share as `/mnt/share/Movies/...`; this machine mounted it at `/srv/media` | `/srv/media` | `/mnt/share` | `/media` |

Press **Save and test again**. Repeat until every library passes. (If you must, **Continue without fixing this** lets
you move on; pictures and clips for those libraries will not work until the paths are fixed.)

### Start

The last page starts indexing. You can use search straight away; results appear as more titles are read.

## 6. Reaching it from a phone

Out of the box Plexiac answers only on the machine it runs on (the line `127.0.0.1:7539` in `compose.yaml`). To use it
from a phone you must do two separate things: **let other devices reach it**, and, for the best experience, **put
HTTPS in front of it**.

### Why HTTPS

Browsers only let a web page use the **Copy** and **Share** buttons for pictures when the page was loaded over HTTPS
(a connection with the padlock). Over plain `http://`, those two buttons quietly become **Save**: you can still save
the picture or press and hold it to share. Everything else works the same.

### Option A: open it to your home network (plain HTTP)

Fine for a trusted home network, and everything works except Copy and Share.

1. In `compose.yaml`, find the two `ports` lines. Put a `#` at the start of the line with `127.0.0.1` and remove the
   `#` from the line under it, so that it reads `- "${PLEXIAC_PORT:-7539}:7539"`.
2. Run `docker compose up -d` again. Docker recreates the container.
3. On the phone, open `http://<the machine's address>:7539`, for example `http://192.168.1.20:7539`. A machine name
   without dots, or ending in `.local`, `.lan` or `.home.arpa`, works too.
4. Make sure no firewall rule or router setting forwards port 7539 from the internet. On Windows, Docker Desktop may
   ask whether to allow access on private networks: allow private, not public.

### Option B: HTTPS through a front

Put a small program in front of Plexiac that handles HTTPS and passes requests along. Two common choices:

- **A private-network service with an HTTPS feature.** Some private-network (tailnet) products can publish a local port
  on a private HTTPS name with a real certificate, reachable only from your own devices. Point it at
  `http://127.0.0.1:7539`.
- **A reverse proxy** (Caddy, nginx, Traefik and similar) that you already run, with a certificate for a name you
  own, forwarding to `http://127.0.0.1:7539` (or to the container's name on a shared Docker network).

Whichever you use, tell Plexiac about it with the settings in `.env`, then run `docker compose up -d` again:

- `PLEXIAC_ALLOWED_HOSTS`: the name people will type, such as `plexiac.example`. Plexiac refuses names it does not
  know, to stop a malicious web page from pointing its own name at your machine. An exact name, or a leading dot for
  "this name and everything under it" (`.tail.example`).
- `PLEXIAC_TRUSTED_PROXIES`: the address the front connects *from*. If the front runs on the same machine and reaches
  Plexiac through the published `127.0.0.1` port, Docker presents it from the Docker network's gateway address
  rather than `127.0.0.1`; to find the address to list, open the Plexiac log (`docker compose logs --tail 20`) after
  one request and read the address at the start of the request line. Use a range if it can change, such as
  `172.16.0.0/12`. Only a peer in this list may say "the original request used HTTPS and this name".
- `PLEXIAC_ROOT_PATH`: only if the front serves Plexiac under a path such as `https://example/plexiac/`. Set it to
  `/plexiac`.

Check: open the HTTPS address on the phone. The **Settings** and the picture pages should work, and **Copy** and
**Share** now appear. If you see a page that begins "421", jump to troubleshooting problem 1.

## 7. What the first crawl does

The *crawl* is Plexiac reading the subtitles of every title in your enabled libraries. It happens in the background,
in order:

1. **Subtitles Plex already holds first.** Plex stores subtitle files that sit next to a video and tracks it has
   downloaded. Plexiac fetches these from Plex's own interface. This is the fast part, and you can search
   as soon as it starts. Most libraries are mostly searchable after this step.
2. **Subtitles inside the video files second.** Some subtitles are stored *inside* the video file itself. To get them,
   Plexiac has to read each such file once from start to finish with FFmpeg. That is slow and puts load on your disks
   and processor, so it runs one file or a few at a time and is polite: it slows down when someone starts watching in
   Plex, pauses when several people are, and pauses while Plex is converting a video for a device (a *transcode*).

How long it takes depends on the number of titles and how fast your disks and network are. As a rough guide, step 1
is quick and step 2 can take hours or days for a big library. The **Status** page shows a
speed ("titles a minute") so you can estimate it. You can use search the whole time.

Control it under **Settings, Indexing**:

- **Index in the background**: the main switch. Turn it off to stop all reading.
- **Read subtitles inside video files**: turn it off to do step 1 only.
- **Slow down when this many people are watching** and **Pause when this many people are watching**.
- **Quiet hours**: add periods (for example 18:00 to 23:30) when files inside videos are not read, so a film night is
  not disturbed. A period can cross midnight.

On the **Status** page, **Pause** stops reading until you press **Resume**, whatever the settings say.

Subtitles that are *pictures* (the kind DVDs and Blu-rays use) cannot be searched. They are counted and listed on the
Status page and are never read. See troubleshooting problem 4.

## 8. The Status page

Open **Status** from the menu. What you see:

- **Indexer.** What the crawl is doing now, in plain words: *Reading subtitles*, *Slowed down: someone is watching*,
  *Paused: someone is watching*, *Paused for a transcode*, *Quiet hours until 23:30*, *Paused by you*, *Switched off*,
  or *Idle* (everything that can be read has been). *Reading now* names the title. *Speed* is titles a minute.
- **Check of Plex.** Whether Plexiac is asking Plex about new and changed titles. **Sync now** starts a check
  immediately; otherwise it checks from time to time.
- **Library coverage.** For each library, how many titles are in each state:
  - **Indexed**: searchable now.
  - **Waiting to be read**: in the queue; the crawl has not reached them yet.
  - **No subtitles**: no subtitle track found. Add subtitles in Plex.
  - **Picture subtitles only**: the subtitles are images; they cannot be searched.
  - **Closed captions only**: only captions hidden in the video's picture data were found.
  - **Other language only**: only subtitles in a language other than the one you want.
  - **Could not be read**: something went wrong with these files; the list of problems below says what.
  The **Share** column is each state's part of the library.
- **Search** and **Pictures and clips**: *Ready*, or *Warming up* for a short while after start.
- **Picture cache**: how much of its size limit is used, and how many pictures are kept. **Clear cache** empties it
  (safe; pictures are cut again when needed).
- **Recent problems**: files that could not be read, and errors since start.

## 9. Troubleshooting

Each problem below lists what you see, why, and what to do. Commands run in the setup folder.

### 1. A page says "This address is not allowed" (error 421)

**Cause.** You reached Plexiac by a name it does not know. This protects you from a web page on the internet
that points its own name at your home address.

**Fix.** Add the name shown on that page (the one in the address bar, without `http://` and without the port) to
`PLEXIAC_ALLOWED_HOSTS` in `.env`, then `docker compose up -d`. Names that are always allowed: numeric addresses
(like `192.168.1.20`), `127.0.0.1`, names without dots, and names ending in `.local`, `.lan`, `.home.arpa` and
`.internal`. Do not set it to `*` unless a front in front of Plexiac already checks names.

### 2. Setup says "Some files cannot be opened" (the path test fails)

**Cause.** The path Plex reports for a file does not exist under `/media` in the container. Either the folder
mapping is missing or wrong, or `PLEXIAC_MEDIA` points at the wrong folder, or a drive is not connected.

**Fix.** Compare one real file. In Plex, note the folder it reports. Work out which start of that path corresponds to
the folder in `PLEXIAC_MEDIA` and enter both in the folder mapping (table in [step 5](#test-the-files-the-path-test)).
To see what the container sees:

```
docker compose exec plexiac ls /media
```

You should see your top-level media folders. If the list is empty, `PLEXIAC_MEDIA` is wrong or the drive was not
connected when Docker started. On Windows, check that the drive letter is shown in File Explorer, then restart
Docker Desktop and run `docker compose up -d` again.

### 3. Search finds nothing, or fewer titles than expected

**Cause.** The crawl has not reached them yet, or they have no usable subtitles.

**Fix.** Open **Status**. *Waiting to be read* means patience (see [step 7](#7-what-the-first-crawl-does)). *No
subtitles* means Plex has none for those titles: add subtitle files or let Plex download them, then press **Sync
now**. Also check that the library has its switch turned on under Settings, Libraries.

### 4. No results because the subtitles are images

**Cause.** DVD and Blu-ray subtitles are stored as pictures, not text. Pictures cannot be searched without text
recognition, which Plexiac does not do.

**Fix.** On **Status**, the state *Picture subtitles only* counts them. Add text subtitles for those titles (an `.srt`
file next to the video, or one downloaded through Plex), then **Sync now**.

### 5. The container is unhealthy, restarting, or will not start

**Cause.** Most often the data folder is not writable by the container, or a path in `.env` is wrong.

**Fix.** Read the log:

```
docker compose logs --tail 40
```

- `Plexiac cannot use its data folder /data: ...`: the rest of the line says why. Most often the folder is not owned
  by user 10001: on Linux run `sudo chown -R 10001:10001 /srv/plexiac-data` (use your folder), then
  `docker compose up -d`.
- `This data folder was last used by a newer version of Plexiac ...`: you went back to an older version after an
  update. See "Roll back" in the [maintenance sheet](maintenance.md).
- `Set PLEXIAC_MEDIA in .env ...`: the `.env` file is missing a required line, or is not next to `compose.yaml`.
- `port is already allocated` or `address already in use`: change `PLEXIAC_PORT` in `.env`.
- Nothing obvious: `docker compose ps` shows whether it is `healthy`; give it a minute after a big update.

### 6. The disk is full

**Cause.** The data folder grows with the index, the picture cache (limited by default
to 5000 MB), and your saved gallery (limited to 2000 MB by default). If the disk holding it is full, saving and new
pictures fail.

**Fix.** Free some space on that disk. Then, under **Settings, Media**, lower **Picture cache size**, and press
**Clear cache** on **Status**. Saved pictures are kept until you delete them from the gallery.

### 7. The picture cache keeps filling up (the cache cap)

**Cause.** This is normal. The cache keeps recent pictures and clips so repeats are instant. When it reaches its cap
(**Settings, Media, Picture cache size**, 5000 MB by default) it throws away the least recently used ones. It never
counts your saved gallery.

**Fix.** Nothing is needed. To use less disk, lower the cap (it applies after the next restart:
`docker compose restart`), or press **Clear cache**.

### 8. Pictures or clips do not work, or Copy and Share do nothing

**Cause (pictures).** The path test did not pass, or the machine is too busy (a picture request is refused with a
"busy" message when too many are running).
**Fix.** Redo [the path test](#test-the-files-the-path-test); wait a moment and try again.

**Cause (Copy and Share).** The page is on plain `http://`.
**Fix.** The buttons turn into **Save** on plain HTTP. For Copy and Share, use an HTTPS front
([step 6](#6-reaching-it-from-a-phone)).
