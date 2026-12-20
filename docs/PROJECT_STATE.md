# Plexiac project state

Last updated: 2026-12-19, late night. **Gate 1 is approved, the architecture is approved, Phase 2 is being
built.** M1 (index and search) is integrated on its pull request with CI green and is in review. M2 (media
pipeline) has stills, captions, strips, cache and saved gallery built; the clip encoder is in progress. M3 (web
UI) has its design contract; the shared shell, theme system and server additions are in progress. No service is
installed or running on any host. Host-specific facts and raw benchmark data stay in the untracked `.local/` folder.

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
| Crawl throttling | Slow or pause during Plex playback, optional quiet hours | To build in M1 |
| Subtitles | Sidecar and Plex-downloaded tracks through the Plex API; embedded text tracks read with FFmpeg in a throttled background pass; bitmap tracks skipped and reported | Verified against the live API |
| Frames | FFmpeg, CPU only. Fast input seek, with hybrid seek (coarse seek before the input, exact seek after it) for interlaced and MPEG-2 sources where input seek alone lands on the wrong frame | M2 |
| Colour | Tone mapping for HDR10 and HLG. Dolby Vision profile 5 gets a best-effort conversion with a plain fallback and a label, never a failed render | M2 |
| FFmpeg safety | A worker semaphore bounds concurrent FFmpeg processes; the browser cancels stale requests with `AbortController` and the server stops the matching process | M2 / M3 |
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

## Phase 2 plan

1. Baseline pull request: contribution files, CI with attribution and secret guards, Actions lockfile.
2. M1 Core Index & Search. 3. M2 Media Pipeline & Meme/GIF Engine. 4. M3 Web UI & Mobile Polish.
   - M4 (deployment and first release), 2026-12-20: `compose.yaml`, `.env.example`, `release.yml`, the install guide
     and maintenance sheet are written and the image and compose file were run on a Linux Docker host (healthy in
     about 7 s, graceful stop, read-only root file system, media read-only). Not yet released; the first
     deployment is a separate issue.
5. **Gate 2**: benchmark results, desktop and mobile screenshots, FFmpeg timings, passing CI, deployment
   manifest. Nothing is installed or started on any host before this gate.
