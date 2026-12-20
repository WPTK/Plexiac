// The editor page: the picture, the scrubber, the caption, the send row, Options and the script, in the current mode.
// The page needs script. Everything the first state needs is in the page (#edit-data); this module wires the pieces.

import { fetchJSON } from "./net.js";
import { announce } from "./ui.js";
import { sendRow } from "./share.js";
import { captionFromLine, fileStem, formatClock, safeFileName } from "./make-core.js";
import { getMode } from "./editor-modes.js";
import { createPicture } from "./editor-picture.js";
import { createScrubber } from "./editor-scrubber.js";
import { createScript } from "./editor-script.js";
import { createOptions, remembered } from "./editor-options.js";

const data = JSON.parse(document.getElementById("edit-data").textContent);
const base = (document.body.dataset.root || "/").replace(/\/$/, "");
const href = (path) => base + path;
const mode = getMode(data.mode);
const editor = document.getElementById("editor");
editor.dataset.mode = mode.id;
document.querySelector("[data-nojs]")?.remove();

const memory = remembered();
const state = {
  t: data.t,
  caption: data.caption,
  captionAuto: data.captionAuto,
  position: data.position ?? (memory.position === "top" ? "top" : "bottom"),
  size: data.size ?? (["small", "medium", "large"].includes(memory.size) ? memory.size : "medium"),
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
});
document.getElementById("pic-retry").addEventListener("click", () => picture.retry());

const send = sendRow(document.querySelector("[data-send]"));
send.setSource({
  ready: () => picture.ready(),
  load: () => picture.load(),
  name: () => safeFileName(fileStem(data.item.title, state.t), "jpg"),
  mime: () => "image/jpeg",
});

const ctx = () => ({ itemId: data.item.id, t: state.t, caption: state.caption, position: state.position, size: state.size });

function touch() {
  const url = new URL(location.href);
  url.searchParams.set("t", String(state.t));
  url.searchParams.delete("saved");                // the piece is no longer the saved one once it changes
  try { history.replaceState({ t: state.t, caption: state.caption, captionAuto: state.captionAuto }, "", url); } catch { /* the address stays as it was */ }
}

function draw({ now = false } = {}) {
  send.stale();
  picture.request(mode.request(ctx()), { now });
  const caption = state.caption.trim();
  picture.setAlt(`Frame at ${formatClock(state.t, true)}${caption ? `, caption: ${caption.replace(/\s+/g, " ")}` : ""}`);
}

function setCaption(text) {
  state.caption = text;
  captionBox.value = text;
}

// ---- the script and the scrubber ------------------------------------------------------------------------------------

const script = createScript({
  list: document.getElementById("script"), itemId: data.item.id, href, lines: data.lines,
  moreBefore: data.more_before, moreAfter: data.more_after,
  onPick(pick) {
    const t = pick.line ? mode.lineTap(pick.line).t : pick.t;
    state.t = scrubber.moveTo(t);
    if (pick.line) { state.captionAuto = true; setCaption(mode.lineTap(pick.line).caption); }
    else if (state.captionAuto) setCaption("");
    moved();
    announce(formatClock(state.t, true));
  },
});

function moved({ redraw = true } = {}) {
  touch();
  script.highlight(state.t);
  script.ensure(state.t);
  if (redraw) draw();
}

const scrubber = createScrubber({
  root: document.querySelector("[data-scrub]"), itemId: data.item.id, durationMs: data.item.duration_ms, t: state.t, href,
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

captionBox.addEventListener("input", () => {
  state.caption = captionBox.value;
  state.captionAuto = false;
  touch();
  draw();
});

// ---- Options ---------------------------------------------------------------------------------------------------------

createOptions({
  sheet: document.getElementById("options"), itemId: data.item.id, href, position: state.position, size: state.size,
  offsetMs: data.offsetMs,
  onChange({ position, size }) {
    state.position = position;
    state.size = size;
    touch();
    draw();
  },
  onShift(delta) {
    script.shift(delta);
    if (state.captionAuto) {
      const line = script.lineAt(state.t);
      const text = line ? captionFromLine(line.text) : "";
      if (text !== state.caption) { setCaption(text); draw(); }
    }
    script.highlight(state.t);
  },
});

// ---- everything made is kept -----------------------------------------------------------------------------------------

const kept = new Set();             // the pictures already sent to Saved, so one picture is recorded once

send.onAct(() => {
  const request = mode.request(ctx());
  const key = request.path + JSON.stringify(request.body);
  if (kept.has(key)) return;
  kept.add(key);
  fetchJSON(href("/api/saved"), { method: "POST", body: { from: mode.saveKind, title: data.item.where, ...request.body }, retries: 0 })
    .catch(() => kept.delete(key));   // a failed background save never blocks or breaks Share, Copy or Save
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

script.highlight(state.t, { scroll: false });
draw({ now: true });
