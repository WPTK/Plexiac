# M3 design: web UI

The contract for milestone 3. Server-rendered HTML with Jinja2, htmx for partial updates, a few small ES
modules, no build step, no web fonts, no requests to anything but the app itself. Phone first: the main use is
one-handed, mid-conversation, looking for a line and sending a picture of it.

## Look (owner decision)

**Plain standard.** The familiar media-library look, done properly, with no signature styling. What makes it the
owner's own is choice: many colour themes and three result layouts.

- **Mode:** follows the device (`color-scheme: light dark`), with an override (System, Light, Dark).
- **Theme:** a named colour theme. At least 24 ship. Every theme has a light and a dark side.
- **Results layout:** `rows` (small thumbnail beside the line, most results per screen), `cards` (large frame
  on a rounded card), `panels` (rows inside rounded panels).
- Result and scene views show **title, season, episode and timestamp only**. There is no "play in Plex".
- System font stack. One accent per theme, used for the primary action, links, selection and the match
  highlight. Matched words are bold and underlined as well as tinted, never colour alone.

### Tokens and themes (`static/css/tokens.css`)

Components use only these custom properties: `--bg --surface --field --line --text --muted --accent
--on-accent --accent-text --mark-bg --mark-fg --nav --danger --ok --warn --radius --radius-pill --focus`.

- A theme is a row of seeds on `:root[data-theme="<id>"]`: neutral hue and chroma, accent hue and chroma, and
  optional per-token overrides. The tokens are derived from the seeds with `oklch()` inside `light-dark()`, so
  one block serves both modes. Three themes (`amber`, `cobalt`, `violet`) are hand-tuned; `amber` is the default.
- **Mode override** follows the platform pattern: `<meta name="color-scheme" content="light dark">`, mapped back
  into CSS with `:root:has(> head > meta[name="color-scheme"][content="dark"]) { color-scheme: dark }` (and
  `light`). The root default stays `light dark`. CSS never depends on JavaScript.
- **No flash:** a tiny inline script right after the `<meta>` (not a module, not deferred, allowed by a CSP
  nonce) reads `localStorage` (`color-scheme`, `plexiac.theme`, `plexiac.layout`) inside `try/catch` and sets the
  meta content and `data-theme` / `data-layout` on `<html>`. The server renders its saved defaults
  (`default_theme`, `default_layout` settings) into those attributes first, so the page is right without script.
  The `storage` event keeps open tabs in step. A stored mode is never removed just because the system changes to
  match it.
- **Contrast is tested, not assumed.** `tests/test_themes.py` parses `tokens.css`, resolves every theme in both
  modes and asserts WCAG 2.2 AA: text and muted text on `--bg`, `--surface` and `--field` at 4.5:1 or better;
  `--on-accent` on `--accent`, `--accent-text` on `--bg`/`--surface`, `--mark-fg` on `--mark-bg` at 4.5:1; `--line`
  and focus ring against their ground at 3:1. A theme that fails gets an override, not an exemption.
- Browser surfaces are themed from the same tokens: selection, caret, scrollbars, `accent-color`, focus rings.

## Files

```
src/plexiac/web/
  pages_search.py   pages_make.py   pages_admin.py     # HTML routers (one owner each)
  templates/  base.html  _icons.svg  search.html  _results.html  _facets.html  scene.html  _cues.html
              meme.html  strip.html  clip.html  saved.html  status.html  settings.html  setup.html  _appearance.html
  static/css/ tokens.css  app.css  search.css  make.css  admin.css
  static/js/  theme.js  net.js  search.js  scene.js  make.js  share.js  setup.js  keys.js
  static/vendor/htmx.min.js (pinned, with its licence text)
```

`base.html`, `tokens.css`, `app.css`, `_icons.svg`, `theme.js`, `net.js` and `keys.js` are the shared shell. Page
work adds its own CSS and JS files and does not edit the shell; a needed shell change is requested, not made.

