// The editor page: the picture, the scrubber, the caption, the send row, Options and the script, in the current mode
// (Meme, Strip or GIF). The page needs script. Everything the first state needs is in the page (#edit-data); this
// module wires the pieces and the modes plug into it: Strip in editor-strip.js, GIF in editor-gif.js.
//
// The editor's `state` holds the moment and the caption of what the picture shows. In Strip they are the chosen frame's;
// in GIF the moment is the end that moved last. Every change goes through `draw()`, which asks for the new picture,
// refreshes the highlighted lines and lets the mode make its own file; `moved()` first records the moment in the address.

import { fetchJSON } from "./net.js";
import { announce } from "./ui.js";
import { sendRow } from "./share.js";
import { captionFromLine, fileStem, formatClock, lengthWords, safeFileName } from "./make-core.js";
import { getMode } from "./editor-modes.js";
import { createPicture, createRenderer } from "./editor-picture.js";
import { createScrubber } from "./editor-scrubber.js";
import { createScript } from "./editor-script.js";
import { createOptions, remembered } from "./editor-options.js";
import { createStrip } from "./editor-strip.js";
import { createGif } from "./editor-gif.js";

const data = JSON.parse(document.getElementById("edit-data").textContent);
const base = (document.body.dataset.root || "/").replace(/\/$/, "");
const href = (path) => base + path;
let mode = getMode("meme");       // setMode below opens the mode the address names
const editor = document.getElementById("editor");
document.querySelector("[data-nojs]")?.remove();

// Where the picture and the buttons are pinned (one column, see editor.css), the block never scrolls or clips inside itself:
// the picture gives way. `fit()` sets --pic-fit (on the block), the tallest the picture may be so that SCRIPT_ROOM px of the script show
// under the block, and --pin, the block's height (the script needs it so a line it scrolls to does not land under the
// block). With no box (two columns, or a short window) the height is 0 and nothing uses either.
const SCRIPT_ROOM = 132;          // three rows of the script
const MIN_PICTURE = 72;           // shortcut: the picture is never squeezed below this, a window this small has no room for more
const pin = editor.querySelector(".pin");
const bar = document.querySelector(".bar");
const barHeight = () => (bar ? bar.getBoundingClientRect().height : 60);
const TYPING_LINE = 44;           // one row of the script under the block while typing, when the picture can give it

/** While typing on a phone: the block sits under the bar, or at the top of what shows when the browser has panned down
 *  past it, and the picture takes what the keyboard leaves. Where even the smallest picture does not fit (or the page is
 *  zoomed in) data-tight lets the block go. */
function fitTyping() {
  const view = window.visualViewport;
  if (!view || !editor.hasAttribute("data-typing")) { editor.removeAttribute("data-tight"); return; }
  const top = Math.round(Math.max(barHeight(), view.offsetTop));
  const room = Math.floor(view.offsetTop + view.height - top - pin.querySelector(".make").getBoundingClientRect().height);
  editor.toggleAttribute("data-tight", view.scale > 1.01 || room < MIN_PICTURE);
  pin.style.setProperty("--typing-top", `${top}px`);
  pin.style.setProperty("--pic-fit", `${Math.max(MIN_PICTURE, room - TYPING_LINE)}px`);
}

function fit() {
  if (!pin) return;
  fitTyping();
  const figure = pin.querySelector("figure.pic");
  const pinned = getComputedStyle(pin).position === "sticky";
  const height = pinned ? pin.getBoundingClientRect().height : 0;
  if (pinned && figure && !getComputedStyle(editor).getPropertyValue("--typing-view")) {
    const other = height - figure.getBoundingClientRect().height;
    const room = innerHeight - barHeight() - SCRIPT_ROOM - other;
    pin.style.setProperty("--pic-fit", `${Math.max(MIN_PICTURE, Math.floor(room))}px`);
  }
  editor.style.setProperty("--pin", `${Math.round(pin.getBoundingClientRect().height)}px`);
}
let queued = 0;
const later = () => { cancelAnimationFrame(queued); queued = requestAnimationFrame(fit); };   // never resize inside the observer's own turn
if (pin && "ResizeObserver" in window) {
  new ResizeObserver(later).observe(pin);
  addEventListener("resize", later);
  window.visualViewport?.addEventListener("resize", later);   // the keyboard: it changes only this, not the page
  window.visualViewport?.addEventListener("scroll", later);
}

