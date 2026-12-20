// The scene page: one picture, the lines around it, and buttons to move. Everything is also a plain link, so this
// file only makes moving feel immediate.
//   t is milliseconds into the item. Moving shows a quick keyframe preview first, then the accurate frame once the
//   person stops; every new request aborts the previous one (net.js keys).

import { fetchBlob, fetchJSON, fetchText } from "./net.js";
import { initOutputBar } from "./share.js";
import { fileStem, safeFileName } from "./make-core.js";
import { register } from "./keys.js";
import { announce } from "./ui.js";

const $ = (sel, root = document) => root.querySelector(sel);
const scene = $("#scene");
if (!scene) throw new Error("scene markup missing");
const itemId = scene.dataset.item;
const frameUrl = scene.dataset.frameUrl;
const cuesUrl = scene.dataset.cuesUrl;
const duration = Number(scene.dataset.duration) || 0;
let fps = Number(scene.dataset.fps) || 24;      // replaced by the real rate from /api/items/{id}/media when it arrives
const base = document.body.dataset.root || "/";
const img = $("#frame");
const box = $("#frame-box");
const errorBox = $("#frame-error");
const tcEl = $("#scene-tc");
const name = scene.dataset.name || "frame";

let bar = null;               // the output bar, set up at the end of this file
let t = Number(scene.dataset.t) || 0;
let accurateTimer = 0;
let exportCache = null;       // { t, promise }: the full frame for one moment, shared by Copy, Share, Save and the early fetch
let shownUrl = null;
let cueRange = currentRange();

const clamp = (ms) => Math.max(0, duration ? Math.min(ms, Math.max(0, duration - 1)) : ms);
function tc(ms) {
  const s = Math.floor(ms / 1000), h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, sec = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
}
const frameSrc = (ms, extra) => `${frameUrl}?item=${itemId}&t=${ms}${extra}`;

/** The full-size frame for `ms`, fetched once per moment. What is shown is a 720 px preview; what is shared is this. */
function exportFrame(ms) {
  if (exportCache?.t !== ms) {
    const promise = fetchBlob(frameSrc(ms, ""), { key: "frame-export" });
    exportCache = { t: ms, promise };
    promise.catch(() => { if (exportCache?.promise === promise) exportCache = null; });
  }
  return exportCache.promise;
}

function show(blob) {
  const url = URL.createObjectURL(blob);
  img.src = url;
  if (shownUrl) URL.revokeObjectURL(shownUrl);
  shownUrl = url;
}

async function loadFrame(ms) {
  box.setAttribute("aria-busy", "true");
  errorBox.hidden = true;
  clearTimeout(accurateTimer);
  try {
    show(await fetchBlob(frameSrc(ms, "&h=360&accurate=false"), { key: "frame-preview" }));
  } catch (e) {
    if (e.aborted) return;       // a preview is optional; the accurate frame decides success
  }
  accurateTimer = setTimeout(async () => {
    try {
      const blob = await fetchBlob(frameSrc(ms, "&h=720"), { key: "frame-accurate" });
      if (ms !== t) return;
      show(blob);
      box.removeAttribute("aria-busy");
      if (bar?.wants()) bar.prepare(exportFrame(ms));       // the moment has settled: have the shareable frame ready
    } catch (e) {
      if (e.aborted) return;
      box.removeAttribute("aria-busy");
      errorBox.textContent = `${e.message} The picture could not be made.`;
      errorBox.hidden = false;
    }
  }, 220);
}

// What sticks above the transcript on a phone (top bar and the pinned picture). Scroll margins in search.css use it, so a
// line or the "What is said" heading is never scrolled to under the pin. Nothing is pinned on a wide page.
let pinned = 0;
function measurePin() {
  const bar = $(".topbar");
  const pin = $(".scene-pin");
  const sticks = (node) => node && getComputedStyle(node).position === "sticky";
  pinned = (sticks(bar) ? bar.offsetHeight : 0) + (sticks(pin) ? pin.offsetHeight : 0);
  scene.style.setProperty("--pin-h", `${pinned}px`);
}
measurePin();
if ("ResizeObserver" in window) {
  const watcher = new ResizeObserver(measurePin);
  for (const node of [$(".topbar"), $(".scene-pin")]) if (node) watcher.observe(node);
}
addEventListener("resize", measurePin);

