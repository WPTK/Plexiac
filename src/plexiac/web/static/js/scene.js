// The scene page: one picture, the lines around it, and buttons to move. Everything is also a plain link, so this
// file only makes moving feel immediate.
//   t is milliseconds into the item. Moving shows a quick keyframe preview first, then the accurate frame once the
//   person stops; every new request aborts the previous one (net.js keys).

import { fetchBlob, fetchText } from "./net.js";
import { register } from "./keys.js";
import { announce } from "./ui.js";

const $ = (sel, root = document) => root.querySelector(sel);
const scene = $("#scene");
if (!scene) throw new Error("scene markup missing");
const itemId = scene.dataset.item;
const frameUrl = scene.dataset.frameUrl;
const cuesUrl = scene.dataset.cuesUrl;
const duration = Number(scene.dataset.duration) || 0;
const fps = Number(scene.dataset.fps) || 24;      // shortcut: the item's real frame rate is not in the API yet; 24 is used
const img = $("#frame");
const box = $("#frame-box");
const errorBox = $("#frame-error");
const tcEl = $("#scene-tc");
const name = scene.dataset.name || "frame";

let t = Number(scene.dataset.t) || 0;
let accurateTimer = 0;
let accurateBlob = null;      // the accurate picture for the current t, for Copy / Share / Save
let shownUrl = null;
let cueRange = currentRange();

const clamp = (ms) => Math.max(0, duration ? Math.min(ms, Math.max(0, duration - 1)) : ms);
function tc(ms) {
  const s = Math.floor(ms / 1000), h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, sec = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
}
const frameSrc = (ms, extra) => `${frameUrl}?item=${itemId}&t=${ms}${extra}`;

function show(blob) {
  const url = URL.createObjectURL(blob);
  img.src = url;
  if (shownUrl) URL.revokeObjectURL(shownUrl);
  shownUrl = url;
}

async function loadFrame(ms) {
  accurateBlob = null;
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
      accurateBlob = blob;
      show(blob);
      box.removeAttribute("aria-busy");
    } catch (e) {
      if (e.aborted) return;
      box.removeAttribute("aria-busy");
      errorBox.textContent = `${e.message} The picture could not be made.`;
      errorBox.hidden = false;
    }
  }, 220);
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
  const save = $('[data-frame-act="save"]');
  save.download = `${name} ${tc(t)}.jpg`.replace(/[\\/:*?"<>|]/g, "-");
  save.href = frameSrc(t, "");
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
  } catch (e) {
    if (!e.aborted) announce("The lines could not be loaded.");
  }
}

function moveTo(ms, { cues = true } = {}) {
  ms = clamp(ms);
  if (ms === t) return;
  t = ms;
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

// ---- the bare frame: Copy, Share, Save ---------------------------------------------------------------------------
// shortcut: a small local copy of the sharing rules; switch to static/js/share.js when that file lands.
const bar = $("#frame-actions");
const canCopy = window.isSecureContext && !!navigator.clipboard?.write && "ClipboardItem" in window;
$('[data-frame-act="copy"]').hidden = !canCopy;
$("#copy-hint").hidden = canCopy;
const sampleFile = new File([new Blob()], "x.jpg", { type: "image/jpeg" });
$('[data-frame-act="share"]').hidden = !(navigator.canShare && navigator.canShare({ files: [sampleFile] }));

async function fullFrame() {
  return accurateBlob ?? fetchBlob(frameSrc(t, ""), { key: "frame-export" });
}
async function toPng(blob) {
  const bitmap = await createImageBitmap(blob);
  const canvas = document.createElement("canvas");
  canvas.width = bitmap.width;
  canvas.height = bitmap.height;
  canvas.getContext("2d").drawImage(bitmap, 0, 0);
  return new Promise((resolve, reject) => canvas.toBlob((b) => (b ? resolve(b) : reject(new Error("no image"))), "image/png"));
}
function flash(button, state, message) {
  button.dataset.state = state;
  announce(message);
  setTimeout(() => { delete button.dataset.state; }, 2000);
}
bar.addEventListener("click", async (event) => {
  const button = event.target instanceof Element ? event.target.closest("button[data-frame-act]") : null;
  if (!button) return;
  const act = button.dataset.frameAct;
  button.setAttribute("aria-busy", "true");
  try {
    if (act === "copy") {
      await navigator.clipboard.write([new ClipboardItem({ "image/png": fullFrame().then(toPng) })]);
      flash(button, "ok", "Picture copied.");
    } else if (act === "share") {
      const file = new File([await fullFrame()], `${name} ${tc(t)}.jpg`, { type: "image/jpeg" });
      await navigator.share({ files: [file] });
      flash(button, "ok", "Shared.");
    }
  } catch (e) {
    if (e?.name !== "AbortError") flash(button, "error", "That did not work. Use Save instead.");
  } finally {
    button.removeAttribute("aria-busy");
  }
});

img.addEventListener("error", () => { box.removeAttribute("aria-busy"); errorBox.hidden = false; });
