# M3 design: web UI

Reference for the web interface. Server-rendered HTML with Jinja2, htmx for partial updates, small ES modules, no
build step, no web fonts, no requests to anything but the app itself. Phone first: the main use is one-handed,
looking for a line and sending a picture of it.

The job the interface does: find a line, pick the frame, caption it, send it. Everything else stays out of the way.

## Rules that shape it

- **Content security policy.** `security.py` sends `default-src 'self'`, `script-src 'self'` plus a per-request nonce
  and `style-src 'self'`. No template has a `style` attribute or an inline event handler. The only inline script that
  runs is the import map in `base.html`, which carries the nonce. The editor's starting state is a
  `<script type="application/json" id="edit-data">` block, which the browser does not run.
- **Positions go through CSS custom properties.** A script that moves something sets a property with
  `element.style.setProperty` (for example `--x` on the scrubber head) and the stylesheet reads it.
- **No client framework.** htmx (pinned in `static/vendor/`, with its licence) does partial updates. Everything else
  is plain modules. Each page works without script where the job allows: results, Show more, Filter, Saved, Settings,
  Status and setup are links and forms. The editor needs script; without it the page shows the frame
  (`editor-nojs.css`).
- **Themes.** `static/css/tokens.css` holds one row of seeds per theme on `:root[data-theme="<id>"]`; the tokens are
  derived with `oklch()` inside `light-dark()`. 24 themes ship, listed in `web/themes.py`, and `amber` is the default.
  Light or dark follows the device (`color-scheme: light dark`); there is no per-device override. The household theme
  is the `default_theme` setting, written by the server as `data-theme` on `<html>`. `tests/test_themes.py` checks
  that the list and the CSS agree and that every theme meets contrast targets in both modes.
- **Keyboard and WCAG 2.2 AA.** Every control is reachable and usable by keyboard, with a visible focus ring and a
  skip link. `/` focuses the search box (`keys.js`). Results and counts are announced through one polite live region
  (`ui.js`). The scrubber is a native range input. An axe check runs over every page in `tests/browser/test_axe_browser.py`.
- **Words.** Every string on screen follows `docs/design/copy-rules.md` and is checked by `scripts/check_copy.py`.

## Pages

Every page extends `templates/base.html`. Addresses are relative to the app's root path.

| Address | Module | Template | Scripts |
|---|---|---|---|
| `/` and `/search` | `pages_search.py` | `start.html` (no query), `search.html` and `_results.html` (results), `_hit.html` | `search.js`, `thumbs.js` |
| `/search/filter` | `pages_search.py` | `filter.html` (a page) or `_filter.html` (the sheet) | `search.js` |
| `/random` | `pages_search.py` | none: answers 302 to the editor at a random line | none |
| `/edit/{item}` | `pages_make.py` | `edit.html`, `_send.html` | `editor.js` and its modules |
| `/edit/{item}/lines` | `pages_make.py` | none: JSON, the lines round a moment | `editor-script.js` |
| `/saved` | `pages_saved.py` | `saved.html` | `saved.js` |
| `/saved/{id}` | `pages_saved.py` | `saved_item.html`, `_send.html` | `saved.js`, `share.js` |
| `/saved/{id}/delete` (POST) | `pages_saved.py` | none: removes after a confirmation step, then 303 to `/saved?deleted=1` | `saved.js` |
| `/settings` | `pages_admin.py` | `settings.html` with `_settings_one.html` | `admin.js` |
| `/settings/{section}` (POST) | `pages_admin.py` | `_settings_one.html` for htmx, else a redirect | `admin.js` |
| `/settings/plex/disconnect` (POST) | `pages_admin.py` | none: forgets the Plex sign-in, then 303 to `/setup/connect` | none |
| `/settings/web` | `pages_network.py` | `settings_web.html` | `admin.js` |
| `/status` | `pages_admin.py` | `status.html` | `admin.js` |
| `/status/live`, `/status/details`, `/status/title` | `pages_admin.py` | `_status_live.html`, `_status_details.html`, `_status_title.html` | `admin.js` |
| `/status/coverage` | `pages_admin.py` | `coverage_list.html` | none |
| `/setup`, `/setup/connect`, `/setup/server`, `/setup/libraries`, `/setup/files` and `/setup/start` | `pages_admin.py` | `setup.html`, `setup_connect.html`, `setup_server.html`, `setup_libraries.html`, `setup_files.html`, `setup_start.html` | `setup.js` |

