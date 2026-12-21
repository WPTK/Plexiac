# Plexiac project state

Last updated: 2026-12-21. **Five milestones are merged, seven versions are released, and the deployment runs the
latest one.** M1 (index and search), M2 (media pipeline), M3 (web interface, memory-weighted FFmpeg admission, the
2 GB container gate), M4 (compose file, release workflow, install guide) and M5 (the rebuilt interface, three reading
speeds, settings in the app) are on `main`. Releases since M5: `2026.12.21.ad42335329ec` (the rebuilt interface),
`2026.12.21.8658a5ae8b43` (the caption box and buttons stay with the picture on a phone), `2026.12.21.ede0de276c46`
(optional share links, issue #88) and `2026.12.21.0135ec44d2ba` (the reach sweep, issue #103: 17 controls a person
could not reach, and a test layer that checks reach by finger instead of by an automated click). Next: the rest of the
QA hardening plan (milestone "QA Hardening", issues #72 to #77 and #106), and the questions the sweep left for the
owner (#104, #105). Host-specific facts and raw benchmark data stay in the untracked `.local/` folder.

## Decisions

| Area | Decision | Status |
|---|---|---|
| Host | The machine that runs Plex and holds the media, in Docker, image built by GitHub Actions | Owner approved |
| Licence | MIT | Owner approved |
| Repo | `WPTK/Plexiac`, public | Owner approved |
| "Play in Plex" | Removed. Scene and result views show title, season, episode and timestamp only | Owner decision |
| Restart policy | `restart: always` | Owner decision |
| HTTPS | Added at deploy time through the owner's private-network proxy, so copy-image and share work | Owner decision |
| Missing subtitles | Coverage report in v1; a subtitle downloader companion is a post-v1 issue | Owner decision |
| Libraries | All video libraries on, each with a toggle; a library with no subtitles can be switched off | Owner decision |
| Language | Python, one process, one container | Bake-off |
| Search engine | SQLite FTS5 inside the app, behind one search interface. Documented fallback: Tantivy (embedded) | Bake-off, owner approved |
| Index shape | **One document per episode or film (whole transcript)**, not one per subtitle line | Bake-off |
| Facets | Item metadata in memory; counts computed from the list of matching items | Measured: 4-6 ms |
| Typo tolerance | Correct words against the index's own vocabulary, then search the corrected phrase | Measured: 40 of 40 |
| Crawl throttling | Three reading speeds; slows down during Plex playback or when the machine is busy, never pauses by itself | Owner decision |
| Subtitles | Sidecar and Plex-downloaded tracks through the Plex API; embedded text tracks read with FFmpeg in a throttled background pass; bitmap tracks skipped and reported | Verified against the live API |
| Frames | FFmpeg, CPU only. Fast input seek, with hybrid seek (coarse seek before the input, exact seek after it) for interlaced and MPEG-2 sources where input seek alone lands on the wrong frame | M2 |
| Colour | Tone mapping for HDR10 and HLG. Dolby Vision profile 5 gets a best-effort conversion with a plain fallback and a label, never a failed render | M2 |
| FFmpeg safety | One runner starts every FFmpeg and ffprobe process. Jobs are admitted by estimated memory against a 1.1 GB budget (and at most three at once), wait in a bounded queue, and a full queue answers "busy". Every input is limited to local files and pipes and to a list of single-file container formats. The browser cancels stale requests and the server stops the matching process | M2 / M3 |
| Black bars | Detected from eight single keyframes, one vote per distinct frame, stored per file version. Small pictures (thumbnails) never wait for detection: they use the stored answer or none, and detection runs in the background | M2 / M3 |
| Stop and start | A stop cancels FFmpeg work at once, answers waiting requests 503 with `Retry-After` and exits 0. A data folder that cannot be used ends start-up with one sentence and exit code 78 | M3 |
| GIF | Two passes with the palette written to a temporary file. No single-pass `split` filter, which buffers frames in memory and can spike past the 2 GB limit | M2 |
| Cache | Bounded least-recently-used cache on disk for frames and renders; saved history sits outside the cap | M2 |
| Captions | One text renderer for stills, strips and clip overlays, so all outputs look the same | M2 |
| Clips | MP4 and animated WebP first, GIF last. Size presets with a check-and-retry loop | M2 |
| Frontend | Server-rendered HTML, htmx (pinned, vendored), a few small ES modules, no build step, no web fonts | M3 |
| Look | Plain standard media-library look, no signature styling. Mode follows the device with an override. Many colour themes to choose from (24 or more, each light and dark, contrast-tested) and three result layouts: rows, cards, panels | Owner decision, from mockups |
| Sharing | Plain HTTP on the LAN with honest fallbacks (save, long-press, drag out, copy link); full copy and share over HTTPS | M3 |
| Attribution | Four layers: local tool settings with empty attribution, the written rule (public in `CONTRIBUTING.md`, plus a local rules file), commits under the local git identity only, and a CI check on files, commits and pull request text | In place |
| Development runs | The unfinished app may run as a plain process on the Plex host, loopback only, media read-only, for timings and screenshots | Owner approved |
| Screenshots | Real-library screenshots stay private; public pull requests and docs use public-domain demo media | Owner decision |
| Versioning | HashVer, `YYYY.MM.DD.<12 hex>`, commit date in UTC | Approved at Gate 1 |
| Release 2026-12-20 | The interface was rebuilt (issue 81). Reading has three speeds and never pauses by itself (issue 86). There is no `.env` file; settings live in the app (issue 87). A made GIF can be saved as MP4, "Video with sound" | 2026-12-20 |
| Share links | Optional and off by default (issue 88). The one feature that sends a file to an outside service: the owner's own bucket, only the piece Copy link is pressed on, under a random name. A separate Worker serves the bucket; the app serves nothing public and gains no public route. Threat model row T19 | Owner decision, 2026-12-20 |

## Search bake-off (2026-12-19)

**Corpus.** Built from a real library: about 27,000 episodes and films and about 17 million subtitle lines.
Part is real subtitle text; the rest is real transcripts copied onto the remaining items so size and facet
spread match a full library. Every engine ran the same 320 queries (common words, common phrases, sampled phrases, phrases
crossing 2-3 lines, typos, search-as-you-type, and filtered versions), each returning counts for 14 facets.
Answers were checked against a brute-force scan.

**Layouts.** "Per line": one document per subtitle line plus overlapping 4-line windows (about 26 million
documents). "Per item": one document per episode or film (about 27,000 documents).

### Full scale, warm, milliseconds (median per query class)

| Engine, layout | Common word | Common phrase | Sampled phrase | Typo | Worst query | Disk | Build | RAM search / index |
|---|---|---|---|---|---|---|---|---|
| SQLite FTS5, per line | 259 | 117 | 24 | 27 | 1,602 | 1,960 MB | 443 s | 951 / 242 MB |
| Tantivy, per line | 53 | 53 | 8 | 19 | 281 | 873 MB | 292 s | 477 / 643 MB |
| **SQLite FTS5, per item** | **26** | **47** | **8** | **16** | **76** | **500 MB** | **96 s** | **419 / 238 MB** |
| Tantivy, per item | 38 | 34 | 6 | 14 | 79 | 179 MB | 36 s | 288 / 410 MB |
| Typesense, per item | 58-197 | 124-159 | 20-45 | 30-113 | 1,542-2,934 | 1,043 MB | 63 s | 571 / 627 MB |

RAM includes about 165 MB of test harness. Exact and prefix recall was 1.0 in every row. Typesense ran on a
second, slower machine, so its row is not directly comparable. The two per-item
rows for SQLite and Tantivy were re-measured on a quiet machine; with the file cache emptied and a fresh
process, their slowest first query was 71 ms (SQLite) and 107 ms (Tantivy).

### Samples only (2,000 items, 7% of the library)

- **Meilisearch:** fast (3-11 ms), but a quoted phrase is not an exact run, so 3-word quotes return wrong
  episodes (precision 0.03-0.07 per item). Typos under 5 letters are not corrected (37 of 40). About 2 GB of
  RAM to index.
- **PostgreSQL full-text:** per item layout loses matches in long films (at most 256 positions per word,
  positions clamped at 16,383). Per line layout works (10-80 ms) but projects to about 12 GB of disk.

**Not measured:** ParadeDB, Manticore (runs cancelled when the benchmark overran; both need a second
container) and Bleve.

### Language

The same Tantivy index queried from Rust with no Python: a common word takes 0.4 ms against 21 ms through the
Python bindings. Python therefore costs about 20-25 ms on the heaviest queries, which is not perceptible.

### Verdict

1. **Layout matters more than engine.** One document per episode makes every embedded engine fast, makes
   cross-line phrases work with no extra machinery, and shrinks the index 4-5 times. The per-line design
   proposed at Gate 1 would have taken 0.3-1.6 s on common words.
2. **SQLite FTS5, per item, in the Python process:** 7-47 ms, 76 ms worst case, no second container, index
   and app state in one transactional file.
3. **Tantivy is the runner-up:** the same speed within noise and a third of the size, but a second data
   store to keep in step. The search code sits behind one interface so it can be swapped in.
4. **Server engines lose here:** a second container, more memory, and the two sampled ones do not match quotes
   exactly.

One container, well under 2 GB: no further sign-off needed under the owner's checkpoint rule.

**Caveats.** Rows other than the two re-measured ones were timed while other benchmark work ran on the same
machine. The per-item layout knows
how many episodes match, not how many lines. Result ranking is M1 work.

## M1 search design (owner requirements, 2026-12-19)

1. **Cue locator.** The index answers "which items match". A second stage resolves each item on the visible
   page to exact cues and timestamps by scanning that item's stored transcript. An item with several
   occurrences shows its best match and an expandable "+N more in this episode" list, so later scenes are
   not hidden. The locator is benchmarked on its own and its time is reported with every search timing.
2. **No matches across scenes.** When two neighbouring cues are more than a few seconds apart (default 6 s,
   configurable), a separator token is indexed between them, so a phrase cannot match across a silence. The
   locator applies the same bound.
3. **Ranking.** Exact phrase hits rank first. BM25 length normalisation is set low so a two-hour film is not
   penalised against a 22-minute episode.
4. **Typo safety.** A word that exists in the vocabulary is never rewritten, which protects character names
   and slang. Correction only runs when the query as typed finds nothing.
5. **Vocabulary size.** The benchmark corpus repeats transcripts, so a real library's vocabulary will be two
   to three times larger. The typo lookup is sized and tested for that.

## M1 as built (2026-12-19)

Measured through the real code path on the benchmark corpus (about 27,000 items, about 17 million lines),
warm, milliseconds, median / 95th percentile. "Locate" is the cue-locator stage on the visible page.

| Query class | Match | Rank | Facets | Locate | Total |
|---|---|---|---|---|---|
| Common word | 134 / 147 | 4 / 4 | 16 / 20 | 19 / 28 | 173 / 192 |
| Ordinary word | 3 / 11 | 0.3 / 0.7 | 11 / 18 | 5 / 8 | 19 / 33 |
| Common phrase | 135 / 162 | 2 / 3 | 15 / 17 | 7 / 8 | 160 / 186 |
| Sampled phrase | 9 / 70 | 0.2 / 0.4 | 9 / 11 | 2 / 4 | 20 / 87 |
| Phrase across lines | 8 / 68 | 0.2 / 0.4 | 9 / 13 | 2 / 4 | 20 / 78 |
| Typo | 21 / 69 | 0.3 / 0.8 | 15 / 22 | 2 / 6 | 40 / 97 |
| Search as you type | 18 / 89 | 0.2 / 0.8 | 10 / 14 | 3 / 6 | 31 / 108 |

Index build about 295 s (about 93 items a second), database about 2.2 GB including every subtitle line,
search memory about 460 MB, vocabulary about 162,000 words. Known costs: the very commonest words and phrases
take about 135 ms to match, because per-item occurrence counts (needed for ranking) are recovered from the
engine's scores; a repeat of the same query with different filters is served from a cache in about 1 ms.
Filtered facet counts have a slow tail (about 100 to 150 ms at the 95th percentile). The first query after a
start was 1.8 s before warm-up at start was added. The bake-off table above measured matching only, which is
why its numbers are lower.

## M2 as built (2026-12-20)

Timings on real library files (14 files: H.264, HEVC, AV1, VP9, VC-1, MPEG-2, MPEG-4, HDR10, Dolby Vision, interlaced,
240p to 2160p; a busy machine, so upper figures):

| | 480p to 1080p | 2160p |
|---|---|---|
| Accurate still, cold | 0.3 to 2.9 s | 1.6 to 2.7 s |
| Any still, cached | about 40 ms | about 45 ms |
| Thumbnail, cold | 0.2 to 0.9 s | 0.5 to 1.3 s |
| 6 s MP4 / WebP / GIF | 1.1 to 7.3 s / 1.3 to 4.1 s / 2.0 to 5.7 s (interlaced GIF 10 to 16 s) | 7.5 s / 5 to 6.4 s / 12 to 15 s |
| FFmpeg peak memory, longest GIF | 57 to 214 MB | 230 to 420 MB with two decoder threads |

Generated test media hid faults that real files and the shipped FFmpeg version showed: a GIF palette pass that read
to the end of the file, black-bar detection in front of the first thumbnail, three 2160p renders not fitting 2 GB, a
one-frame difference between FFmpeg versions. Each has a root fix and a test; the tests now run inside the base
image that ships, and no media change counts as done until the real-file run has been repeated.

## M3 as built (2026-12-20)

Search page (as-you-type, typo correction, filters as a rail or a sheet, three layouts, 24 themes in light and dark),
scene page (transcript stepping, frame scrubbing, per-item subtitle timing), meme, strip and clip builders, saved
gallery, status, settings and the setup wizard. Server-rendered pages with htmx, no build step. History: every
settled search is one entry. Security: a Host allowlist (DNS rebinding), a same-origin guard, a strict
Content-Security-Policy with a per-request nonce, bounded integers on every route.

Five review rounds were run on this milestone under the project's review protocol (no cap on serious findings, full
files for delta reviews, a failing test before each fix). The last full browser pass ran 11 of 11 flows at phone
and wide sizes.

## Quality gates in CI

| Job | What it proves |
|---|---|
| guards | no AI attribution, no secrets, the Actions lockfile is current |
| lint and tests | Ruff and about 1,400 tests inside the pinned base image (the shipped FFmpeg and SQLite) |
| browser tests | about 100 Playwright tests on Chromium against the real app on generated media, with a strict console guard |
| container build | the image builds and holds the filters the pipeline needs |
| container gate (2 GB) | the built image under a 2 GB limit, read-only root, non-root: memory, first-thumbnail and render-time budgets, cancel and stop behaviour, with proofs that the load was really concurrent |

First gate results on the CI runner: container peak 0.70 GiB (budget 1.6), FFmpeg total 697 MiB (budget 1024),
first 4K thumbnail 0.34 s, stop in 0.9 s with exit code 0. Time budgets were tightened after calibration to about
twice the slowest measured value.

## First deployment (2026-12-20)

Installed from the published image with the compose file's limits as shipped. About 39,000 items synced in 17
minutes; about 8,000 items whose subtitles Plex holds were read at 250 to 390 items a minute; the lane that reads
subtitles inside video files runs at a few items a minute, as expected for whole-file reads. Memory stayed between
360 and 625 MiB, with no restart. Searches take 30 to 250 ms; real thumbnails 0.4 to 1.6 s cold. Details: issue #28.

What generated test media and the demo library did not show, and the deployment did:

| Fault | Fixed in |
|---|---|
| The crawler read libraries that were switched off | #68 |
| The search page said "Still indexing" after a finished crawl | #68 |
| Keep saved the form's current settings, not the clip on screen (found by the browser pass on the release commit) | #62 |
| The first search after each index change reloads the facet table on the request path: 2 s at 35,000 items | #79 |
| The crawler starts on every library before the person has chosen | #67, open |

The lane that reads subtitles inside video files is bounded by how fast whole files can be read, not by the number
of workers: raising the workers from 2 to 6 changed nothing. Options are in issue #80.

## Interface simplification (done, milestone M5, release 2026.12.21.ad42335329ec)

The owner's verdict on the first interface: too complicated, too much text, too many buttons and menus, and the
frame stepping should be one slider. Issue #81 holds the measured comparison with the reference site, the plan and
the counts of the result. As built: results are a wall of frames; one editor at `/edit/{item}` replaces the scene
page and the three makers, with one scrubber over a short strip of frames and the rest behind Options; everything
made is kept in Saved; every string follows countable copy rules checked by `scripts/check_copy.py`. Reading has
three speeds and never stops by itself (#86), and there is no `.env` file (#87). It was merged as nine stacked pull
requests (#85, #89, #90, #95, #96, #91, #92, #93, #94). What was left over is in issue #97.

## QA hardening plan

| Piece | Issue | State |
|---|---|---|
| 2 GB container gate and memory-weighted FFmpeg admission | #53 | done |
| Security contract: threat model and invariants with an executable check | #69 | done |
| Browser suite in WebKit, axe, reflow | #70 | done |
| Real-media gate: a scorecard from a running instance | #71 | done |
| Property tests | #72 | not started |
| Nightly fuzz and soak run | #73 | not started |
| Database upgrade, crash and full-disk tests | #74 | not started |
| Static analysis and scanning | #75 | not started |
| Release gate report | #76 | not started |
| Browser pass as data, review protocol written down | #77 | not started |

## Phase 2 plan (done)

1. Baseline pull request: contribution files, CI with attribution and secret guards, Actions lockfile.
2. M1 Core Index & Search. 3. M2 Media Pipeline & Meme/GIF Engine. 4. M3 Web UI & Mobile Polish.
   - M4 (deployment and first release), 2026-12-20: `compose.yaml`, `.env.example` (removed again in the release that moved settings into the app), `release.yml`, the install guide
     and maintenance sheet are written and the image and compose file were run on a Linux Docker host (healthy in
     about 7 s, graceful stop, read-only root file system, media read-only). Released and deployed on
     2026-12-20.
5. **Gate 2**: benchmark results, desktop and mobile screenshots, FFmpeg timings, passing CI, deployment
   manifest. Nothing is installed or started on any host before this gate.
