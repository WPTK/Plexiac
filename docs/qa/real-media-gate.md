# The real-media gate

The unit tests and the container gate run on generated files. This gate runs against a live instance that holds a real
library, and checks that what the tests prove on generated files also holds on real ones. It reads and renders; it
changes nothing. A run takes a few minutes, mostly the clips.

It exists because two faults reached a first deployment that nothing had exercised on a real crawl: the search page said
"Still indexing" for ever after a finished crawl (it counted finished jobs as waiting), and a library that was switched
off was still read. The consistency checks below look for that kind of fault.

## The command

```
python scripts/run_real_media_gate.py http://127.0.0.1:PORT
```

Options: `--out DIR` (default `.local/real-media-gate/<UTC time>/`, which git ignores), `--sample N` (default 24),
`--seed N`, `--concurrency 1|2` (default 1), `--max-frames 40`, `--max-memes 6`, `--max-strips 4`, `--max-clips 6`,
`--failed-warn 25`, `--timeout 120`, `--container NAME`, `--with-titles`.

Exit code: 0 when no check failed, 1 when one did, 2 for a usage error or an instance that does not answer.

Run it against your own instance, not a shared one: it is a light load (one request at a time by default) but the
renders do real work.

## What it sends, and what it never sends

Every request goes through one function, `Client.request`, which refuses anything else (a test proves it).

- GET: `/healthz`, `/api/version`, `/api/status`, `/api/setup`, `/api/libraries`, `/api/coverage`, `/api/search`,
  `/api/items/{id}`, `/api/items/{id}/cues`, `/api/items/{id}/crop`, `/api/frame`, `/api/cache`, `/api/media/limits`, and the pages `/search`
  and `/status`.
- POST: `/api/meme`, `/api/strip`, `/api/clip`.

Never: settings, sync, crawler pause or resume, the saved gallery (reading, saving or deleting), the Plex connection,
library switches, cache clearing, path checks, and any PUT, PATCH or DELETE. Redirects are not followed and no proxy is
used.

Limits: at most 2 requests in flight (default 1). A `429` is not a failure: the gate waits for `Retry-After` (at most
30 s) and tries again, up to 5 times, and counts the waits. Total render work is capped: 40 frames, 6 memes, 4 strips
and 6 clips of 2 seconds by default. The frame phases run thumbnails first, then accurate stills, then previews, so a
cap cuts the last phase. Repeated requests for the cache check read cached files and do not count against the cap.

With `--container NAME` it also runs two read-only commands, `docker inspect NAME` and
`docker stats --no-stream --format '{{json .}}' NAME`, before and after the run. Without the flag it never runs docker.

## The checks

Each check is `pass`, `fail`, `warn`, `skip` (could not run, with the reason) or `na` (cannot apply to this instance,
with the reason). Only `fail` fails the gate. A budget with nothing to measure is `na`, never a pass.

1. **Up.** `instance_up`, `version_reported`, `setup_done` (setup step is `done`).
2. **Consistency.**
   - `indexing_notice_matches_status` (runs after the search stage, because it needs a word that returned hits). The
     app adds "Still indexing" and "N of M are searchable so far" only to a search that has a query, so the gate reads
     `/search?q=<that word>`, never plain `/search`. Waiting is pending plus running over all lanes of `/api/status`,
     the same definition the page uses (`WAITING` in `crawler/worker.py`). The notice must be present if and only if
     waiting is above zero, and the page's M - N must equal waiting. Status is read before and after the page. While
     the crawler is idle, paused or stopped the two readings must agree (the gate retries, then warns) and M - N must
     equal waiting exactly; while it is running, M - N may be anything between the two readings. When no search found a
     hit, plain `/search` is read instead and the "building" state is checked: nothing indexed and jobs waiting shows
     "Still indexing" with "N of M items are ready", where M - N is waiting; otherwise the check is `skip`. `na` when the
     instance has no crawl jobs at all. The fault it was written for: finished jobs counted as waiting, so "4 of 8 are
     searchable so far" stayed on the page after the crawl ended.
   - `disabled_libraries_stay_out`: for every library `/api/libraries` reports as not enabled, no item of it appears in
     any search result of this run. Each result item's library is read from `/api/items/{id}`; every result item is
     looked up, in batches of 20, within a 60 second limit. Items not looked up by then make the check `warn` with the
     number left unchecked, and the scorecard's verdict then reads PASS WITH WARNINGS (`warned` lists the checks). A
     leak is a `fail` whatever else is unchecked. `na` when every library is on. The gate does not compare lane counts
     with item totals: `/api/status` counts only jobs of switched-on libraries and there is at most one job per item,
     so that ceiling could not fail. That a switched-off library is never read by the crawler is covered by the
     repository's own test `test_a_library_switched_off_is_never_read_even_with_jobs_waiting` in
     `tests/test_crawler_worker.py`; the HTTP API has no per-library job figures to check it from outside.
   - `library_totals_match_coverage`: item totals of the enabled libraries agree between `/api/libraries` and
     `/api/coverage`.
   - `lane_counts_not_negative`.
   - `failed_jobs_listed`: failed jobs per lane are listed; more than `--failed-warn` in total is a warning, not a failure.
   - `libraries_path_ok`: every enabled library has `path_ok` true.