// While the caption has focus the layout makes room for the keyboard (editor.css, data-typing, and fitTyping above). It must not flip back
// before a tap that took the focus away has landed: after a pointer gesture the attribute goes with its click (or, when
// no click comes, a moment after the pointer is released); when focus leaves by keyboard it goes at once.
const captionField = document.getElementById("caption");
let pressed = false, settle = 0;
const stopTyping = () => { editor.removeAttribute("data-typing"); editor.style.minHeight = ""; later(); };
const done = () => { pressed = false; clearTimeout(settle); if (!captionField.matches(":focus")) stopTyping(); };
addEventListener("pointerdown", () => { pressed = true; clearTimeout(settle); }, true);
addEventListener("pointerup", () => { clearTimeout(settle); settle = setTimeout(done, 500); }, true);   // a touch's click comes after its pointerup
addEventListener("pointercancel", done, true);
addEventListener("click", done);
captionField.addEventListener("focus", () => {
  editor.style.minHeight = `${editor.offsetHeight}px`;   // the page stays as long, so hiding the frame strip cannot move its scroll
  editor.setAttribute("data-typing", "");
  fit();                                                 // at once: the browser is about to look for the field
});
captionField.addEventListener("blur", () => { if (!pressed) stopTyping(); });

const memory = remembered();
const state = {
  mode: "meme",
  t: data.t,
  caption: data.caption,
  captionAuto: data.captionAuto,
  position: data.position ?? (memory.position === "top" ? "top" : "bottom"),
  size: data.size ?? (["small", "medium", "large"].includes(memory.size) ? memory.size : "medium"),
  file: data.file ?? (memory.file === "video" ? "video" : "gif"),
  follow: (data.restored ? data.follow === true : memory.follow === "each") ? "each" : "one",
};

const captionBox = document.getElementById("caption");
const img = document.getElementById("pic");

// Coming back to this entry (Back from another page) reopens the caption as it was left; the address keeps the moment.
const left = history.state;
if (left && typeof left.caption === "string" && left.t === data.t) {
  state.caption = left.caption;
  state.captionAuto = left.captionAuto === true;
  captionBox.value = left.caption;
}

const picture = createPicture({
  img, figure: img.closest("figure"), fail: document.getElementById("pic-fail"),
  retry: document.getElementById("pic-retry"), href,
  onChange: () => send.changed(),
  onMissing: (chars) => {
    document.getElementById("caption-missing").textContent = chars ? `No font draws: ${chars}. Add a font file to the fonts folder.` : "";
  },
});
document.getElementById("pic-retry").addEventListener("click", () => picture.retry());
const stripRender = createRenderer({ href, key: "strip-render", onChange: () => send.changed() });

// With 'Each line' the lines come from the script, so the stage shows no caption (the field keeps its text for when it is turned off).
const shownCaption = () => (state.mode === "gif" && state.follow === "each" ? "" : state.caption);
const ctx = () => ({ itemId: data.item.id, t: state.t, caption: shownCaption(), position: state.position, size: state.size, file: state.file, follow: state.follow });
const title = data.item.title;

// ---- the file each mode hands to Share, Copy and Save --------------------------------------------------------------------

const send = sendRow(document.querySelector("[data-send]"));
const sources = {
  meme: {
    ready: () => picture.ready(),
    load: () => picture.load(),
    name: () => safeFileName(fileStem(title, state.t), "jpg"),
    mime: () => "image/jpeg",
  },
  strip: {
    ready: () => stripRender.ready(),
    load: () => stripRender.load(),
    name: () => safeFileName(`${fileStem(title, strip.frames[0]?.t ?? state.t)} strip`, "jpg"),
    mime: () => "image/jpeg",
  },
};
const source = () => (state.mode === "gif" ? gif.source : sources[state.mode]);
send.setSource({
  ready: () => source().ready(), load: () => source().load(), name: () => source().name(), mime: () => source().mime(),
});

// ---- the address and what is kept -------------------------------------------------------------------------------------

/** One place records the moment, the caption and the mode: in the address and in this history entry (for Back). */
function touch() {
  const url = new URL(location.href);
  const at = state.mode === "gif" ? gif.start : state.t;
  url.searchParams.set("t", String(at));
  url.searchParams.set("mode", state.mode);
  if (state.mode === "gif") url.searchParams.set("end", String(gif.end)); else url.searchParams.delete("end");
  url.searchParams.delete("saved");                // the piece is no longer the saved one once it changes
  const entry = { t: at, caption: state.caption, captionAuto: state.captionAuto };
  if (state.mode === "strip") {                    // the frames beyond the chosen one come back with Back too
    entry.frames = strip.frames.map((f) => ({ t: f.t, caption: f.caption }));
    entry.chosen = strip.chosen;
  }
  try { history.replaceState(entry, "", url); } catch { /* the address stays as it was */ }
}