/** After a jump the heading above the lines must not be left half under the pin: bring it fully into view below it. */
function clearHeading() {
  const head = $(".scene-text-head");
  if (!head || !pinned) return;
  const r = head.getBoundingClientRect();
  if (r.top < pinned && r.bottom > pinned) window.scrollBy({ top: r.top - pinned - 8, behavior: "instant" });
}

function currentRange() {
  const a = $("#cues [aria-current]")?.closest("li");
  return a ? [Number(a.dataset.start), Number(a.dataset.end)] : null;
}

function updateLinks() {
  tcEl.textContent = tc(t);
  img.alt = `The picture at ${tc(t)}`;
  $("#act-meme").href = $("#act-meme").href.replace(/t=\d+/, `t=${t}`);
  $("#act-strip").href = $("#act-strip").href.replace(/t=\d+/, `t=${t}`);
  const clip = $("#act-clip");
  const range = currentRange() ?? [t, t + 3000];
  clip.href = clip.href.replace(/start=\d+&end=\d+/, `start=${range[0]}&end=${range[1]}`);
  bar?.update({ fileName: safeFileName(fileStem(name, t), "jpg"), saveHref: frameSrc(t, "") });
  const url = new URL(location.href);
  url.searchParams.set("t", String(t));
  history.replaceState(null, "", url);
}

async function refreshCues() {
  try {
    const html = await fetchText(`${cuesUrl}?t=${t}`, { key: "cues" });
    const doc = new DOMParser().parseFromString(html, "text/html");
    $("#cues").replaceChildren(...doc.body.childNodes);
    cueRange = currentRange();
    updateLinks();
    $("#cues [aria-current]")?.scrollIntoView({ block: "nearest" });
    clearHeading();
    return true;
  } catch (e) {
    if (!e.aborted) announce("The lines could not be loaded.");
    return false;
  }
}

function moveTo(ms, { cues = true } = {}) {
  ms = clamp(ms);
  if (ms === t) return;
  t = ms;
  bar?.invalidate();
  updateLinks();
  loadFrame(t);
  if (cues && !(cueRange && t >= cueRange[0] && t <= cueRange[1])) refreshCues();
}

function step(dir) {
  const items = [...document.querySelectorAll("#cues li[data-mid]")];
  const here = items.findIndex((li) => li.querySelector("[aria-current]"));
  const next = items[here + dir];
  if (next) moveTo(Number(next.dataset.mid), { cues: false }), markCurrent(next);
  else if (items.length) {
    // at the edge of what is loaded: ask for the lines beyond it
    const edge = items[dir > 0 ? items.length - 1 : 0];
    moveTo(Number(edge.dataset.mid) + dir * 1000, { cues: true });
  }
}

function markCurrent(li) {
  for (const a of document.querySelectorAll("#cues [aria-current]")) a.removeAttribute("aria-current");
  li.querySelector("a")?.setAttribute("aria-current", "true");
  cueRange = [Number(li.dataset.start), Number(li.dataset.end)];
  updateLinks();
  li.scrollIntoView({ block: "nearest" });
  clearHeading();
}

// ---- controls ------------------------------------------------------------------------------------------------------
for (const button of document.querySelectorAll("[data-scrub]")) {
  button.addEventListener("click", () => {
    const n = Number(button.dataset.scrub);
    moveTo(t + (button.dataset.unit === "frame" ? Math.round((n * 1000) / fps) : n));
  });
}
for (const button of document.querySelectorAll("[data-line]")) {
  button.addEventListener("click", () => step(Number(button.dataset.line)));
}
$("#cues").addEventListener("click", (event) => {
  const link = event.target instanceof Element ? event.target.closest("li[data-mid] a") : null;
  if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.button) return;
  event.preventDefault();
  const li = link.closest("li");
  moveTo(Number(li.dataset.mid), { cues: false });
  markCurrent(li);
});