Setup steps are `connect`, `server`, `libraries`, `files` and `start`. `/setup` sends a visitor to the step that is
next. Static files are served from `/static/`.

### Search

One search box. Results are pictures, each with the line under the frame; a result says "+N more in this episode"
when an episode has more matches. Show more adds the next page in place. Filter opens as a sheet from the results
page and as its own page without script. A new search replaces the page's history entry only when the previous one
was a search too (`search.js`).

### Editor

One page, `/edit/{item}`, with the mode in the address: `?mode=meme`, `?mode=strip` or `?mode=gif`. Other query
values: `t` (the moment in milliseconds), `end` (the end of a GIF) and `saved` (open a saved piece to change it). An
unknown mode opens the saved piece's own mode, or Meme.

- One picture, one caption box, one scrubber, the send row (Share, Copy, Save), Options and the script (the lines
  round the moment). Tapping a line moves the scrubber to it and puts its words in the caption.
- **Meme:** the frame at the scrubber with the caption.
- **Strip:** two to four frames, each with its own moment and caption; the chosen one is the one the scrubber and
  caption act on.
- **GIF:** two ends over one strip of small frames; one start and one end time, each with chevrons.
- Options holds Caption position, Size, File (GIF only) and Subtitle timing. Position and size are remembered on the
  device in `localStorage`, read inside `try`/`catch`; the page works without it. Timing is kept on the server per
  title.
- A made meme, strip or GIF is kept in Saved when it is made (`POST /api/saved`).
- **Copy link** (only when `links_on()` is true, so the button is not in the page otherwise): in the send row of a saved
  GIF or video, and in the editor once a GIF is made. `POST /api/saved/{id}/link` uploads the file to the owner's bucket
  the first time and returns the address; later presses return the same one. `share.js` shows the button only for a GIF
  or video with a saved id (`data-saved` on the row, or `send.setSaved(promise)` in the editor, which gets the id from
  the background save) in a browser where `navigator.clipboard.writeText` exists. It reads "Link copied" for 2 seconds
  through `data-flash`, says it once in the live region, and puts one sentence in the send row's error line on failure.
  A still picture keeps Copy. Every removal of a saved piece, by hand, by form or by clean-up, queues its object for
  deletion in the same transaction and a background flush follows.

### Saved

`/saved` is a wall of pictures, 36 to a page, with Show more. `/saved/{id}` shows one piece with the send row, a link
back to the editor and a confirmed Remove.

### Settings

One page with sections, each saved on its own (`SECTIONS` in `pages_admin.py`):

- **Plex:** the connection, with Change and Connect links to the setup pages and a disconnect action.
- **Libraries:** which libraries are read.
- **Reading subtitles:** one three-way control, Gentle, Normal or Fast (`reading_pace`). Reading never stops by
  itself. The pace table is `PACES` in `crawler/throttle.py`; a level of full, slowed or slowest is chosen from the
  streams on the Plex server and the machine's load.
- **Storage:** the size of the Saved store (`saved_cap_mb`).
- **Look:** the theme (`default_theme`).

A link opens **Web address** (`/settings/web`): extra names, proxy address and path. They are stored with the other
settings and apply to the next request. A wrong value cannot lock the owner out: numeric addresses and private names
are always answered.

### Status

Counts of titles by state, the reason reading is slow when it is (one sentence from `REASONS` in
`crawler/throttle.py`), Pause and Resume, sync, a title finder, a closed Details section and `/status/coverage`, the
list of titles in one state.