3. **Search.** About 25 queries: browse, common words, two-word and three-word phrases, quoted phrases, punctuation,
   a hostile string, a 1700 character input, a nonsense word, and a deliberate typo (a word found in two or more items,
   one letter doubled). Plus up to twelve passes (up to four values each of resolution, HDR and subtitle source, taken from the facets of the richest word) filtered by those values, to reach rarer items.
   `search_answers_documented_shape` (200 and the documented keys, with the server's `timings_ms.total` recorded next
   to the wall time), `search_nonsense_has_no_hits`, `search_typo_is_corrected` (`skip` when no word is found in two
   items, because the speller only knows such words).
4. **Sample.** Up to `--sample` items taken from the search hits, seeded, spread over library, kind, resolution, HDR,
   subtitle source and state. Container, video codec, height and interlaced are used too if the item API ever exposes
   them; today it does not, and the scorecard says so. The strata found, and the expected ones not found (a resolution
   or HDR kind the library has no hit for), are printed in the scorecard. Resolution labels are grouped into classes: "4K"
   and "2160p", "1080p" and "1080", "720p" and "720", "SD", "480p" and "480" are the same class (the app writes "4K",
   "1080p", "720p", "480p" or "SD"; see `plex/client.py`), and the 2160p budgets apply to the 4K class.
5. **Frames.** For each sampled item at the hit's own time: a 240 px thumbnail (`h=240&accurate=false`), an accurate
   still, and a preview (`accurate=false`). Each must be 200, an image by its magic bytes, complete (the format's end
   marker is there), with width and height read from the header, and not blank when Pillow is importable (otherwise
   `blank_picture_check` is `skip`). When the picture at a title's first spoken line is a decodable black frame, the gate tries the title's next spoken lines
   (up to four lines in all, each one counted against the frame cap) and uses the first that is not black for the other pictures. A picture that
   cannot be decoded, or is one flat colour that is not black, is never retried. Lines that fall on the same moment once cut to the file's length are tried once. A title whose every tried line is black still fails, and the
   record says how many were tried; when the frame cap stopped the retries, the title is reported as `not retried: frame cap` and does not fail. `blank_picture_check` then reads `warn` and says how many first pictures were left unchecked: it never says "none is blank" for pictures it did not look at. A second identical request must not be slower than the larger of twice the first and one second (a busy instance
   may slow a cached answer a little; a repeat that renders again is far slower), return the same bytes and ETag, and say so if the response carries a cache header. The app sends no cache-hit header on the frame route (only `ETag` and `Cache-Control`), so the gate cannot read a hit directly: with the one second floor, a fast first answer can no longer show a re-render by time alone, and the same bytes and ETag are the evidence that remains. A `x-plexiac-cache` or `x-cache` header, if one ever appears, is read and a miss fails. A thumbnail or preview does not wait for black-bar detection, so before each one the gate reads `/api/items/{id}/crop`. Only when the crop was not known yet and is `cropped` by the time of the repeat may the repeat differ, and then only under a new ETag. The new picture gets the same checks as the first one and must have the shape of the crop (within 2 percent; a standard anamorphic pixel shape is allowed for SD and 1440 wide sources); a third request must then repeat the second under the same rules. Reading the crop opens the file, so its time is part of the first picture's time. The scorecard also records the crawler's state and items per minute (`/api/status`) at the start and the end of the run.
