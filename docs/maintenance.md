# Maintenance cheat sheet

Everyday jobs, each with the exact commands. Run them in the folder that holds your `compose.yaml` (the
"setup folder"). On Windows, use PowerShell. The examples use the data folder `/srv/plexiac-data` on Linux and
`C:\plexiac-data` on Windows; use yours (it is the `/data` volume line in `compose.yaml`).

First time here? Start with the [install guide](install.md).

## What is in the data folder

| Item | What it holds | Can it be rebuilt? |
|---|---|---|
| `plexiac.db` (and `plexiac.db-wal`, `plexiac.db-shm`) | The search index, your Plex connection (including its token), what you chose in Settings and Options, the list of what is in Saved | The search index part is rebuilt by reading Plex and your subtitles again (hours to days for a big library). **The rest cannot be rebuilt.** |
| `saved/` | Everything you made, kept in Saved | **No.** |
| `cache/` | Pictures and clips made on demand, kept so repeats are instant | Yes, cut again whenever needed. Safe to delete. |
| `fonts/` | Font files you added for captions in other scripts (see [install guide, problem 9](install.md#9-a-caption-in-chinese-japanese-or-korean-shows-boxes-or-the-editor-says-no-font-draws)) | **No**, keep your own copies. Optional folder; make it yourself. |
| `tmp/` | Scratch space for a picture being made | Yes. Emptied by Plexiac. |

So a backup needs `plexiac.db*` and `saved/`. The simplest safe backup is the whole folder.

## Update to a new version

With `latest` on the `image:` line of `compose.yaml`:

```
docker compose pull
docker compose up -d
```

`pull` downloads the newest image; `up -d` replaces the running container with it. Your data folder is untouched.
Check it came back: `docker compose ps` shows `(healthy)`, and the footer of any page shows the new version.

Back up first (below) before an update you cannot afford to lose; a new version may change the database in a way an
older version cannot read. The update that adds the three optional ways to read titles (picture subtitles, closed
captions and speech, under **Settings, More ways to read**) is one of those: on its first start it makes two tables of
the database again, which takes a moment even on a big library, and it keeps every title, setting and saved picture as
it was.

To stay on a version until you choose to move, put the full version on the `image:` line in place of `latest`, for
example `image: ghcr.io/wptk/plexiac:2026.12.20.0123456789ab`. The list of versions, with what changed in each, is on the project's
[releases page](https://github.com/WPTK/Plexiac/releases). To move, change the tag on that line and run the same two commands.

## Roll back

1. Stop it: `docker compose stop`
2. Edit `compose.yaml`: put the version that worked before on the `image:` line (the releases page lists them).
3. Start it: `docker compose up -d`

If the update changed the database, the old version refuses to start: `docker compose logs --tail 5` shows
`This data folder was last used by a newer version of Plexiac ...`, and your data stays as it was. Stop it
again, and either go back to the newer version or restore the backup you took before the update (see "Back up and
restore"). After the update that adds the three optional readers and counts thumbnails toward the saved limit the database
is version 5, so going back to an older version means restoring the backup taken before that update; the older version will not open the new database, and
nothing in the new one can be undone in place.

## Back up and restore

Stop Plexiac first, so the database is not being written while you copy it. A copy of `plexiac.db` alone, taken while Plexiac runs, can be torn: the newest writes sit in the `-wal` file next to it. Copy the whole folder with Plexiac stopped, or take a volume snapshot, which captures all the files at one instant. The commands below run a tiny helper
container to do the copying, so they work the same on Linux and Windows and need no administrator rights. They
write `plexiac-data.tar.gz` into the folder you name after `-v ...:/backup`.

**Linux: back up**

```
docker compose stop
docker run --rm --user 0 -v /srv/plexiac-data:/data:ro -v /srv/backups:/backup --entrypoint tar ghcr.io/wptk/plexiac:latest -czf /backup/plexiac-data.tar.gz -C /data .
docker compose start
```

(`/srv/backups` must exist. If you pinned a version on the `image:` line, use that version instead of `latest`.)

**Windows (PowerShell): back up**

```
docker compose stop
docker run --rm --user 0 -v C:/plexiac-data:/data:ro -v C:/backups:/backup --entrypoint tar ghcr.io/wptk/plexiac:latest -czf /backup/plexiac-data.tar.gz -C /data .
docker compose start
```

**Restore** into an empty data folder (new machine, or after clearing the old one):

```
docker compose stop
docker run --rm --user 0 -v /srv/plexiac-data:/data -v /srv/backups:/backup:ro --entrypoint tar ghcr.io/wptk/plexiac:latest -xzpf /backup/plexiac-data.tar.gz -C /data
docker compose start
```

On Windows replace the two folders with `C:/plexiac-data` and `C:/backups`. The `p` in `-xzpf` keeps the file
owners right, so no `chown` is needed afterwards.

The backup contains your Plex token. Treat the file like a password.

## Move to another machine

1. On the old machine, back up as above and copy `plexiac-data.tar.gz` to the new machine.
2. On the new machine, follow the [install guide](install.md) up to and including editing `compose.yaml` (step 3), but do
   not start Plexiac yet.
3. Restore the backup into the new data folder (above).
4. Start it with `docker compose up -d`.
5. Open it and go to **Settings, Files**: if your media sits at a different path on the new machine, fix the folder
   mapping and press **Test the files**. If the Plex server has moved, change it under **Settings, Plex**.

## Clear the cache

Easiest: open **Status** and press **Clear cache**. Nothing breaks; pictures are cut again when asked for.

From the command line, with Plexiac stopped:

```
docker compose stop
docker run --rm --user 0 -v /srv/plexiac-data:/data --entrypoint sh ghcr.io/wptk/plexiac:latest -c "rm -rf /data/cache/*"
docker compose start
```

(Windows: `-v C:/plexiac-data:/data`.) This never touches `saved/`.

## Rebuild the index

You rarely need this. Plexiac asks Plex for new and changed titles every 6 hours and reads only those. To have it look
now, press **Sync libraries** on the **Status** page.

If search itself seems broken, rebuild the index. This throws away everything Plexiac read from subtitles and reads
every title again. Everything in Settings, Saved and Options stays, and so do your Plex sign-in, each title's timing
nudge and each library's on/off switch. Search finds nothing until reading catches up, which takes hours on a big
library. **Status** has a **Read all again** button for it, or from the command line:

```
docker compose exec plexiac plexiac rebuild-index --yes
```

A title that one of the optional readers made text for goes back to that reader, and waits there until its switch is on.
A title a reader found nothing in is not read again, because it would give the same answer after hours of work.

Without `--yes` the command only says what it would do. It runs while Plexiac is up or down, and in small steps, so
search and reading carry on meanwhile. If it is stopped half way, run it again and it finishes. It does not write
`saved/` or any file in the media folder. It needs some free space in the data folder for the write-ahead log.

Starting completely over is a different thing: it also forgets your Plex connection, your settings and the list of
saved pictures (the saved files stay in `saved/` but are no longer listed). Only do that when the database file
itself is damaged. Rename the old files rather than deleting them, so you can put them back:

```
docker compose stop
sudo mv /srv/plexiac-data/plexiac.db /srv/plexiac-data/plexiac.db.old
sudo mv /srv/plexiac-data/plexiac.db-wal /srv/plexiac-data/plexiac.db-wal.old
sudo mv /srv/plexiac-data/plexiac.db-shm /srv/plexiac-data/plexiac.db-shm.old
docker compose start
```

(`sudo` is needed because the data folder belongs to the container's user. `-wal` and `-shm` may not exist; skip a
line that says "No such file".) Then go through the setup pages again.
On Windows, rename those files in File Explorer with Plexiac stopped.

## Read the logs

```
docker compose logs --tail 100
```

Add `-f` to follow it live (press Ctrl+C to stop following; Plexiac keeps running). Each line is a web request or a
message from the indexer. To save the log to a file for a bug report: `docker compose logs --tail 500 > plexiac.log`.
Before sharing it, remove anything you consider private: lines show the addresses of devices on your network.

## Change the port

1. Edit `compose.yaml`: on the `ports` line, change the first `7539` to the new number, for example
   `"127.0.0.1:7600:7539"`. The second number stays.
2. Run `docker compose up -d`.
3. Use the new number in the address (`http://127.0.0.1:7600`), and update the front's target if you have one.

## Reset the Plex connection

In Plexiac: **Settings, Plex, Disconnect**. This forgets the token and the chosen server, and sends you back to the
sign-in page. Your index, settings and saved pictures stay. Then sign in again (or paste a new token).

If you only changed your Plex password, nothing is needed. If you revoked Plexiac's access on your Plex account page,
disconnect and sign in again.

## Remove everything

This deletes Plexiac, its image and, last, all of its data. The media is never touched.

```
docker compose down
docker image rm ghcr.io/wptk/plexiac:latest
```

(If you pinned a version, use it instead of `latest`; `docker image ls ghcr.io/wptk/plexiac` lists what is there.)
Then delete the setup folder and, if you really want your saved pictures and index gone too, the data folder:

- Linux: `sudo rm -r /srv/plexiac /srv/plexiac-data`
- Windows: delete `C:\plexiac` and `C:\plexiac-data` in File Explorer.

Take a backup of the data folder first if you might change your mind.