/** Every path that sets the caption comes through here, so Back always finds the caption as it was left. */
function setCaption(text, { auto } = {}) {
  state.caption = text;
  if (auto !== undefined) state.captionAuto = auto;
  if (captionBox.value !== text) captionBox.value = text;
  touch();
}

const kept = new Map();             // the pictures already sent to Saved (a promise of the saved id), so one is recorded once

/** Everything made is kept: the file in hand goes to Saved in the background, once per distinct piece. */
function keep(kind, request) {
  const key = request.path + JSON.stringify(request.body);
  if (kept.has(key)) return kept.get(key);
  const saving = fetchJSON(href("/api/saved"), { method: "POST", body: { from: kind, title: data.item.where, ...request.body }, retries: 0 })
    .then((entry) => entry.id);
  kept.set(key, saving);
  saving.catch(() => kept.delete(key));   // a failed background save never blocks or breaks Share, Copy or Save
  return saving;
}

send.onAct(() => {
  if (state.mode === "gif") return;                // a GIF is kept when it is made
  keep(mode.saveKind, state.mode === "strip" ? strip.request() : mode.request(ctx()));
});

// ---- drawing ----------------------------------------------------------------------------------------------------------------

const modes = () => ({ meme: memeMode, strip, gif })[state.mode];

const memeMode = {
  marks() {
    const line = script.lineAt(state.t);
    return line ? [line.seq] : [];
  },
};

function draw({ now = false } = {}) {
  const controller = modes();
  controller.sync?.();
  script.mark(controller.marks(), { scroll: false });
  if (state.mode === "gif") gif.invalidate();      // any change drops the made file and returns to "Make GIF"
  send.stale();
  picture.request(mode.request(ctx()), { now });
  const caption = shownCaption().trim();
  picture.setAlt(`Frame at ${formatClock(state.t, true)}${caption ? `, caption: ${caption.replace(/\s+/g, " ")}` : ""}`);
  controller.drawn?.();
}

function moved() {
  touch();
  modes().sync?.();
  script.mark(modes().marks());
  script.ensure(state.t);
  draw();
}

// ---- the script and the scrubber ------------------------------------------------------------------------------------

const script = createScript({
  list: document.getElementById("script"), itemId: data.item.id, href, lines: data.lines,
  moreBefore: data.more_before, moreAfter: data.more_after,
  onPick(pick) {
    if (state.mode === "gif") {
      const words = gif.tap(pick);
      state.t = gif.t;
      if (words !== null) setCaption(words, { auto: true });
      moved();
      announce(lengthWords(gif.end - gif.start));
      return;
    }
    const t = pick.line ? Math.round((pick.line.start_ms + pick.line.end_ms) / 2) : pick.t;
    state.t = scrubber.moveTo(t);
    if (pick.line) setCaption(captionFromLine(pick.line.text), { auto: true });
    else if (state.captionAuto) setCaption("");
    moved();
    announce(formatClock(state.t, true));
  },
});

const scrubRoot = document.querySelector("[data-scrub]");
const scrubber = createScrubber({
  root: scrubRoot, itemId: data.item.id, durationMs: data.item.duration_ms, t: state.t, href,
  afterFirstPicture: picture.first,
  onPreview: (url) => picture.preview(url),
  onCommit(t) {
    state.t = t;
    if (state.captionAuto) {
      const line = script.lineAt(t);
      setCaption(line ? captionFromLine(line.text) : "");
    }
    moved();
  },
});

const strip = createStrip({
  panels: document.getElementById("panels"), data, href, state, script, renderer: stripRender, ctx,
  initial: (left && left.t === data.t && Array.isArray(left.frames) ? left.frames : data.frames) ?? [],
  initialChosen: left && left.t === data.t && Number.isInteger(left.chosen) ? left.chosen : 0,
  onChoose(frame) {
    state.t = scrubber.moveTo(frame.t);
    setCaption(frame.caption, { auto: frame.auto });
    moved();
  },
});

