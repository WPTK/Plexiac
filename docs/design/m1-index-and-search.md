# M1 design: index and search

This is the contract for milestone 1. Each module below has one owner and a fixed interface, so the modules
can be built in parallel. Shared pieces already exist: `textnorm.py`, `db.py` (schema), `models.py`,
`config.py`, `index/engine.py` (the engine interface).

## Data flow

```
Plex HTTP API ──> plex/sync ──> item rows ──> crawler ──> subtitles (fetch or extract, parse)
                                                              │
                                              index/store.index_item (one transaction)
                                                              │
                              cue rows + transcript row + one search document + vocabulary
                                                              │
        query ──> index/search ──> engine match ──> rank ──> facets ──> cue locator ──> results
```

## Rules that apply everywhere

- One SQLite file holds app state and the index. Writes for one item happen in one transaction.
- Media files are only ever opened for reading. Plex's database file is never read; only its HTTP API.
- Everything a user can tune is a setting in the `meta` table with a default in code (`settings.py`).
- No network calls except to the configured Plex server and plex.tv sign-in.
- Text is normalised only with `textnorm.norm_text`. Index side and query side must agree exactly.
- Tests run without a Plex server and without media. Use fixtures and fakes.

## `settings.py` (shared, small)

`get(con, name)`, `set(con, name, value)`, `all(con)`, backed by `meta` rows with JSON values and a `DEFAULTS`
dict. Each module adds its defaults there. Names used below are settings. `validate(name, value)` checks every
setting (kind, bounds and shape) and `set` calls it, so nothing out of range reaches the database. `PUT /api/settings`
checks every value first and answers 422 with the setting's name in `field`, changing nothing. Besides the
crawler and search numbers: `default_theme` and `default_layout` must be ids from `web/themes.py`;
`ffmpeg_workers` 1 to 8, `ffmpeg_threads` 1 to 16, `still_timeout_s` 5 to 120, `clip_timeout_s` 10 to 600,
`cache_cap_mb` 100 to 200000, `still_height` 90 to 1080, `tonemap` one of `hable`, `mobius`, `reinhard`,
`clip_max_s` a number from 1 to 60 for each of `gif`, `webp` and `mp4`, `auto_crop` true or false.

## `index/` : store, engine, ranking, facets, typo correction, cue locator

### `index/store.py`

```python
def index_item(con, engine: TextIndex, item_id: int, cues: list[Cue], *, gap_ms: int) -> None
def remove_item(con, engine: TextIndex, item_id: int) -> None      # cues, transcript, document; idempotent
def refresh_vocab(con, engine: TextIndex) -> int                   # rebuild the vocab table; returns term count
```

`index_item` replaces everything for the item inside the caller's transaction:

1. `cue` rows (display text).
2. The normalised transcript: cue texts through `norm_text`, joined by one space, with a leading and trailing
   space. Cues whose normalised text is empty are skipped. **When the next cue starts more than `gap_ms`
   after the previous one ends (setting `scene_gap_ms`, default 6000), write `textnorm.GAP` between them.**