## Shell

- **Phone (under 900 px):** a top bar (name, appearance button), the page, and a fixed bottom bar with three
  destinations: Search, Saved, Status. Settings is reached from Status. Bottom bar and sheets respect
  `env(safe-area-inset-*)`.
- **Wide (900 px and up):** the three destinations move to a left rail; search results get a persistent facet
  rail; scene and builders use two columns (picture left, controls right).
- Touch targets are at least 44 by 44 px; nothing smaller than 24 px anywhere. Focus is always visible
  (`:focus-visible`, 2 px ring, offset). `prefers-reduced-motion` removes transitions.
- Every page works as a plain document: links and GET forms navigate, htmx only swaps fragments. `<main>` gets
  focus after navigation; result counts are announced through one polite live region.
- Icons are one inline SVG sprite drawn in a single stroke weight. No emoji or glyphs as icons.
- Empty, loading, error and busy states are designed for every view. Errors say what happened and what to do.

## Pages

### Search (`GET /`, `GET /search`)

- One search field, focused on load on wide screens only (a phone keyboard must not open by itself). Typing
  searches after 180 ms with `prefix=1`; submit searches exactly. Each new request replaces the previous one
  (`hx-sync="this:replace"`); the URL is kept in step so a search can be bookmarked and shared as a link.
- **Result:** thumbnail, the line with matched words highlighted, then title, season and episode, timestamp.
  Three actions: Meme, Strip, Clip. The whole result opens the scene view.
- **"+N more in this episode":** a `<details>` under the best match listing the other occurrences (timestamp and
  line); each opens the scene at that moment. Closed by default, first result open on wide screens.