### Setup

First run. A new install opens `/setup` instead of the search page until a Plex server is connected and the files
are tested.

## Old addresses

These answer with a redirect that keeps the title and the moment.

| Old address | Answer |
|---|---|
| `/scene/{item}?t=` | 308 to `/edit/{item}?t=` |
| `/make/meme?item=&t=` | 308 to `/edit/{item}?t=&mode=meme` |
| `/make/strip?item=&t=` | 308 to `/edit/{item}?t=&mode=strip` |
| `/make/clip?item=&start=&end=` | 308 to `/edit/{item}?t=&end=&mode=gif` |
| any of the three `/make/` addresses without a title | 303 to `/` |

## Scripts (`static/js`)

| File | What it does |
|---|---|
| `ui.js` | The polite live region, dialog wiring and the bottom sheet. |
| `keys.js` | The `/` shortcut and a small table of single-key handlers. |
| `net.js` | `fetchJSON` and `fetchBlob`: latest request per key wins, a 429 is retried after its delay, readable errors. |
| `search.js` | History entries per search, busy state, count announcement, the Filter sheet. |
| `thumbs.js` | Loads result pictures near the viewport, three at a time, after typing settles. |
| `editor.js` | The editor page: holds the moment and caption, asks for the picture, wires the parts below. |
| `editor-modes.js` | The registry of modes: label, how the picture is asked for, what each is saved as. |
| `editor-picture.js` | The picture: debounced requests, the old picture stays until the new one arrives. |
| `editor-scrubber.js` | The scrubber: a range input over 12 small frames, chevrons for one frame, drag and tap. |
| `editor-script.js` | The script: lines round the moment, tap to pick one, more load as the head moves. |
| `editor-options.js` | The Options sheet. |
| `editor-strip.js` | Strip mode: the row of frames, add and remove. |
| `editor-gif.js` | GIF mode: the two ends, the length, the Make GIF button. |
| `make-core.js` | Pure helpers for the editor, tested with Node (`tests/test_make_core.py`). |
| `share.js` | The send row: Share, Copy, Copy link (links on, GIF or video) and Save, each chosen by feature test. |
| `saved.js` | Show more on Saved, the Removed announcement, the Remove sheet. |
| `admin.js` | Status refresh (paused while the tab is hidden), Settings saves, busy state. |
| `setup.js` | Show or hide the token, checks the sign-in code, reloads while libraries are first read. |

## Server pieces

The pages call the same functions as the JSON API. Page modules are `pages_search.py`, `pages_make.py`,
`pages_saved.py`, `pages_admin.py` and `pages_network.py`; `app.py` includes them, with `pages_network` before
`pages_admin` so that `/settings/web` wins over `/settings/{section}`. The picture and file endpoints used by the
editor and Saved are in `api_media.py`: `/api/frame`, `/api/strip`, `/api/meme`, `/api/clip` and `/api/saved`.
`render.py` holds `render`, `url` and `error_page`; `url` puts the root path in front of an address.

## Copy check

`scripts/check_copy.py` reads every template, every script in `static/js` (not `vendor/`) and the page modules, and
prints one line per string that breaks a rule in `docs/design/copy-rules.md`. It exits 1 on any finding. The rules
are in that file, with the names to use for things: line, frame, caption, meme, strip, GIF, Saved, Filter, Options.
`tests/test_copy_rules.py` tests the script itself.

## Tests

- `tests/test_pages_search.py`, `test_pages_make.py`, `test_pages_saved.py`, `test_pages_admin.py`,
  `test_pages_network.py`, `test_web_shell.py`: page responses without a browser.
- `tests/test_themes.py`: contrast of every theme in both modes.
- `tests/browser/`: a real browser against demo data. Page objects are `pages_*.py`; the page list that the axe,
  reflow, origin and contrast tests run over is `PAGES` in `conftest.py`, and `test_page_list.py` stops it from
  shrinking.
- `tests/security/`: the contract tests the threat model points at.