3. `transcript` row: `norm`, plus two int32 arrays, `starts` (character offset of each kept cue's first word)
   and `seqs` (that cue's `seq`).
4. The search document through `engine.replace(item_id, norm)`.
5. `item.n_cues`, `item.n_tokens` (GAP tokens not counted), `item.indexed_at`.

### `index/sqlite_engine.py` : `SqliteTextIndex(con)` implements `TextIndex`

- Table `doc` (FTS5, contentless, `rowid = item.id`).
- `match_phrase`: `SELECT rowid, bm25(doc) FROM doc WHERE doc MATCH '"w1 w2 w3"'` (append ` *` for prefix).
  FTS5 has no function that returns the phrase count, so **recover it from the BM25 score**. FTS5 computes, for
  a single phrase, `score = -idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))` with `k1 = 1.2`,
  `b = 0.75`, `idf = max(1e-6, ln((N - n + 0.5) / (n + 0.5)))`, where `N` is the row count, `n` the number of
  matching rows, `dl` the document's token count and `avgdl` the mean. All of those are known (`dl` from
  FTS5's own `doc_docsize`, or kept in memory), so `tf` can be solved for and rounded. Measured on a 27,000-item
  index: the recovered count matched a brute-force count on every sampled row, including when idf is clamped
  (`n > N / 2`); for words that occur hundreds of times per item the value before rounding drifts by up to
  0.4, so treat very large counts as approximate. Cover both cases in tests. Adding `bm25()` roughly doubles
  the query time on the most common phrases (about 50 to 105 ms at that scale), which is the reason for the
  match cache in `search.py`.
  FTS5 keeps its row count and average length in one statistics record that a delete from a contentless table does
  not update, so after heavy churn (many items replaced or removed) that record is stale. The count recovery reads
  the same record, so it stays exact; only FTS5's own ranking would drift, and Plexiac does not use it.
- `match_phrase` reads the hits and the statistics record inside one savepoint (one read snapshot), so a crawler commit
  between the two cannot skew the recovered counts; the idf is floored when stale statistics would put a non-positive
  number under the log.
- `match_near`: the near rule is FTS5's own `NEAR(p1 ... pm, distance)`: every distinct query word occurs inside one
  scene, in a stretch of at most `distance + 2` tokens (at most `distance` tokens between the first and the last word,
  the other query words included), whatever the number of words `m`; a repeated word counts once.
  `locator.locate_near` uses the same rule. So two words may have `distance` other tokens between them, and three
  words `distance - 1`; with more than `distance + 2` distinct words nothing can match. The candidates are
  `NEAR(w1 ... wm, distance)` over the distinct words, with the score from `bm25`. FTS5 counts the gap token as an
  ordinary token, so a candidate may match only across a scene gap. A clump of the words within `k` that holds a gap is
  also a clump of the words and a GAP within `k`, so a candidate in `NEAR(words, k)` and not in `NEAR(words "_", k)`,
  for any `k` up to `distance`, has a gap-free match. The engine tries `k = distance`, then `k = m - 2 + e` for the
  slack `e` (other tokens among the words) in the order 4, 2, 0, 7 (`SLACK_ORDER`; values of `k` not below `distance`
  are skipped), one FTS5 statement per value: at `distance` only the gap query is needed, at `e = 0` only
  `NEAR(words, m - 2)` (words side by side leave no room for a gap). It stops as soon as at most 500 candidates
  are undecided (`READ_BATCH`; one statement on common words costs about as much as reading that many transcripts).
  The undecided ones have their stored normalised transcript read, all in one query. Some candidates no step can
  settle: when each of a candidate's clumps, at every `k`, has a gap inside or right beside it, only positions tell a
  match from a non-match, so those are always read. Work per query: at most 6 FTS5 statements; at most 500 transcript
  reads unless every step was tried, and in the worst case (words that meet only across scene gaps, or long items
  dense with both the words and gaps) every candidate is read. The cost of one read grows with how often the query
  words and gaps occur in the transcript: about 0.2 to 0.5 ms on ordinary dialogue, but about 3.5 ms on dense
  6,000-token items, where 5,000 such items whose words meet only across scene gaps took about 17.8 s for one query.
  There is no ceiling on this adversarial case (issue #61 tracks a time or read budget); real dialogue does not
  look like it. Every candidate is decided, all inside one savepoint, so the result never depends on how many there
  are or which ones a filter keeps.
  `match_near` returns `(ids, scores)` for every match; there is no cap and no lower-bound flag.
- `term_docs(term)`: the number of items containing the term (0 when absent). Read from the stored `vocab` table, so a count is as fresh as the last vocabulary refresh (at most 200 items behind while the crawler runs, current when a pass ends) and can lag after items are removed; a word the table lacks is asked of the `fts5vocab` table instead. The count only decides rare or known, never which items match.
- `has_term`, `has_prefix`: the stored `vocab` table first, then the `fts5vocab` table (`row` type) for words newer than the last refresh. `terms`: the `fts5vocab` table only, since it feeds the refresh. Exclude `textnorm.GAP`.

### `index/facets.py` : `ItemFacets`

Built from the `item` and `library` tables into numpy arrays; rebuilt when the item table changes (a
generation counter in `meta`, bumped by sync and by `index_item`).

```python
class ItemFacets:
    @classmethod
    def load(cls, con) -> "ItemFacets"                       # only items with gone = 0 in enabled libraries
    def mask(self, filters: dict[str, list[str]], skip: str | None = None) -> np.ndarray | None
    def counts(self, matched: np.ndarray, filters, top: int = 30) -> dict[str, list[tuple[str, int]]]
    def rows(self, item_ids: np.ndarray) -> np.ndarray       # item id -> row index
```

Facets are `models.FACETS`. Counts are items. Values inside one facet are OR-ed, facets are AND-ed, and a
facet's own selection does not narrow its own counts. `season` values look like `Show Name - S02`. `decade`
looks like `1990s`. `watched` is `watched` / `unwatched`. Selected values are always returned even when their
count is outside the top N.

### `index/speller.py` : typo correction

```python
class Speller:
    @classmethod
    def load(cls, con, min_docs: int = 2) -> "Speller"       # from the vocab table, lazily, on first use
    def suggest(self, word: str, limit: int = 3, min_docs: int = 0) -> list[str]
def did_you_mean(words: list[str], engine: TextIndex, speller: Speller) -> tuple[list[str], list[dict]] | None
def candidates(words: list[str], engine: TextIndex, speller: Speller, cap: int = 10) -> Iterator[list[str]]
```

- **A word that exists in the index (`engine.has_term`) is never changed.** Names and slang are safe.
- Only unknown words get suggestions: optimal string alignment distance 1 for words under 8 letters, 2 for
  longer ones, ordered by distance and then by how many items contain the suggestion.
- Suggestions come from terms found in at least `min_docs` items, so a typo in one subtitle file is not offered.
- Words under 3 letters are never corrected (nearly any short string is one edit from many words). In prefix
  mode the last word is a stem and is not corrected; the words before it are.
- **Suggestion, never applied.** The rule above stays: a word the index knows is not rewritten. A misspelling that
  exists in one subtitle file ("definately") would otherwise block correction, so `did_you_mean` offers it instead.
  A word of the typed query is *rare* when it is in at most `RARE_DOCS = 3` items (`engine.term_docs`). For each rare
  word the speller is asked for its closest neighbour (the usual edit distance) found in at least
  `max(20, 50 * its own count)` items. Every word with such a neighbour is swapped to build the suggested query. In
  prefix mode the last, unfinished word is never doubted.
- The speller reloads when the `vocab_generation` meta key changes (bumped by `refresh_vocab`).
- Memory: test with a synthetic vocabulary of 1.5 million terms (three times the benchmark's) and record the
  resident memory and the lookup time in the pull request.

### `index/locator.py` : from items to exact cues

```python
def locate(con, item_id: int, words: list[str], *, prefix: bool = False, max_span: int | None = 3,
           limit: int = 50) -> tuple[int, list[Occurrence]]          # (total occurrences, first `limit`)
def locate_near(con, item_id: int, words: list[str], distance: int, limit: int = 50) -> tuple[int, list[Occurrence]]
```

Reads the item's `transcript` row, finds every occurrence of the word run in `norm` (word boundaries are
spaces), maps each to its cue with a binary search on `starts`, and rejects a match that runs across more than
`max_span` cues (`None`: no limit). A GAP token can never be inside a match because query words cannot contain it. Each
`Occurrence` carries the start cue, the end cue, the start and end times (with the item's `sub_offset_ms`
applied) and the display text of the cues involved. `locate_near` works one scene at a time: its window resets at a
GAP token, so no near match spans a gap.

Each `Occurrence` also says which characters matched, so a page can mark them without parsing HTML. `marks` is a list
of `[start, end)` offsets into `text`; `cues` lists the cues involved, each with its own `seq`, `start_ms`, `end_ms`,
`text` and `marks` (offsets into that cue's own text). A phrase that runs across cues gets one stretch per cue. A near
match marks every wanted word. Offsets count UTF-16 code units, which is what JavaScript string indexes use
(`textnorm.find_marks`, which re-reads the display text with the same folding as `norm_text`). When the words cannot
be placed in the display text (for example, a line the indexer changed) the marks are empty and the text is shown
unmarked.

It has its own benchmark (`bench/`): time per item and per 20-item page.

### `index/search.py` : the public entry point

```python
class Searcher:
    def __init__(self, con, engine: TextIndex, *, clock=time.monotonic): ...
    def search(self, text: str, filters: dict[str, list[str]], *, prefix: bool = False,
               page: int = 1, page_size: int = 20, more_per_item: int = 10) -> SearchResult
```

1. Normalise the text to words. Empty query: no text match, all items match (browse by facet), ordered by
   title.
2. **Exact**: `engine.match_phrase(words, prefix)`.
3. If nothing matched: **corrected**: try `speller.candidates(...)` in order; first candidate with a match wins.
4. If still nothing and there are at least two words: **near**: `engine.match_near(words, near_distance)`
   (setting, default 12).
5. **Rank** (exact and corrected): `score = tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))` with our
   own `k1 = 1.2` and **`b = 0.15`** (setting `rank_length_normalisation`), so a two-hour film is not
   penalised against a 22-minute episode. Ties: more occurrences, then title. Near mode: the engine's score.
6. **Facets**: `ItemFacets.counts(matched, filters)`; apply the filter mask to the matched set.
7. **Locate**: for the items on the requested page only, `locator.locate(...)`; `best` is the first
   occurrence, `more` the next `more_per_item`, and `Hit.occurrences` the locator's total. If an item the engine
   matched has no placement within `max_cue_span` cues (setting, default 3), it is retried with no span limit
   (scene-gap tokens still stop matches across scenes), so every hit has a timestamp. An item that has vanished
   since the last refresh (no transcript, or its cues were replaced) is left out of the page.
8. `timings_ms` has `match`, `rank`, `facets`, `locate`, `total`.

**Match cache.** Changing a filter or the page repeats the same text match. The last 64 resolved outcomes (the
mode that produced them, the words that matched, item ids and counts or scores) are kept, keyed by the query
words, the prefix flag and `near_distance`. The key holds the query, not the mode, because the outcome of the
exact, corrected, near sequence is itself what is cached; a repeat costs no engine call. Facet clicks and paging
skip the engine entirely.

**Refresh.** The searcher reads the index generation at most every `index_refresh_s` seconds (setting, default
5); only when it changed does it reload the facets and drop the cache. During a crawl a search therefore does
not reload everything.

The API adds an `item` summary (id, kind, title, show title, season, episode, year) to each search hit.

## `subtitles/` : selection, fetching, extraction, parsing

```python
# select.py
def choose_track(tracks: list[SubtitleTrack], has_closed_captions: bool, prefer_sdh: bool = False) -> TrackChoice
# parse.py
def parse(data: bytes, codec_hint: str | None = None, *, strip_sdh: bool = False) -> list[Cue]
# extract.py
async def extract_embedded(path: Path, stream_index: int, *, readrate: float | None, timeout_s: float) -> bytes
```

- `choose_track`: English text tracks only (`eng`/`en*`; unlabelled text tracks count as a last resort). Never
  forced tracks; never titles containing "commentary", "signs" or "songs". Plain before SDH unless
  `prefer_sdh`. A track Plex can serve (`key` set) beats an embedded one of the same quality. Result states:
  `api`, `embedded`, `bitmap` (only image tracks), `captions` (only closed captions in the video), `foreign`
  (only other languages), `none`. The `reason` is one plain sentence.
- `parse`: detect the encoding (BOM, then charset-normalizer), parse SRT, ASS/SSA, WebVTT, MicroDVD and timed
  text with pysubs2, drop comments and drawings, strip markup, tidy with `display_text`, sort by start, drop
  empty and immediately repeated lines, clamp negative and overlapping times. Data that is no known format raises
  `ValueError`. `strip_sdh` removes bracketed
  sound descriptions, speaker labels (`MAN:`) and music-note lines.
- `extract_embedded` always converts the stream to SRT, whatever its codec (`ffmpeg -nostdin -v error [-readrate R] -i FILE -map 0:<index> -c:s srt -f srt pipe:1`),
  media opened read-only, output captured from stdout (nothing written next to the media), killed on timeout
  or cancellation. `readrate` is how the crawler slows reading while someone is watching.

## `plex/` : client and sync

```python
# client.py
class PlexClient:                                   # async, httpx, JSON (Accept: application/json)
    def __init__(self, base_url: str, token: str, client_id: str, transport=None): ...
    async def identity(self) -> dict                # machine identifier, version
    async def libraries(self) -> list[dict]         # video libraries only: key, title, kind, locations
    async def shows(self, library_key: str) -> dict[str, dict]            # rating key -> genres, cast, collections, studio, year
    async def items(self, library_key: str, kind: str, page_size: int = 500) -> AsyncIterator[PlexItem]
    async def item(self, rating_key: str) -> PlexItem | None
    async def subtitle_bytes(self, stream_key: str) -> bytes
    async def sessions(self) -> list[dict]          # active playback: {rating_key, state, transcode: bool, video_decision}
    async def aclose(self) -> None                  # whoever creates a client closes it
# auth.py : plex.tv PIN sign-in with Plexiac's own client identifier (stored in meta)
async def start_pin(client_id: str) -> PinRequest   # id, code, the URL the user opens
async def poll_pin(client_id: str, pin_id: int) -> str | None            # token once the user approved
async def servers(client_id: str, token: str) -> list[dict]             # the account's servers and their addresses
# sync.py
async def sync_library(con, client: PlexClient, library_id: int) -> SyncStats   # added, changed, gone, unchanged
def map_path(plex_path: str, mappings: list[tuple[str, str]]) -> Path | None    # Plex's path -> path under the media mount
def local_path(cfg, mappings, plex_path: str) -> Path | None                    # the one rule the crawler and check_paths share
def check_paths(con, cfg) -> dict[int, bool]                                    # per library: is a sample file readable
```

- Choose one media version per item: SDR before HDR, then 1080p, then the smallest file.
- Episodes inherit genres, collections, studio and main cast from their show; episode cast is added after it.
- `sync_library` upserts `item` rows, marks items missing from Plex as `gone` and removes them from the index,
  and decides `sub_state` with `choose_track`. An item whose `sub_fingerprint` (file path, size, chosen
  stream) is unchanged is not touched: a second sync of an unchanged library writes nothing.
- `sync_library(con, client, library_id, *, engine=None, remove=None, choose=None)`: the keyword-only arguments
  default to the real `SqliteTextIndex`, `store.remove_item` and `choose_track` and exist so tests can inject
  fakes. `remove_item` never opens a transaction; sync calls it inside its own, together with the `gone` flag and
  the deletion of the item's jobs, so a gone item can never keep the crawler busy.
- `item.sub_detail` is JSON written by sync, `{state, reason, track}`, where `track` is `asdict(SubtitleTrack)` or
  null; the chosen media file is `item.media["file"]`. After a job the crawler rewrites `state` and `reason` and
  keeps `track`.
- Ownership of `item.sub_state` and `sub_source`: sync sets `pending` plus the source for an item with a track,
  and the final no-track state (`none`, `bitmap`, `captions`, `foreign`) for an item without one, so those items
  never need a job. The crawler sets the outcome of a job (`indexed` and the source, `none` when the parse found
  no lines, `failed`). `index_item` touches neither column.
- Items needing subtitles get a `job` row: lane `api` or `embedded`; priority from last viewed and added dates.
- Path mapping handles Plex servers on any OS (backslashes, drive letters) and is a setting (`path_mappings`).
- `local_path` is the only way a Plex path becomes a local file, for the crawler's extraction and for `check_paths`: the
  mapped path when a mapping matches, else the Plex path as given (a relative one lives under `media_root`). Paths
  with `..` components, and anything that resolves outside the allowed roots (`media_root` when set, and every
  mapping target), give None. The coverage page and the crawler therefore always agree.
- Never send the server's own token to plex.tv, and never reuse another app's client identifier.

## `crawler/` : the background indexer

```python
# throttle.py : pure functions, fully unit tested
def decide(sessions: list[dict], load: float | None, pace: str) -> Decision   # full | slowed | slowest, never a stop
# worker.py
class Crawler:
    def __init__(self, cfg, con_factory, client_factory, *, deps: Deps | None = None,
                 backoff=(30.0, 120.0), tick_s=2.0): ...
    async def run(self) -> None        # until cancelled; resumes interrupted jobs at start
    def status(self) -> dict           # state, reason, current item, counts per lane, rate
    def pause(self) / resume(self)     # manual switch from the status page
```

- `decide` reads the `state` and `transcode` keys of `PlexClient.sessions()`; paused sessions are ignored. It also
  takes the machine's processor load in percent (None when unknown, then only streams count). The result is one of
  three levels and is never a stop: `full`, `slowed`, `slowest`. `slowest` still reads one file at a time at a low
  read rate. Reading stops only for the owner's Pause, a switched-off crawler or nothing left to read. The small
  downloads lane (`Decision.api`) always runs.
- One table, `PACES` in `throttle.py`, holds every number per pace (`gentle`, `normal`, `fast`): the streams, the
  transcode rule and the load percentages at which reading drops a level, and the files read at once and the read
  rate at each level. The one setting `reading_pace` picks the row; the default is `normal`.
- Machine load comes from `GET /statistics/resources?timespan=6` on the Plex server (mean of the last three
  `hostCpuUtilization` samples), else from `/proc/pressure/cpu` ("some avg10"), else it is unknown. It is read in the
  same poll as the sessions; a failure of either never stops the crawler.
- No flapping: a step toward slower reading applies at once; a step toward faster needs three polls in a row that all
  ask for it (`Smoother`).
- `Deps` bundles the functions the crawler takes from the other modules (`parse`, `extract_embedded`, `index_item`,
  `refresh_vocab`, `engine_factory`, `local_path`); `Deps.default()` imports the real ones. Tests pass fakes.
- Lane `api` (small downloads) drains first, then lane `embedded` (reads whole files).
- Throttle settings and defaults: `reading_pace` "normal", `sessions_poll_s` 20, `embedded_lane_enabled` true.
- `embedded_lane_enabled` false: the crawler never claims embedded-lane jobs (reading subtitles inside video files),
  and `GET /api/status` reports `crawler.embedded_lane_enabled` false and `crawler.embedded_lane_note`
  "Reading subtitles inside video files is switched off." (null while on). The jobs stay pending and run when the
  setting is turned back on; the api lane is not affected.
- Sessions are polled on their own timer (`sessions_poll_s`) while a batch runs, not only when it starts. When the
  verdict gets stricter (run to slow, or to pause) the embedded extractions are cancelled (the FFmpeg process dies
  with the cancellation) and their jobs go back to `pending` without a failed attempt; api downloads already in
  flight finish. A failed sessions poll counts as `slow`, never `run`, and the status reason says
  "Cannot see Plex playback".
- A job is claimed with the item's `sub_fingerprint` and the job's stamp. Inside the write transaction nothing is
  indexed unless the item is not `gone`, the fingerprint is unchanged and that same job is still `running`;
  otherwise the result is dropped (sync has queued a fresh `pending` job, or removed the item). The same check
  guards the failure path: a job sync deleted or replaced is left alone.
- No single job or loop pass can stop the crawler: each job's errors are caught and logged, an unexpected error in
  the loop is logged, counted (`status()["errors"]`) and followed by a short pause, and only cancellation ends `run`.
- A failed job is retried twice with backoff, then marked `failed` with the reason and skipped.
- Each finished item is indexed in its own transaction, in `asyncio.to_thread`, on a connection of its own from
  the connection factory (SQLite WAL: one writer, readers are not blocked), so indexing never blocks the event
  loop. The vocabulary is refreshed the same way after 200 items and when the queue empties. The Plex client is
  closed when the crawler stops.
- Library rows are created by `crawler/sync_all.sync_libraries` (upsert from `client.libraries()`, new libraries
  enabled, kinds `movie` or `show`), which then runs `sync_library` for each enabled library. The web app and
  `plexiac sync` both use it.
- Coverage numbers (`coverage.py`): per library, counts by `sub_state` and source; each bucket can list items.

## `web/` and `cli.py`

- `web/app.py`: FastAPI app factory; starts the crawler on startup, stops it on shutdown (SIGTERM is graceful).
- JSON API for M1 (pages come in M3): `GET /healthz`, `GET /api/search`, `GET /api/items/{id}`,
  `GET /api/items/{id}/cues?around=<seq>`, `GET /api/status`, `GET /api/coverage`, `GET/PUT /api/settings`,
  `GET/POST/DELETE /api/presets`, `POST /api/crawler/pause|resume`, `POST /api/sync`.
- Filters arrive as repeated query parameters: `f.show=A&f.show=B&f.genre=Comedy`.

### `GET /api/search` response

Query: `q`, `prefix` (true while typing), `page` (from 1), `page_size` (1 to 100), and `f.<facet>` filters. One
call carries everything the search page draws; the page never makes a second call per hit.

```jsonc
{
  "mode": "exact",              // exact | corrected | near | none
  "used_text": "dont know",     // the words that were searched (after correction)
  "corrected": [],              // [{"from": "typed", "to": "searched"}] when mode is "corrected"
  "truncated": false,           // the query was longer than 200 characters or 32 words and was cut (at a space)
  "incomplete": false,          // the words-close-together search hit its time limit (2 s here): some matches may be missing
  "suggestion": null,           // or {"text": "definitely not", "changes": [{"from": "definately", "to": "definitely"}],
                                //     "total_items": 60}: a query that finds more items than the typed one (same
                                //     filters); the typed query's results above are never changed by it
  "total_items": 2,
  "total_occurrences": 3,       // null in "near" mode
  "hits": [
    {
      "item_id": 7,
      "occurrences": 2,         // how many times the query occurs in this item
      "item": {"id": 7, "kind": "episode", "title": "Storm", "show_title": "Harbor Lights",
               "season": 1, "episode": 3, "year": 2001},
      "best": {                 // the first occurrence; null only if it could not be placed
        "seq": 1, "seq_end": 1, "start_ms": 3000, "end_ms": 4500,
        "text": "I don't know. I don't know at all.",
        "marks": [[2, 12]],     // text[2:12] is "don't know"; offsets in UTF-16 code units
        "cues": [{"seq": 1, "start_ms": 3000, "end_ms": 4500, "text": "I don't know. I don't know at all.",
                  "marks": [[2, 12]]}]
      },
      "more": [                 // further occurrences, capped at 10; the page shows "+N more"
        {"seq": 1, "seq_end": 1, "start_ms": 3000, "end_ms": 4500, "text": "...", "marks": [[16, 26]], "cues": ["..."]}
      ]
    }
  ],
  "facets": {"show": [["Harbor Lights", 2]], "genre": [["Drama", 2]]},   // [value, count] pairs per facet
  "timings_ms": {"match": 1.2, "rank": 0.4, "facets": 0.3, "locate": 0.6, "total": 2.5}
}
```

A match that runs across cues has `seq_end` greater than `seq`, `text` is the cue texts joined with one space, and
each entry of `cues` has its own `marks`. `marks` on the occurrence itself are the same stretches as offsets into the
joined `text`. Times include the item's subtitle offset.
- `cli.py`: `plexiac serve`, `plexiac sync`, `plexiac index-status`.

## `bench/` : measurements that go in pull requests

`bench/search_bench.py` builds an index through `store.index_item` and `refresh_vocab` from either a deterministic
invented corpus (`--synthetic N`) or an existing corpus database (`--corpus PATH`, schema in the script header),
then runs the query classes (common word, mid-frequency word, common phrase, sampled phrase, phrase across cues,
typo, prefix, and filtered variants) through `Searcher.search` in a fresh process. It reports p50, p95 and max
per class and per stage (match, rank, facets, locate, total; the cue locator has its own column), the cold
first query, the index build time, the database size, the peak memory, the vocabulary size, the speller load
time and the worst suggestion time, as a Markdown table and with `--json FILE`.