6. **Renders.** A meme, a 2-panel strip, and a 2-second clip in GIF, WebP and MP4 for a lower-resolution item and, if
   the sample has one, a 2160p item. The container's magic bytes must match the format, the file must be complete and
   its size plausible (1 KB to 64 MB).
7. **Responses.** Any 5xx fails (`no_5xx`). Any 4xx fails (`no_unexplained_4xx`) unless the error text names a cause
   the gate recognises for that item: the file is missing, the title has no video, or the title no longer
   exists. Those are listed in the scorecard under `legit_4xx`.
8. **Container** (`--container`). `container_stable` fails on a restart, an out-of-memory kill or a health state other
   than healthy.

## The budgets

They live in one table, `BUDGETS`, at the top of `scripts/gate/real_media.py`. Every budget means "the measured value
must be at most the limit". All values are generous first guesses, **to be calibrated on the first real run**.

| Budget | Limit |
|---|---|
| First picture taken from a title, slowest | 20 s |
| Thumbnail after a title's first picture (a warm one), p95 | 5 s |
| Accurate still, p95 | 8 s |
| Accurate still from a 2160p source, slowest | 15 s |
| 2 s clip from a source of 1080p or less, slowest | 20 s |
| 2 s clip from a 2160p source, slowest | 60 s |
| Search, server's own total time, p95, leaving out the first query | 500 ms |
| Responses with a 5xx status | 0 |

The first picture of a title (its first look at the file, which may mean a disk waking) is timed on its own against
`first_picture_max`, so one slow first look no longer fails the thumbnail or still p95. Only a first picture that
answered 200 counts: a failed request is already reported by its status. That budget is new and its 20 s limit is a
first guess, to be calibrated on the first real run: the owner decides whether to keep it. The thumbnail p95 covers
warm thumbnails: once a title's first picture is good, the gate takes one more thumbnail of that title at another moment
and times it (a thumbnail taken for a retry counts too). Those extra requests count against the frame cap, and they do not take it all: neither a warm thumbnail nor a retry of a black first picture may use the last frames, which are reserved for one still of a 2160p title (when the sample holds one) and one preview. A retry the reserve refuses is reported as `not retried: frame cap`. Before the first request the gate plans which
titles get one: the first 8 of the sample, in the sample's order (never the order the answers arrive in), and only as many as
the cap leaves room for after every first thumbnail, one still for a 2160p title (when the sample holds one) and one preview.
The accurate stills then start with the 2160p titles and leave one frame for the previews. What the default run
(cap 40, sample 24) covers: 24 first thumbnails, 8 warm thumbnails, the 2160p still and 6 more stills, and 1 preview. A smaller
cap gives up warm thumbnails first. When no warm thumbnail could run (the cap left no room, or no title gave a good
first picture) `thumb_p95` reads `na`, which is not a pass, and the `warm_thumbnails` check reads `skip` with the reason; when
some were asked and none answered 200 that check fails.

Calibration: after the first real run, set each limit to about twice the slowest value in `scorecard.json`
(`measurements`), and say so in the pull request. Tighten freely; never loosen without telling the owner. With
`--concurrency 2` the timings include waiting for the other request, so calibrate at the default.

## Reading the scorecard

`scorecard.md` is one screen: the verdict, the check counts, every failed or warned check with its evidence, the checks
that were not applicable, the budget table, the slowest five of each kind (by item id), and the strata covered.
`scorecard.json` holds everything: each check, each search (status, wall time, server time, shape problems), the
sample with item ids and technical facts, every frame and render with its size, format, dimensions and time, the
budget rows, request counts and 429 waits, the render caps used and left out, and the docker readings.

Titles of films and shows are private. They are in neither file, and never on stdout, unless you pass `--with-titles`.
Items are named by id. Search query texts derived from your library (the typo) are recorded by label only.

A failed check names what to look at. A `legit_4xx` list that is long means files are missing from disk; that is a
library problem, not a gate problem, but look at it. A blank-picture failure on a dark scene is possible: open that
item at that time before calling it a bug (the item id and time are in `scorecard.json`).

## When to run it

It belongs in the release gate after any change to the media pipeline or the crawler (frames, probing, clips, caching,
subtitle ingest, job counting, library switches), and after an image or FFmpeg upgrade. Run it once on the commit being
tagged, not on every push. The repository's own test for the gate (`tests/test_real_media_gate.py`) runs it against a
scripted fake and against the demo app; that proves the gate works, not that your library is healthy.
