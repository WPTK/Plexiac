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
3. [Edit the compose file](#3-edit-the-compose-file)
4. [Start it](#4-start-it)
5. [First-run setup](#5-first-run-setup)
6. [Reaching it from a phone](#6-reaching-it-from-a-phone)
7. [What the first crawl does](#7-what-the-first-crawl-does)
8. [The Status page](#8-the-status-page)
9. [Troubleshooting](#9-troubleshooting)
10. [Share links (optional)](#10-share-links-optional)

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
the setup file** (`compose.yaml`). Your media folder already exists.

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

Now put the setup file in the setup folder. It is in the repository: [`compose.yaml`](../compose.yaml).

**Linux**

```
cd /srv/plexiac
curl -fsSLO https://raw.githubusercontent.com/WPTK/Plexiac/main/compose.yaml
```

**Windows (PowerShell)**

```
cd C:\plexiac
Invoke-WebRequest https://raw.githubusercontent.com/WPTK/Plexiac/main/compose.yaml -OutFile compose.yaml
```

(Or open that page in your browser, copy the text into a file named `compose.yaml`, and save it in the setup
folder.)

## 3. Edit the compose file

`compose.yaml` is the only file you edit. Open it in any text editor (Notepad is fine). Lines that start with `#` are
notes. Four lines are yours to change; every other setting is made in the app itself, under **Settings**, after it
starts.

| Line | What to put | Example |
|---|---|---|
| `image:` | `latest` is the newest release. To stay on one release until you choose to move, replace `latest` with a full version such as `2026.12.20.0123456789ab` (see the [maintenance sheet](maintenance.md)). | `ghcr.io/wptk/plexiac:latest` |
| `ports:` | The first `7539` is the port on this machine. Change it only if something else already uses 7539. Leave the `127.0.0.1:` part for now (step 6 covers opening it up). | `"127.0.0.1:7539:7539"` |
| the `/media` volume | The folder that holds your films and series, as this machine sees it, before the `:/media:ro`. Plexiac only reads it. Use forward slashes (`/`) even on Windows. | Linux `/srv/media:/media:ro`<br>Windows `Z:/media:/media:ro` |
| the `/data` volume | The folder from step 2 where Plexiac keeps its index, picture cache and saved gallery, before the `:/data`. | Linux `/srv/plexiac-data:/data`<br>Windows `C:/plexiac-data:/data` |

Nothing else is needed. If the media or data folder does not exist, Docker creates an empty one, so check the spelling.

### Hardware decoding (optional)

On a Linux machine with an Intel or AMD graphics chip, Plexiac can use it to decode video for stills and clips. It
takes work off the processor; do not expect pictures to appear much sooner. Nothing else changes: the filters and the
encoding stay on the processor, and a file the chip cannot read is decoded on the processor as before. AV1
files are always decoded on the processor. Docker Desktop
on Windows or macOS cannot pass the chip to the container, so leave this off there.

1. Check that the machine has it: `ls /dev/dri` lists a name such as `renderD128`.
2. Find the number of the group that may use it: `getent group render` prints a line such as `render:x:993:`.
3. In `compose.yaml`, remove the `#` in front of `devices:`, `group_add:` and the line under each, put your number in
   place of `993` (and your name from step 1 if it differs), and run `docker compose up -d`.

The Status page then says, under Details, what decodes video. To turn it off again, put the `#` back.

## 4. Start it

In the setup folder (the one with `compose.yaml`):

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

Work it out with this rule: the media folder you wrote on the `/media` line of `compose.yaml` appears inside the
container as `/media`.

| Where Plex keeps the files | Media folder in `compose.yaml` | Plex says the files are in | On this machine they are in |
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
   `#` from the line under it, so that it reads `- "7539:7539"`.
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

Whichever you use, tell Plexiac about it in the app. Open Plexiac by its own address (for example
`http://127.0.0.1:7539`), then go to **Settings, Web address**. There are three fields, and a save applies at once with
no restart:

- **Extra names**: the name people will type, such as `plexiac.example`. Plexiac refuses names it does not know, to
  stop a malicious web page from pointing its own name at your machine. Write an exact name, or a leading dot for
  "this name and everything under it" (`.example.org`). Several names are separated by commas. Numeric addresses,
  names without dots, and names ending in `.local`, `.lan`, `.home.arpa`, `.internal` or `.ts.net` (a Tailscale
  name) always work, so a Tailscale HTTPS address needs nothing here.
- **Proxy address**: the address the front connects *from*. If the front runs on the same machine and reaches
  Plexiac through the published `127.0.0.1` port, Docker presents it from the Docker network's gateway address
  rather than `127.0.0.1`; to find the address to list, open the Plexiac log (`docker compose logs --tail 20`) after
  one request and read the address at the start of the request line. Use a range if it can change, such as
  `172.16.0.0/12`. Only a peer in this list may say "the original request used HTTPS and this name".
- **Path**: only if the front serves Plexiac under a path such as `https://example/plexiac/`. Enter `/plexiac`.

A wrong entry cannot lock you out: the numeric address of the machine always opens the page, so you can fix it there.

Check: open the HTTPS address on the phone. The **Settings** and the picture pages should work, and **Copy** and
**Share** now appear. If you see a page that begins "421", jump to troubleshooting problem 1.

## 7. What the first crawl does

The *crawl* is Plexiac reading the subtitles of every title in your enabled libraries. It happens in the background, in order. A new install waits until you press **Start reading** in setup (or **Resume**
on the Status page), so nothing is read while you are still choosing libraries and folders. The order:

1. **Subtitles Plex already holds first.** Plex stores subtitle files that sit next to a video and tracks it has
   downloaded. Plexiac fetches these from Plex's own interface. This is the fast part, and you can search
   as soon as it starts. Most libraries are mostly searchable after this step.
2. **Subtitles inside the video files second.** Some subtitles are stored *inside* the video file itself. To get them,
   Plexiac has to read each such file once from start to finish with FFmpeg. That is slow and puts load on your disks
   and processor, so it runs one file or a few at a time and is polite: it slows down when people are watching in
   Plex, while Plex is converting a video for a device (a *transcode*), or when the machine is busy. It never stops.
   The first read of a file is bounded by how fast your storage can be read from start to finish, so a network share is
   slower than a local disk. For Matroska and transport-stream files Plexiac reads in large pieces to make the most of it.

How long it takes depends on the number of titles and how fast your disks and network are. As a rough guide, step 1
is quick and step 2 can take hours or days for a big library. The **Status** page shows a
speed ("titles a minute") so you can estimate it. You can use search the whole time.

Control it under **Settings, Reading subtitles**:

- **Reading subtitles**: Gentle, Normal or Fast. Reading never stops for playback or for a busy machine; it slows down
  while Plex is playing or the machine is busy, and speeds up again a little after. Gentle slows soonest, Fast last.

On the **Status** page, **Pause** stops reading until you press **Resume**, whatever the settings say.

Subtitles that are *pictures* (the kind DVDs and Blu-rays use) are not text, so they cannot be searched until they are
read. They are counted and listed on the Status page, and they are read only if you switch on *Picture subtitles* below.
See troubleshooting problem 4.

**Settings, Languages** chooses which subtitle languages are read; English alone to begin with. A title with several of
them is read in the first one in the list, English before the others, and one track per title is read. A title with none
of them is listed as *Other language only*, with the languages it has. The number beside a language is the titles seen
with it. Changing the choice starts a sync, which reads the titles it affects. Chinese and Japanese are searched
character by character. Thai is not offered. *Picture subtitles* and *Speech* below understand English only.

**Settings, More ways to read** has three switches for titles that have no usable subtitle track: *Picture subtitles*,
*Closed captions* and *Speech*. All three are off, and each says in one sentence what it costs: it is slow, it uses the
processor of this machine, and the text it makes can contain mistakes (speech is approximate). Nothing leaves the machine
and nothing is downloaded while Plexiac runs. When a switch is on, its titles are read one at a time and only after the
plain subtitles above are done. A title takes minutes to hours to read, and one title is read at a time: the plain
subtitles of titles added in the meantime are still read beside it. The number of titles waiting for each way is shown
next to its switch, and nowhere else: Status keeps counting a title in its own state until text exists. A switch is greyed
out, with the words "Not in this version yet.", for a way this version of Plexiac does not have.

**Picture subtitles** reads a DVD or Blu-ray subtitle track by drawing each subtitle picture and recognising its letters
with Tesseract, a program inside the image. It reads only a track that is tagged English, because only English is
installed; a title whose picture subtitles are in another language, or are not tagged, is left alone. It reads the whole
video file once to find the pictures, which on a network share is a full read of the file, and then spends a minute or
two of processor time on a film. Expect a few wrong letters, most often a capital I read as another mark, and more on
small or italic text. Titles in which it finds no text stay listed as *Picture subtitles only*.

**Closed captions** are read with the FFmpeg that is already in the image, by decoding the whole video, so a two-hour 1080p
recording takes roughly ten minutes. Pictures taller than 1080 lines are skipped with a reason. Only the first caption
service (CC1) is read: captions lag the speech by a second or more, are often in upper case, and if a file carries two
caption channels their words are mixed. The reader opens the file for reading only, through a link in a private
temporary folder that is removed when it ends.

**Speech** listens to the audio of titles that have no subtitle track at all, and only when that audio is English (a
title with another language, or with no audio, is left alone). It uses a small speech-to-text program and model that are
part of the image, runs on this machine, and sends nothing anywhere. It is slow: about 15 minutes of work for each hour
of speech on 2 processors, one title at a time, and it slows to one processor while someone is watching. It loses speech
that sits under loud music, and some words will be wrong, names most of all. Text it makes is marked as made from the
speech in the title's source and in the coverage list.

## 8. The Status page

Open **Status** from the menu. What you see:

- **Indexer.** What the crawl is doing now, in plain words: *Reading subtitles*, *Reading slowly while Plex is playing*,
  *Reading slowly while the machine is busy*, *Paused by you*, *Switched off*,
  or *Idle* (everything that can be read has been). *Reading now* names the title. *Speed* is titles a minute.
- **Check of Plex.** Whether Plexiac is asking Plex about new and changed titles. **Sync now** starts a check
  immediately; otherwise it checks every 6 hours, and again half an hour after a check that failed.
  A check it makes by itself never removes more than half of a library: Plex drops the titles of a drive that is offline.
- **Library coverage.** For each library, how many titles are in each state:
  - **Indexed**: searchable now.
  - **Waiting to be read**: in the queue; the crawl has not reached them yet.
  - **No subtitles**: no subtitle track found. Add subtitles in Plex.
  - **Picture subtitles only**: the subtitles are images; they cannot be searched.
  - **Closed captions only**: only captions hidden in the video's picture data were found. With *Closed captions* on in Settings they are read and the title becomes searchable.
  - **Other language only**: only subtitles in a language other than the one you want.
  - **Could not be read**: something went wrong with these files; the list of problems below says what.
  The **Share** column is each state's part of the library.
- **Search** and **Pictures and clips**: *Ready*, or *Warming up* for a short while after start.
- **Picture cache**: how much of its size limit is used, and how many pictures are kept. **Clear cache** empties it
  (safe; pictures are cut again when needed).
- **Decoding**: *Processor* on most machines. *Graphics card* when one was passed to the container
  ([hardware decoding](#hardware-decoding-optional)) and passed a test at start. *Because the graphics card did not
  work* means one was passed but the test failed, most often the group number; *failed and was switched off* means it failed on
  three pictures in a row, or once ran out of time, and is left alone until Plexiac restarts.
- **Dolby colour**: which path pictures and clips of Dolby Vision profile 5 files take. *Vulkan tone mapping* means
  the image has a software Vulkan device and the filter that handles these files runs. *Basic conversion, colours
  may be off* means it does not, so these pictures are made without tone mapping and are labelled approximate. This
  is decided once when Plexiac starts. The Vulkan path needs about 1 GB of memory at 2160p, so it runs mostly alone.
- **Recent problems**: files that could not be read, and errors since start. **Try again** reads those files once more;
  a title is also tried again by itself a week after its last attempt.

### Titles with no subtitles

Plexiac only reads subtitles; it never fetches or writes them, and it calls no outside site. To fill the gaps, save
the list and give it to a separate tool you run yourself (Bazarr is one well-known open-source example).

1. Open **Status**, then the line for the state you want (*No subtitles*, *Picture subtitles only*, *Closed captions
   only*, *Other language only* or *Could not be read*). Choose **Save list**. You get a spreadsheet file with one row
   per title: the video's path below your media folder, the name its subtitle file should have (for example
   `Films/Some Film (1999).en.srt`, with the code of your first chosen language), the show, the title, the season and the episode.
2. Use the list as the scope for that tool. It writes each subtitle file into the same folder as the video, under the
   name in the *sidecar* column. Plex reads a file named like the video, then `.en`, then `.srt`.
3. Ask Plex to scan the library, then choose **Sync now** on Status (or wait for the next check, at most 6 hours). Plexiac sees the new subtitle track and reads it.

The list is your own data. It is answered only on the addresses Plexiac is set up to answer on, and no share link reaches it. A file name can still name a title, so check a saved list before you pass it on.

## 9. Troubleshooting

Each problem below lists what you see, why, and what to do. Commands run in the setup folder.

### 1. A page says "This address is not allowed" (error 421)

**Cause.** You reached Plexiac by a name it does not know. This protects you from a web page on the internet
that points its own name at your home address.

**Fix.** Open Plexiac by its numeric address (like `http://192.168.1.20:7539` or `http://127.0.0.1:7539`), go to
**Settings, Web address**, and add the name shown on the refused page (the one in the address bar, without
`http://` and without the port) to **Extra names**. Save; it applies at once. Names that are always allowed: numeric
addresses, `127.0.0.1`, names without dots, and names ending in `.local`, `.lan`, `.home.arpa`, `.internal` and
`.ts.net`. Do not enter `*` unless a front in front of Plexiac already checks names.

### 2. Setup says "Some files cannot be opened" (the path test fails)

**Cause.** The path Plex reports for a file does not exist under `/media` in the container. Either the folder
mapping is missing or wrong, or the media line in `compose.yaml` points at the wrong folder, or a drive is not connected.

**Fix.** Compare one real file. In Plex, note the folder it reports. Work out which start of that path corresponds to
the media folder in `compose.yaml` and enter both in the folder mapping (table in [step 5](#test-the-files-the-path-test)).
To see what the container sees:

```
docker compose exec plexiac ls /media
```

You should see your top-level media folders. If the list is empty, the media folder in `compose.yaml` is wrong or the drive was not
connected when Docker started. On Windows, check that the drive letter is shown in File Explorer, then restart
Docker Desktop and run `docker compose up -d` again.

### 3. Search finds nothing, or fewer titles than expected

**Cause.** The crawl has not reached them yet, or they have no usable subtitles.

**Fix.** Open **Status**. *Waiting to be read* means patience (see [step 7](#7-what-the-first-crawl-does)). *No
subtitles* means Plex has none for those titles: add subtitle files or let Plex download them, then press **Sync
now**. Also check that the library has its switch turned on under Settings, Libraries.

### 4. No results because the subtitles are images

**Cause.** DVD and Blu-ray subtitles are stored as pictures, not text. Pictures cannot be searched until their letters
are recognised, which Plexiac does only for English tracks and only when you switch on *Picture subtitles* under
Settings, More ways to read.

**Fix.** On **Status**, the state *Picture subtitles only* counts them. Either switch on *Picture subtitles* (slow, and
a few words will be wrong), or add text subtitles for those titles (an `.srt` file next to the video, or one downloaded
through Plex), then **Sync now**.

### 5. The container is unhealthy, restarting, or will not start

**Cause.** Most often the data folder is not writable by the container, or a path in `compose.yaml` is wrong.

**Fix.** Read the log:

```
docker compose logs --tail 40
```

- `Plexiac cannot use its data folder /data: ...`: the rest of the line says why. Most often the folder is not owned
  by user 10001: on Linux run `sudo chown -R 10001:10001 /srv/plexiac-data` (use your folder), then
  `docker compose up -d`.
- `This data folder was last used by a newer version of Plexiac ...`: you went back to an older version after an
  update. See "Roll back" in the [maintenance sheet](maintenance.md).
- `port is already allocated` or `address already in use`: change the first `7539` on the `ports` line of `compose.yaml`.
- Nothing obvious: `docker compose ps` shows whether it is `healthy`; give it a minute after a big update.

### 6. The disk is full

**Cause.** The data folder grows with the index, the picture cache (limited by default
to 5000 MB), and everything you make, kept in Saved (limited to 5000 MB by default). When Saved reaches its limit, the oldest
pieces are removed to make room, where earlier releases refused a new piece instead. If the disk holding it is full, new
pictures fail.

**Fix.** Free some space on that disk. Then, under **Settings, Media**, lower **Picture cache size**, and press
**Clear cache** on **Status**. To keep more in Saved, raise its limit under **Settings, Storage**; to keep less, lower it there.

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

### 9. A caption in Chinese, Japanese or Korean shows boxes, or the editor says "No font draws"

**Cause.** Plexiac ships fonts for Latin, Cyrillic, Greek, Arabic, Hebrew and (as plain outlines) emoji. It does not
ship Chinese, Japanese or Korean fonts, because each one is 10 to 18 MB and the three differ.
**Fix.** Put a font file in a folder named `fonts` inside the data folder (next to `plexiac.db`). Any free font that
covers the script works, for example one of the Noto Sans CJK families. Rules:

- Only `.ttf`, `.otf` and `.ttc` files directly in `fonts` are used: no sub-folders, no links, at most 8 files, each
  at most 64 MB. A file that cannot be loaded is skipped, and the log says which one (`docker compose logs`).
- Fonts are tried in file-name order, after the built-in ones. The first font that has a character draws it.
- A font added, removed or renamed is picked up within a moment, with no restart. A font replaced under the same
  name is picked up after the next add or rename of any file in the folder, or a restart.
- Lines of Chinese, Japanese and Korean wrap between characters. There are no line-break rules for punctuation, so a
  closing bracket can start a line. Emoji are drawn as plain outlines in the caption colour, and a flag or family
  shows as its parts.

## 10. Share links (optional)

A share link gives someone a GIF or video from **Saved** without letting them near Plexiac. With nothing
set up there is no **Copy link** button, no outgoing request and no new way in. When it is set up, Plexiac still
serves nothing to the internet: pressing **Copy link** uploads that one file, over HTTPS, to a storage bucket you own,
and the link points at a separate Worker that can read the bucket and nothing else.

**What a link exposes.** One file, to anyone who has the address, until you remove the piece from Saved. Removing the
piece deletes the file from the bucket. The address is two random words and eight random characters, made without any
part of the piece, so one address says nothing about another. Anyone you give an address to can pass it on.

**What you need.** An S3-compatible bucket kept private, a Worker (or any host) that serves that bucket read-only on
its own name, and a key that can read and write that one bucket only. The repository ships the Worker as
`deploy/links-worker.js`; `deploy/README.md` walks through Cloudflare R2 and Workers: a private bucket, the Worker
bound to it with no public `workers.dev` address, its own domain, HTTPS only, a rate limit rule, and a key limited to
that bucket.

**Where Copy link appears.** On the page of a saved GIF or video, and in the editor once a GIF has been made (it is
kept in Saved when it is made). It sits where **Copy** has nothing it can do for that kind of file. A still picture keeps
**Copy**. The button is left out, not greyed, in a browser that cannot put text on the clipboard. The first press uploads
the file and says **Link copied**; pressing it again copies the same address and uploads nothing.

**When a link ends.** A link ends when its piece is removed from Saved, whichever way that happens: the Remove button,
the Remove step on the piece's page, or the automatic clean-up that removes the oldest pieces when Saved is full. Each
removal puts the file's name on a list in the same step, and Plexiac then deletes the file from the bucket in the
background. A bucket that does not answer never holds up the page; the name stays on the list until the delete works.
A removed piece's link stops working once its object has been deleted. That happens in the background, within moments,
when the bucket answers. A copy already fetched can still be served from a cache for up to about 5 minutes, and for
longer in a browser that already holds it. If the bucket cannot be reached, the link keeps working until it can.

**Keep backups private.** Plexiac keeps the secret key in its database in plain text, because it has to sign each
upload with it. A backup of the data folder therefore holds the key; keep those backups where only you can read them.

**Turn it on.** Open **Settings, Web address** and fill in the five boxes under **Links**: the bucket address and
name, the access key, the secret key and the public address. When all five are filled in, **Copy link** appears on a saved GIF or video. The secret key is write-only: Plexiac keeps it but never shows it
again (its label then reads "Secret key (stored)"), and leaving the box empty keeps the one it has. **Forget secret** removes it.

**Turn it off.** Empty the bucket address, or press **Forget secret**. Files already in the bucket stay there until their pieces are removed
from Saved (or you empty the bucket yourself); a removal made while links are off is remembered and finished once links
are set up again.