const gif = createGif({
  root: editor, data, href, state, script, ctx, send, keep, afterFirstPicture: picture.first,
  onPreview: (url) => picture.preview(url),
  onChange() {
    state.t = gif.t;
    moved();
  },
});

captionBox.addEventListener("input", () => {
  if (state.mode === "gif") gif.typed();
  setCaption(captionBox.value, { auto: false });
  draw();
});

// ---- Options ---------------------------------------------------------------------------------------------------------

const options = createOptions({
  sheet: document.getElementById("options"), itemId: data.item.id, href, position: state.position, size: state.size,
  file: state.file, follow: state.follow, offsetMs: data.offsetMs,
  onChange({ position, size, file, follow }) {
    if (position === state.position && size === state.size && file === state.file && follow === state.follow) return;
    state.position = position;
    state.size = size;
    state.file = file;
    state.follow = follow;
    followCaption();
    if (state.mode === "gif" && gif.recap()) state.t = gif.t;     // the new file type may allow less
    touch();
    draw();
  },
  onCrop() {
    kept.clear();                 // the same request now makes a different picture
    draw({ now: true });
  },
  onShift(delta) {
    script.shift(delta);
    kept.clear();                 // the same request may now read other lines, whichever mode is open
    if (state.mode === "gif" && state.follow === "each") draw();   // the made GIF shows the lines at their old times
    if (state.captionAuto && state.mode !== "gif") {
      const line = script.lineAt(state.t);
      const text = line ? captionFromLine(line.text) : "";
      if (text !== state.caption) { setCaption(text); draw(); }
    }
    script.mark(modes().marks(), { scroll: false });
  },
});

// ---- the mode switch ----------------------------------------------------------------------------------------------------

const tabs = document.querySelector("[data-modes]");
let switching = 0;

/** Lines that follow the dialogue come from the script, so the caption field has nothing to take while they do. */
function followCaption() { captionBox.disabled = state.mode === "gif" && state.follow === "each"; }

async function setMode(id, { initial = false } = {}) {
  if (!initial && id === state.mode) return;
  const token = ++switching;
  if (!initial) modes().leave?.();
  state.mode = id;
  mode = getMode(id);
  editor.dataset.mode = id;
  for (const b of tabs?.querySelectorAll("[data-mode]") ?? []) {
    const chosen = b.dataset.mode === id;
    b.setAttribute("aria-pressed", String(chosen));
    if (chosen) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current");
  }
  scrubRoot.hidden = id === "gif";
  options.showFor(id);
  followCaption();
  if (id !== "gif") state.t = scrubber.moveTo(state.t);
  if (id === "gif") gif.enter({ end: initial ? data.end : null });
  else if (id === "strip") await strip.enter();
  if (token !== switching) return;
  if (id === "gif") state.t = gif.t;
  send.setSource({});
  if (initial) {
    script.mark(modes().marks(), { scroll: false });
    draw({ now: true });
  } else {
    moved();
    announce(mode.label);
  }
}

tabs?.addEventListener("click", (event) => {
  const button = event.target instanceof Element ? event.target.closest("[data-mode]") : null;
  if (button) setMode(button.dataset.mode);
});

// ---- the back arrow ----------------------------------------------------------------------------------------------------

// The arrow goes back to where this page was opened from when that was another page of this site, else home. The app
// sends Referrer-Policy: no-referrer, so the Referer is empty. Where the Navigation API names the page before, that
// decides (an editor page does not count: Random and the mode switch must not trap the arrow). Where it does not
// (no API, or an entry whose address it hides), the server's reading of Sec-Fetch-Site decides; it is in data.fromSite.
function cameFromThisSite() {
  let previous = null;
  try {
    const nav = window.navigation;
    previous = nav?.canGoBack ? nav.entries()[nav.currentEntry.index - 1]?.url : null;
  } catch { /* no navigation API */ }
  if (previous) {
    try {
      const url = new URL(previous, location.href);
      return url.origin === location.origin && !url.pathname.startsWith(`${base}/edit/`);
    } catch { /* not an address: use the server's answer */ }
  }
  return Boolean(data.fromSite);
}

document.querySelector("[data-back]")?.addEventListener("click", (event) => {
  if (history.length > 1 && cameFromThisSite()) {
    event.preventDefault();
    history.back();
  }
});

// Once the first mode is drawn and the block has its size, the current line is brought into view, once.
setMode(getMode(data.mode).id, { initial: true }).then(() => {
  fit();
  script.reveal();
});