// ---- subtitle timing: save the new offset, re-read the lines, follow the current line if it moved ---------------------
const timing = $("#timing");
const MAX_OFFSET_MS = 600000;
function offsetWords(ms) {      // the same words as the server's offset_words filter
  if (ms === 0) return "No adjustment";
  const size = Math.abs(ms);
  const amount = size < 1000 ? `${size} ms` : `${Number((size / 1000).toFixed(3))} s`;
  return `Subtitles shown ${amount} ${ms > 0 ? "later" : "earlier"}`;
}
if (timing) {
  const stateEl = $("#timing-state strong");
  const nowEl = $("#timing-now");          // the summary line says what is active while the panel is closed
  const showNow = (ms) => { if (nowEl) nowEl.textContent = ms ? ` ${offsetWords(ms).replace(/^Subtitles shown/, "Shown")}` : ""; };
  const errorEl = $("#timing-error");
  const buttons = [...timing.querySelectorAll("[data-shift]")];
  let saved = Number(timing.dataset.offset) || 0;
  for (const button of buttons) {
    button.addEventListener("click", async () => {
      const shift = button.dataset.shift;
      const wanted = shift === "reset" ? 0 : Math.max(-MAX_OFFSET_MS, Math.min(MAX_OFFSET_MS, saved + Number(shift)));
      if (wanted === saved) { announce(offsetWords(saved)); return; }
      for (const b of buttons) b.disabled = true;
      errorEl.hidden = true;
      try {
        await fetchJSON(timing.dataset.url, { method: "PUT", body: { sub_offset_ms: wanted }, key: "offset", retries: 0 });
        saved = wanted;
        stateEl.textContent = offsetWords(saved);
        showNow(saved);
        const before = $("#cues [aria-current]")?.closest("li")?.dataset.seq;
        const read = await refreshCues();
        const now = $("#cues [aria-current]")?.closest("li");
        if (read && now && now.dataset.seq !== before) moveTo(Number(now.dataset.mid), { cues: false });
        announce(read ? offsetWords(saved) : `${offsetWords(saved)}. The lines could not be loaded.`);
      } catch (e) {
        stateEl.textContent = offsetWords(saved);       // back to the last saved value
        errorEl.textContent = e.message || "The timing was not saved.";
        errorEl.hidden = false;
        announce(errorEl.textContent);
      } finally {
        for (const b of buttons) b.disabled = false;
        button.focus();                  // the pressed button lost focus when it was disabled
      }
    });
  }
}

// back link: return to the exact results the person came from
try {
  const ref = new URL(document.referrer);
  const back = $("[data-back]");
  if (back && ref.origin === location.origin && /\/search$/.test(ref.pathname)) back.href = ref.href;
} catch { /* no usable referrer; the link goes to Search */ }

// ---- keyboard -----------------------------------------------------------------------------------------------------------
register("[", () => step(-1));
register("]", () => step(1));
register(",", () => moveTo(t - Math.round(1000 / fps)));
register(".", () => moveTo(t + Math.round(1000 / fps)));
register("Shift+,", () => moveTo(t - 1000));
register("Shift+.", () => moveTo(t + 1000));
for (const [key, id] of [["m", "act-meme"], ["s", "act-strip"], ["c", "act-clip"]]) {
  register(key, () => { location.assign($(`#${id}`).href); });
}

// ---- the bare frame: Copy, Share, Save, Copy link (the same output bar the builders use) -----------------------------
bar = initOutputBar($("[data-output]"), {
  getBlob: () => exportFrame(t),
  fileName: safeFileName(fileStem(name, t), "jpg"), mime: "image/jpeg",
  linkUrl: () => `${base}scene/${itemId}?t=${t}`,
});

if (bar.wants()) bar.prepare(exportFrame(t));

// the real frame rate, so a frame step is exactly one frame
fetchJSON(`${base}api/items/${itemId}/media`, { key: "item-media", retries: 0 })
  .then((facts) => { if (facts?.fps > 0) fps = facts.fps; })
  .catch(() => { /* the default of 24 stays */ });

img.addEventListener("error", () => { box.removeAttribute("aria-busy"); errorBox.hidden = false; });
