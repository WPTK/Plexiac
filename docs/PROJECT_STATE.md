# Plexiac project state

Last updated: 2026-12-19, evening. **Gate 1 is approved. The search bake-off is done and the architecture is
chosen. Phase 2 build work starts next.** The repository has baseline files only: no application code, no
running service. Host-specific facts and raw benchmark data stay in the untracked `.local/` folder.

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
| Libraries | All video libraries on, each with a toggle; the subtitle-free home-video library starts off | Owner decision |
| Language | Python, one process, one container | Bake-off |
| Search engine | SQLite FTS5 inside the app. Runner-up: Tantivy (embedded) | Bake-off |
| Index shape | **One document per episode or film (whole transcript)**, not one per subtitle line | Bake-off |
| Facets | Item metadata in memory; counts computed from the list of matching items | Measured: 4-6 ms |
| Typo tolerance | Correct words against the index's own vocabulary, then search the corrected phrase | Measured: 40 of 40 |
| Crawl throttling | Slow or pause during Plex playback, optional quiet hours | To build in M1 |
| Versioning | HashVer, `YYYY.MM.DD.<12 hex>`, commit date in UTC | Approved at Gate 1 |

## Search bake-off (2026-12-19)

**Corpus.** Built from the real library: 27,261 episodes and films, 17.2 million subtitle lines. A third are
real downloads; the rest are real transcripts copied onto the remaining items so size and facet spread match
the full library. Every engine ran the same 320 queries (common words, common phrases, sampled phrases, phrases
crossing 2-3 lines, typos, search-as-you-type, and filtered versions), each returning counts for 14 facets.
Answers were checked against a brute-force scan.

**Layouts.** "Per line": one document per subtitle line plus overlapping 4-line windows (about 26 million
documents). "Per item": one document per episode or film (27,261 documents).

### Full scale, warm, milliseconds (median per query class)

| Engine, layout | Common word | Common phrase | Sampled phrase | Typo | Worst query | Disk | Build | RAM search / index |
|---|---|---|---|---|---|---|---|---|
| SQLite FTS5, per line | 259 | 117 | 24 | 27 | 1,602 | 1,960 MB | 443 s | 951 / 242 MB |
| Tantivy, per line | 53 | 53 | 8 | 19 | 281 | 873 MB | 292 s | 477 / 643 MB |
| **SQLite FTS5, per item** | **26** | **47** | **8** | **16** | **76** | **500 MB** | **96 s** | **419 / 238 MB** |
| Tantivy, per item | 38 | 34 | 6 | 14 | 79 | 179 MB | 36 s | 288 / 410 MB |
| Typesense, per item | 58-197 | 124-159 | 20-45 | 30-113 | 1,542-2,934 | 1,043 MB | 63 s | 571 / 627 MB |

RAM includes about 165 MB of test harness. Exact and prefix recall was 1.0 in every row. Typesense has no
Windows build and ran on a second, slower machine, so its row is not directly comparable. The two per-item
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

## Phase 2 plan

1. Baseline pull request: contribution files, CI with attribution and secret guards, Actions lockfile.
2. M1 Core Index & Search. 3. M2 Media Pipeline & Meme/GIF Engine. 4. M3 Web UI & Mobile Polish.
5. **Gate 2**: benchmark results, desktop and mobile screenshots, FFmpeg timings, passing CI, deployment
   manifest. Nothing is installed or started on any host before this gate.