- **Corrections:** when the query was corrected, say so above the results ("Showing results for ..., nothing found
  for ..."). When only a near match exists, say that the words were found near each other.
- **Suggestion:** when `/api/search` answers with a `suggestion` (a word that exists in the index, but a close, far more
  common word matches many more items), one line in the notice style sits above the results, or above the empty
  state when nothing was found: `Did you mean <a>definitely not</a>? (60 episodes and films)`. The link is a plain
  search link that keeps the active filters and the text is escaped. The line is read out through the live region
  together with the count. The search itself is never rewritten, and `exact=1` offers no suggestion.
- **Facets:** live multi-select with counts. Wide: a rail. Phone: a "Filters" button with the active count opens a
  bottom sheet built on `<dialog>` (`showModal()`, closes on Escape, backdrop tap and a Done button, focus
  returns to the button). Selected values also show as removable chips above the results. Counts update after
  every change without closing the sheet.
- **Thumbnails:** fixed `aspect-ratio`, `loading="lazy"`, `decoding="async"`, real `width`/`height`, a neutral
  placeholder. They show the exact moment (accurate seek at the middle of the cue), small (180 px high). A small
  loader retries a 429 after its `Retry-After`, at most three times, and gives up quietly with a placeholder.
- Paging: "More results" appends the next page and rewrites the address to `?page=N`; loading `?page=N` shows pages 1 to
  N (up to 100 results). Focus moves to the first new result.
- **History:** htmx's history snapshot cache is off (`historyCacheSize: 0`, `refreshOnHistoryMiss: true`), so Back and
  Forward load the address from the server, which renders the page with the query, results and filters filled in.
  Nothing holds on to page elements: modules look elements up when they need them and listen on `document`.
  Every search the person settled on is one entry, so Back never lands on a copy of the entry it left. The page sends
  whether its current entry is settled (`Plexiac-Entry: settled|open`; a load, Enter, a filter or chip change, a link,
  Back and Forward settle one, typing leaves it open) and whether the request is Enter (`Plexiac-Submit`); the server
  answers with htmx's own header. The first typed change after a settled entry answers `HX-Push-Url` and further typing
  `HX-Replace-Url`; Enter answers `HX-Replace-Url`, except on a settled entry that shows another search, where it
  pushes; a filter change and a removed filter chip push; "More results" replaces. An answer for the address the page
  is already on (the warming poll, "Try again") always replaces; two addresses are the same search when the path and
  the sorted parameters match, with `page` and `prefix` ignored. A page restored from the back/forward cache settles its
  entry on `pageshow`, and the thumbnail queue starts over on such a restore.
- Before the first sync finishes: an honest empty state with indexing progress and a link to Status.

### Scene (`GET /scene/{item}?t=<ms>`)

- Large frame for the current moment; title, season and episode, timestamp.
- **Transcript:** the cues around the moment, the current one marked; previous/next line buttons; tapping a line
  moves there. **Frame scrubbing:** back/forward 1 frame, 1 s, 10 s, 30 s. Scrub requests use keyframe previews
  while moving and one accurate frame when the user stops; every new request aborts the previous one.
- **Timing nudge:** when subtitles are early or late for this item, shift them in 100 ms steps; saved per item
  (`sub_offset_ms`) and applied to every search result for it. It is a `details.disclosure` called "Subtitles early
  or late?" under the transcript (its summary also says "Shown 200 ms later" while the offset is not zero): the current offset in words ("Subtitles shown 300 ms later", "No adjustment"),
  buttons "100 ms earlier", "100 ms later", "1 s earlier", "1 s later" and "Reset" (44 px targets) and a line that it
  applies to this episode or film only and is remembered. Each press saves with `PUT /api/items/{id}/offset`, re-reads
  the lines, moves the frame when the current line changed, and announces the new offset in the live region. When
  the save fails the error text shows and the words go back to the last saved value. No keyboard shortcuts. Every
  cue time the server returns (`/api/cues`, search hits, the scene and builder defaults) already includes the
  offset, so a picture made from a hit is taken at the shifted time.
- Actions: Meme, Strip, Clip from this moment; Copy, Share, Save for the bare frame.

### Builders (`/make/meme`, `/make/strip`, `/make/clip`)

- **Meme:** the frame with caption boxes (top, bottom, free position). Bottom text starts as the line. Controls:
  text, size, alignment, capitals on/off, outline; nudge the frame without leaving. The preview is rendered by
  the server with the same renderer as the final image (debounced 250 ms, previous request aborted), so what is
  shown is what is saved.
- **Strip:** two to four panels, starting with the matched line and the lines after it. Each panel has its own
  caption; panels can be reordered, removed, and added from the previous or next line.
- **Clip:** start and end snap to line boundaries; "add line before / after"; fine nudge of 0.1 s; the allowed
  length for the chosen format is always visible. Format: MP4, WebP, GIF. Size preset: Discord (18 MB),
  Universal (8 MB), Small (2 MB), Full. Captions on or off. Rendering shows a busy state with **Cancel**, which
  aborts the request and stops the encoder. The result shows the file size, the number of attempts the size loop
  took, and a marker when it could not fit the budget or the colour is approximate (Dolby Vision profile 5).
- All three end in the same **output bar**: Copy, Share, Save, Keep (saved gallery).
- **Sticky preview (phone, under 900 px):** the picture sticks under the top bar at no more than 38% of the screen
  height (26% on screens under 520 px tall), at its own aspect ratio, so the caption fields, trim buttons and the
  on-screen keyboard still fit. `scroll-padding` keeps whatever takes focus clear of the picture and the bottom bar.
- **Wording:** buttons are "Make meme", "Make strip" and "Make clip". Empty, corrected and exact-search states all say
  "Nothing found" (`Nothing found for "..."`).

### Sharing (`static/js/share.js`)

Decide by feature test, never by browser name. Say plainly why something is unavailable.

| Action | Needs | Otherwise |
|---|---|---|
| Copy image | secure context and `navigator.clipboard.write` with a PNG `ClipboardItem` built from a promise | hidden; hint: "Copy needs HTTPS. Use Save, or press and hold the picture." |
| Share | `navigator.canShare({ files })` | hidden |
| Save | always (`<a download>` with a readable file name) | |
| Drag out | wide screens: the result is a real `<img>`/`<video>` that can be dragged to another app | |
| Copy link | always: link to the scene or saved item (uses `clipboard.writeText` when allowed, else a selectable field) | |

**The sharing rule.** A tap gives the page a short window to start Share, Copy or Save (iOS is strict). So the output bar
keeps the finished picture ready before the tap (`bar.prepare(blob)`; `bar.invalidate()` when an edit makes it
stale). A ready Share calls `navigator.share` with nothing awaited in front of it; Copy builds its `ClipboardItem`
inside the tap from a promise; Save is a link whose `href` is already the picture and whose `download` is already the
name. When the picture is not ready the tap waits for it, and if the browser then refuses with `NotAllowedError` the
button says "Ready. Tap Share again." (or Copy). The scene page fetches the full frame as soon as the moment settles,
once per moment, and exports only that (never the 720 px preview). Every file name goes through `safeFileName`.

Animated files (GIF, WebP, MP4) cannot be copied as images; they offer Share and Save. Success and failure are
confirmed in the live region and on the button for two seconds. Starting any action clears the status of an earlier
one; a closed share sheet says "Not shared". While a scene's new frame loads, its picture is `aria-busy`, dimmed and
underlined by a line that sweeps (still under reduced motion). On a phone the builders' preview sits in a full-width
solid band under the top bar, so controls scroll under it, never beside it.

### Saved (`GET /saved`)

A grid of kept items, newest first, loaded in pages. Opening one shows it large with the output bar and Delete.
Delete sits apart from the other actions and asks for confirmation in a `<dialog>`.

### Status (`GET /status`) and Settings (`GET /settings`)

- **Status:** what the indexer is doing and why ("Reading slowly while Plex is playing", "Reading slowly while the
  machine is busy", "Idle"); Pause/Resume and Sync now; per-library coverage in plain words (indexed, no subtitles, picture
  subtitles only, closed captions only, foreign only, failed, waiting) with counts and a list behind each;
  cache use against its cap; encoder queue; versions of the app, SQLite and FFmpeg; the last errors.
- **Settings:** Appearance (mode, theme grid with live preview, results layout, "make this the default for all
  devices"); Plex connection; Libraries (on/off); Path mappings with a test; Reading subtitles (Gentle, Normal or Fast); Media (cache cap, encoder workers); all with plain-language help text and server-side validation whose
  messages appear next to the field after it has been used, not before.

### Setup (`GET /setup`)

Shown instead of Search until Plex is connected. Five steps, each a page that works without script:
1. **Connect:** "Sign in with Plex" (shows the four-character code and a link to plex.tv/link, polls until done)
   or paste a server address and token.
2. **Server:** pick from the servers found (local addresses first).
3. **Libraries:** all video libraries on; switch off any that should not be indexed.
4. **Files:** for each library, one sample file and whether the app can read it; when it cannot, edit the path
   mapping and test again. Media is only ever read.
5. **Start:** begin the first sync and go to Status.

## Keyboard

`/` focus search · `Esc` close sheet or dialog, then clear focus · `j`/`k` or arrows move through results ·
`Enter` open · `m`, `s`, `c` Meme, Strip, Clip for the focused result or scene · `[` `]` previous/next line ·
`,` `.` one frame · `Shift+,` `Shift+.` one second · `g s`, `g v`, `g t` go to Search, Saved, Status · `?` list
the shortcuts in a dialog. Shortcuts never fire while typing in a field. Everything is reachable with Tab alone.

**Turning them off (WCAG 2.1.4).** The Appearance sheet has a "Keyboard shortcuts" switch, stored per device beside the
theme (`plexiac.shortcuts`, absent means on, and it still works for the page when storage is blocked). `keys.js` checks
it before dispatching any key that prints a character or Shift+, Shift+. (so also `g` sequences and `?`). Escape,
Enter, Tab and the arrows are not single-character shortcuts and are unaffected. The `?` list says where the switch is.

## Server additions (`web/api.py`, `web/app.py`)

- **Media API** as listed in the M2 contract (`/api/frame`, `/api/strip`, `/api/meme`, `/api/clip`,
  `/api/saved...`), each handler passing a cancel event set on client disconnect; `Busy` becomes 429 with
  `Retry-After`; `ETag` and `Cache-Control: private` on images.
- **Plex connection** (built; see `web/api_plex.py`). The address and token are saved in the data directory
  database (`meta` keys `plex:url`, `plex:token`, `plex:server`; never in `/api/settings`) and
  `PLEXIAC_PLEX_URL` plus `PLEXIAC_PLEX_TOKEN` win when both are set. `POST /api/plex/pin` -> `{id, code, link}`;
  `GET /api/plex/pin/{id}` -> `{done}` (the account token stays in memory for 10 minutes and is never returned);
  `GET /api/plex/servers` -> `{servers: [{name, owned, connections: [{uri, local, relay}]}]}`, owned servers first and
  local addresses first; `POST /api/plex/server` (`{uri}` from that list, using the server's own access token, or
  `{url, token}` typed in) asks the server who it is before saving and answers 422 with `field` when it cannot;
  `GET /api/plex/state` -> `{configured, source, url, server_name, version, plex_token_set}`;
  `DELETE /api/plex/server` forgets the saved connection and keeps the index. Errors are `{error, field?}`.
- **Setup state:** `GET /api/setup` -> `{step}`, one of `connect`, `libraries`, `files`, `done`, computed from the
  database; the pages do not decide this themselves.
- **Libraries and paths:** `GET /api/libraries` -> `{libraries: [{id, title, kind, enabled, items, indexed, path_ok,
  synced_at}]}`; `PUT /api/libraries/{id}` (`{enabled}`); `POST /api/paths/check` -> `{libraries: [{library_id, title,
  plex_path, mapped_path, readable}]}`, one sample file per library opened read-only (never lists directories, never
  takes a path from the client). Path mappings are edited through `PUT /api/settings`, which validates every setting
  (bounds, shapes, allowed values) and answers 422 with the setting's name.
- **Housekeeping:** `GET /api/version` -> `{app, python, sqlite, ffmpeg: {available, version}}`. `GET /api/cache` and
  `POST /api/cache/clear` are the media branch's (`web/api_media.py`). `/api/status` gains `search_ready` and
  `media_ready` (false until the media pipeline has started). Start-up order: database, security and proxy settings,
  Plex connection state, searcher with its read connections and warm-up, media pipeline, crawler; shutdown runs in
  reverse. A request that prefers HTML and is not under `/api/` gets 404 and 500 as a page (`templates/error.html`);
  API paths keep `{"error": ...}`. `?download=1` on `/api/clip`, `/api/meme`, `/api/strip` and `/api/saved/{id}/file`
  answers `Content-Disposition: attachment`; the default stays `inline`.
- Search, items and coverage run in the threadpool on one read connection per thread; facets, the speller and the
  index are warmed in a background thread at start. Search queries are cut at 200 characters and 32 words and the
  result says `truncated`.
- **Headers:** a Content-Security-Policy (`default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:;
  script-src 'self' 'nonce-...'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`),
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`. Static files are versioned by query string
  and cached for a year.
- **Behind a proxy** (`web/security.py`): honour `X-Forwarded-Proto`, `X-Forwarded-Host` and a configured root path only from
  trusted proxy addresses (`PLEXIAC_TRUSTED_PROXIES`, default loopback); every generated URL goes through one
  helper so a sub-path works.
- **Host check** (every request, reads, static files and `/healthz` included; DNS rebinding makes `Origin` and `Host`
  agree on the attacker's name, so the same-origin rule alone is not enough). The effective host is the `Host`
  header, or `X-Forwarded-Host` when the peer is a trusted proxy; the port is dropped, the name lower-cased and a
  trailing dot removed, IPv6 literals are bracketed. Allowed without setup: IP literals (v4 and v6), `localhost`,
  single-label names (no dot) and names ending in `.local`, `.lan`, `.home.arpa` or `.internal`; none of these can be
  pointed at the app by an outside party's public DNS. Allowed by `PLEXIAC_ALLOWED_HOSTS` (comma-separated exact
  names or `.suffix` entries; a lone `*` turns the check off, documented as unsafe); an HTTPS front with a public
  suffix, such as a tailnet name, must be listed. A missing, empty, over-long (255) or malformed `Host` is refused.
  Anything else answers `421 Misdirected Request`: a small page that shows the host seen (escaped) and the exact
  setting to add, or JSON `{"error", "field": "host"}` under `/api/`, with the security headers.
- Every state-changing request must carry a same-origin `Origin`; one whose `Sec-Fetch-Site` is `cross-site` is
  refused whatever `Origin` says (no login exists, so this is the guard against another page driving the app
  through the browser).
- Every response, pages, API, frames, static files and errors, carries `Cross-Origin-Resource-Policy: same-origin`.
- **Numbers.** Every number a client can send is bounded where the route declares it (`web/params.py`: `Whole` is
  within +-(2^31 - 1)); an out-of-range value is a 422 with the normal error page, never a 500. Form-key row numbers
  (`map_plex_3`, `ptext-2`) take at most three digits. Settings numbers must be finite.
- **A page load changes nothing.** `GET /setup/libraries` and `GET /setup/files` show what is stored. Asking Plex for
  the library list is `POST /setup/libraries/refresh` (also run when the server is chosen); opening a sample file per
  library is `POST /setup/files/test` (also run after saving a mapping). Both redirect back to the page.
- **Saved entries.** `params` of an upload may hold only `t`, `start`, `end` (whole milliseconds, 0 to 2^31 - 1), `caption`, `position` (top or bottom),
  `size` (small, medium or large), `format` (gif, webp or mp4), `sound` (true or false) and `panels` (at most four objects, each with a
  whole `t` and, optionally, a `caption` of at most 300 characters), at most 4096 characters; anything else is a 422 naming `params`.
  `/edit/{item}` takes `mode` (meme, strip or gif) and, in GIF mode, `end`; a saved piece opens in its own mode with its frames or span.
  The scene link on a saved entry is left out when a stored value is malformed.
- The per-item subtitle offset is applied in `index/timing.py` only (`shown`, `item_offset`, `seq_at`).

## Tests

- Route tests for every page with the FastAPI test client (status, landmarks, one heading, form labels).
- Browser tests (Playwright, marked `browser`, run in CI on Chromium at 390 px and 1280 px): search-as-you-type
  replaces stale requests; facet sheet opens, selects, updates counts, closes and returns focus; "+N more"
  expands; keyboard path from search to a saved meme without a pointer; theme and mode survive a reload with no
  flash; cancel during a clip render leaves no encoder running; sharing shows only what the context supports
  (plain HTTP against secure context).
- Screenshots for the pull request come from the same tests, using generated demo media with invented titles.
- Harness (built): `tests/browser/conftest.py` serves the real app on demo data (`src/plexiac/demo.py`, no Plex server;
  the setup check is forced to "done" by `demo.demo_app`, which refuses any folder the demo builder did not make).
  Fixtures `demo_data`, `app_url`, `page_phone` (390x844, touch), `page_wide` (1280x800), a guard that fails a test
  on any console error or CSP violation, and `shot()` (writes PNGs into `PLEXIAC_SHOTS`). `pytest -m browser` runs
  them; the default run skips them. `PLEXIAC_BROWSER_CHANNEL` picks an installed browser; CI installs Chromium.
- `scripts/screenshots.py` captures every route in its `PAGES` table at phone and wide, light and dark, scale 2.
