// The meme and strip builders. The form is the source of truth: every change reads the form, builds the request body
// (make-core.js) and asks the server to render it, debounced 250 ms, the previous request aborted (net.js key).
// The preview is the server's own render, shown as a blob URL; the old picture stays while a new one is on its way.

import { fetchBlob, fetchJSON } from "./net.js";
import { register } from "./keys.js";
import { announce } from "./ui.js";
import { initOutputBar } from "./share.js";
import {
  clampT, cueIndexAt, FRAME_MS, fileStem, followsLine, formatClock, memeBody, moveItem, nudgeBox, safeFileName, stepDelta, stripBody,
} from "./make-core.js";

const root = document.querySelector("[data-make]");
const form = document.getElementById("make-form");
const data = JSON.parse(document.getElementById("make-data").textContent);
const mode = root.dataset.make;
const base = document.body.dataset.root || "/";
const item = data.item;
const preview = document.getElementById("preview");
const stage = document.getElementById("stage");
const busy = document.getElementById("busy");
const notice = document.getElementById("make-notice");
const tInput = form.querySelector("[data-t]");
const DEBOUNCE_MS = 250;
let frameMs = FRAME_MS;       // replaced by the real frame length once the media facts arrive

let cues = data.cues.slice();
let t = data.t;
let timer = 0;
let inflight = null;          // the promise of the render in progress
let current = null;           // { blob, url } of the picture on screen
let dirty = false;            // the form changed since the picture on screen was made
let lineText = (cues[cueIndexAt(cues, t)] ?? {}).text ?? "";

for (const el of form.querySelectorAll("[data-nojs-only]")) el.hidden = true;
stage.tabIndex = -1;          // a place for focus to go when the control that had it is replaced

// --- reading the form ------------------------------------------------------------------------------------------

function readStyle() {
  return {
    uppercase: form.querySelector('[data-style="uppercase"]').checked,
    outline: Number(form.querySelector('[data-style="outline"]').value),
    font: form.querySelector('[data-style="font"]:checked')?.value ?? "anton",
  };
}

function readBox(fieldset) {
  const field = (selector) => fieldset.querySelector(selector);
  const name = (prefix) => field(`[name^="${prefix}-"]`);
  return {
    position: name("pos").value,
    x: Number(name("x").value),
    y: Number(name("y").value),
    text: field("[data-text]").value,
    size: Number(field("[data-size]").value),
    align: field('input[type="radio"]:checked')?.value ?? "center",
  };
}

const boxFieldsets = () => [...form.querySelectorAll("[data-box]")];

function readPanels() {
  return [...form.querySelectorAll("[data-panel]")].map((li) => ({
    t: Number(li.querySelector("[data-pt]").value),
    seq: li.querySelector("[data-pseq]").value === "" ? null : Number(li.querySelector("[data-pseq]").value),
    text: li.querySelector("[data-ptext]").value,
  }));
}

function body() {
  return mode === "meme"
    ? memeBody(item.id, t, boxFieldsets().map(readBox), readStyle())
    : stripBody(item.id, readPanels(), readStyle());
}

// --- rendering --------------------------------------------------------------------------------------------------

function showError(message) {
  notice.replaceChildren();
  if (!message) return;
  const box = document.createElement("div");
  box.className = "notice notice-danger";
  const text = document.createElement("div");
  text.className = "notice-body";
  const title = document.createElement("span");
  title.className = "notice-title";
  title.textContent = "The picture could not be made";
  const detail = document.createElement("span");
  detail.textContent = message;
  text.append(title, detail);
  const retry = document.createElement("button");
  retry.className = "btn btn-sm";
  retry.type = "button";
  retry.textContent = "Try again";
  retry.addEventListener("click", () => { stage.focus({ preventScroll: true }); renderNow(); });   // this button is about to go
  box.append(text, retry);
  notice.append(box);
}

function setBusy(on) {
  busy.hidden = !on;
  stage.setAttribute("aria-busy", on ? "true" : "false");
}

function show(blob) {
  const url = URL.createObjectURL(blob);
  const old = current?.url;
  current = { blob, url };
  preview.src = url;
  preview.alt = mode === "meme"
    ? `The meme at ${formatClock(t)}, with your text on it`
    : "The strip, with your captions on it";
  if (old) URL.revokeObjectURL(old);
  bar.update({ fileName: safeFileName(`${fileStem(item.title, t)}${mode === "strip" ? " strip" : ""}`, "jpg") });
  // Ready ahead of the tap, unless a newer edit has already made this picture out of date.
  if (!dirty && !timer) bar.prepare(blob);
}

function renderNow() {
  clearTimeout(timer);
  timer = 0;
  setBusy(true);
  showError("");
  dirty = false;
  const run = fetchBlob(`${base}api/${mode}`, { method: "POST", body: body(), key: "render" })
    .then((blob) => { show(blob); })
    .catch((error) => {
      if (error.aborted) return;
      dirty = true;
      showError(error.message);
    })
    .finally(() => { if (inflight === run) { inflight = null; setBusy(false); } });
  inflight = run;
  return run;
}

function schedule() {
  dirty = true;
  bar.invalidate();
  clearTimeout(timer);
  timer = setTimeout(renderNow, DEBOUNCE_MS);
}

/** The picture for Copy, Share, Save and Keep: waits for the render the latest edit asked for. */
async function latestBlob() {
  if (timer) await renderNow();
  else if (inflight) await inflight;
  else if (dirty || !current) await renderNow();
  return current?.blob ?? null;
}

preview.addEventListener("load", () => {
  if (preview.naturalWidth && preview.naturalHeight) {
    stage.style.setProperty("--ar", `${preview.naturalWidth} / ${preview.naturalHeight}`);
    stage.style.setProperty("--ar-n", String(preview.naturalWidth / preview.naturalHeight));
  }
});

const bar = initOutputBar(document.querySelector("[data-output]"), {
  getBlob: latestBlob,
  fileName: safeFileName(fileStem(item.title, t), "jpg"),
  mime: "image/jpeg",
  linkUrl: () => `${base}scene/${item.id}?t=${t}`,
  keepBody: () => ({ from: mode, ...body(), title: item.title }),
});

// --- cues -------------------------------------------------------------------------------------------------------

function mergeCues(more) {
  const bySeq = new Map(cues.map((c) => [c.seq, c]));
  for (const c of more) bySeq.set(c.seq, c);
  cues = [...bySeq.values()].sort((a, b) => a.seq - b.seq);
}

/** The line next to `seq` in `direction`, loading more lines when the page's window ran out. */
async function neighbour(seq, direction) {
  const find = () => cues.find((c) => c.seq === seq + direction);
  if (find()) return find();
  try {
    const more = await fetchJSON(`${base}api/items/${item.id}/cues?around=${Math.max(0, seq + direction)}&radius=12`, { key: "cues" });
    mergeCues(more.cues);
  } catch (error) {
    if (!error.aborted) announce(error.message);
  }
  return find() ?? null;
}

// --- form events ------------------------------------------------------------------------------------------------

form.addEventListener("input", (event) => {
  const target = event.target;
  if (target.matches('input[type="range"]')) {
    const out = form.querySelector(`output[for="${target.id}"]`);
    if (out) out.textContent = target.dataset.size !== undefined ? `${Number(target.value).toFixed(1)}x` : target.value;
  }
  schedule();
});
form.addEventListener("submit", (event) => { event.preventDefault(); renderNow(); });
form.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && event.target.matches('input[type="text"]')) {
    event.preventDefault();          // Enter in a caption must not send the page
    renderNow();
  }
});

// --- the moment -------------------------------------------------------------------------------------------------

function setMoment(next, line) {
  t = clampT(next, item.duration_ms);
  tInput.value = String(t);
  for (const el of document.querySelectorAll("[data-tc]")) el.textContent = formatClock(t);
  try {
    const url = new URL(window.location.href);
    url.searchParams.set("item", String(item.id));
    url.searchParams.set("t", String(t));
    window.history.replaceState(null, "", url);
  } catch { /* the address stays as it was */ }
  if (line !== undefined) {
    const bottom = boxFieldsets().find((f) => readBox(f).position === "bottom");
    const field = bottom?.querySelector("[data-text]");
    if (field && followsLine(field.value, lineText)) field.value = line;
    lineText = line;
  }
  announce(`Moment ${formatClock(t)}`);
  schedule();
}

async function stepLine(direction) {
  const index = cueIndexAt(cues, t);
  const from = index >= 0 ? cues[index] : cues.filter((c) => (direction > 0 ? c.start_ms <= t : c.start_ms < t)).at(-1);
  if (!from) { announce("There is no line there."); return; }
  const next = await neighbour(from.seq, direction);
  if (!next) { announce(direction > 0 ? "That is the last line." : "That is the first line."); return; }
  setMoment(next.start_ms, next.text);
}

function stepTime(delta) {
  setMoment(t + delta);
}

// the real frame length, so a frame step is exactly one frame (the meme and strip builders share it)
if (mode === "meme" || mode === "strip") {
  fetchJSON(`${base}api/items/${item.id}/media`, { key: "item-media", retries: 0 })
    .then((facts) => { if (facts?.frame_ms > 0) frameMs = Math.round(facts.frame_ms); })
    .catch(() => { /* the default of one 24th of a second stays */ });
}

if (mode === "meme") {
  for (const link of document.querySelectorAll("[data-nudge]")) {
    link.addEventListener("click", (event) => {
      event.preventDefault();
      const kind = link.dataset.nudge;
      if (kind === "prev-line") stepLine(-1);
      else if (kind === "next-line") stepLine(1);
      else stepTime(stepDelta(Number(kind), frameMs));
    });
  }
  register(",", () => stepTime(-frameMs));
  register(".", () => stepTime(frameMs));
  register("Shift+,", () => stepTime(-1000));
  register("Shift+.", () => stepTime(1000));
  register("[", () => stepLine(-1));
  register("]", () => stepLine(1));
}

// --- renumbering copies of a template ---------------------------------------------------------------------------

let counter = 100;
function numbered(templateId) {
  const copy = document.getElementById(templateId).content.cloneNode(true);
  const n = counter++;
  for (const el of copy.querySelectorAll("*")) {
    for (const attr of ["id", "name", "for", "aria-labelledby"]) {
      const value = el.getAttribute(attr);
      if (value?.includes("__N__")) el.setAttribute(attr, value.replaceAll("__N__", String(n)));
    }
  }
  return copy;
}

// --- meme: free text boxes and their markers ----------------------------------------------------------------

const markers = new Map();           // fieldset -> marker button

function relabelBoxes() {
  let n = 0;
  for (const set of boxFieldsets()) {
    if (readBox(set).position !== "custom") continue;
    n += 1;
    set.querySelector("[data-legend]").textContent = `Text box ${n}`;
    const marker = markers.get(set);
    if (marker) marker.setAttribute("aria-label", `Move text box ${n}. Drag, or use the arrow keys.`);
  }
}

function placeMarker(set) {
  const marker = markers.get(set);
  if (!marker) return;
  const box = readBox(set);
  marker.style.setProperty("--x", String(box.x));
  marker.style.setProperty("--y", String(box.y));
}

function moveBoxTo(set, x, y) {
  set.querySelector('[name^="x-"]').value = String(Math.round(x * 1000) / 1000);
  set.querySelector('[name^="y-"]').value = String(Math.round(y * 1000) / 1000);
  placeMarker(set);
  schedule();
}

function addMarker(set) {
  const marker = document.createElement("button");
  marker.type = "button";
  marker.className = "marker";
  marker.textContent = "T";
  markers.set(set, marker);
  document.getElementById("markers").append(marker);
  placeMarker(set);
  marker.addEventListener("pointerdown", (event) => {
    marker.setPointerCapture(event.pointerId);
    marker.dataset.dragging = "true";
    event.preventDefault();
  });
  marker.addEventListener("pointermove", (event) => {
    if (marker.dataset.dragging !== "true") return;
    const rect = stage.getBoundingClientRect();
    const x = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
    const y = Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height));
    moveBoxTo(set, x, y);
  });
  const stop = () => { delete marker.dataset.dragging; };
  marker.addEventListener("pointerup", stop);
  marker.addEventListener("pointercancel", stop);
  marker.addEventListener("keydown", (event) => {
    const dir = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
    if (!dir) return;
    event.preventDefault();
    const next = nudgeBox(readBox(set), dir[0], dir[1], event.shiftKey ? 0.05 : 0.01);
    moveBoxTo(set, next.x, next.y);
  });
  marker.addEventListener("focus", () => set.classList.add("is-active"));
  marker.addEventListener("blur", () => set.classList.remove("is-active"));
}

function wireRemove(set) {
  set.querySelector("[data-remove-box]")?.addEventListener("click", () => {
    markers.get(set)?.remove();
    markers.delete(set);
    set.remove();
    relabelBoxes();
    updateAddState();
    announce("Text removed");
    document.getElementById("add-box").focus();
    schedule();
  });
}

function updateAddState() {
  const add = document.getElementById("add-box");
  if (!add) return;
  const full = boxFieldsets().length >= Number(add.dataset.max);
  add.disabled = full;
  add.title = full ? "That is the most text boxes one picture can have." : "";
}

if (mode === "meme") {
  const add = document.getElementById("add-box");
  add.hidden = false;
  for (const set of boxFieldsets()) { wireRemove(set); if (readBox(set).position === "custom") addMarker(set); }
  add.addEventListener("click", () => {
    if (boxFieldsets().length >= Number(add.dataset.max)) return;
    const copy = numbered("box-template");
    const set = copy.querySelector("[data-box]");
    document.getElementById("boxes").append(copy);
    wireRemove(set);
    addMarker(set);
    relabelBoxes();
    updateAddState();
    set.querySelector("[data-text]").focus();
    announce("Text box added. Type the words, then drag its marker on the picture.");
  });
  relabelBoxes();
  updateAddState();
}

// --- strip: panels ------------------------------------------------------------------------------------------

const list = document.getElementById("panels");

function framePicture(li) {
  const at = Number(li.querySelector("[data-pt]").value);
  li.querySelector("img").src = `${base}api/frame?item=${item.id}&t=${at}&h=240`;
  li.querySelector("[data-ptc]").textContent = formatClock(at);
}

function refreshPanels(focusEl) {
  const items = [...list.querySelectorAll("[data-panel]")];
  items.forEach((li, i) => {
    li.querySelector("[data-pn]").textContent = String(i + 1);
    li.querySelector("[data-up]").disabled = i === 0;
    li.querySelector("[data-down]").disabled = i === items.length - 1;
    li.querySelector("[data-remove]").disabled = items.length <= data.limits.strip_panels.min;
  });
  const add = [document.getElementById("add-before"), document.getElementById("add-after")];
  for (const button of add) button.disabled = items.length >= data.limits.strip_panels.max;
  if (focusEl && !focusEl.disabled) focusEl.focus();
}

function wirePanel(li) {
  li.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button || !li.contains(button)) return;
    const items = [...list.querySelectorAll("[data-panel]")];
    const index = items.indexOf(li);
    if (button.dataset.step !== undefined) {
      const at = clampT(Number(li.querySelector("[data-pt]").value) + stepDelta(Number(button.dataset.step), frameMs), item.duration_ms);
      li.querySelector("[data-pt]").value = String(at);
      framePicture(li);
      schedule();
    } else if (button.hasAttribute("data-up") || button.hasAttribute("data-down")) {
      const direction = button.hasAttribute("data-up") ? -1 : 1;
      const order = moveItem(items, index, direction);
      list.replaceChildren(...order);
      refreshPanels(button);
      if (button.disabled) li.querySelector(direction < 0 ? "[data-down]" : "[data-up]").focus();
      announce(`Panel moved to position ${index + direction + 1} of ${items.length}`);
      schedule();
    } else if (button.hasAttribute("data-remove")) {
      if (items.length <= data.limits.strip_panels.min) return;
      const next = items[index + 1] ?? items[index - 1];
      li.remove();
      refreshPanels(next.querySelector("[data-ptext]"));
      announce("Panel removed");
      schedule();
    }
  });
}

async function addPanel(direction) {
  const items = [...list.querySelectorAll("[data-panel]")];
  if (items.length >= data.limits.strip_panels.max) return;
  const edge = readPanels()[direction < 0 ? 0 : items.length - 1];
  let target = null;
  if (edge.seq !== null) target = await neighbour(edge.seq, direction);
  if (!target) { announce(direction < 0 ? "There is no line before this one." : "There is no line after this one."); return; }
  const li = numbered("panel-template").querySelector("[data-panel]");
  li.querySelector("[data-ptext]").value = target.text;
  li.querySelector("[data-pseq]").value = String(target.seq);
  li.querySelector("[data-pt]").value = String(target.start_ms + Math.floor((target.end_ms - target.start_ms) / 3));
  wirePanel(li);
  if (direction < 0) list.prepend(li); else list.append(li);
  framePicture(li);
  refreshPanels(li.querySelector("[data-ptext]"));
  announce(direction < 0 ? "Added the line before" : "Added the line after");
  schedule();
}

if (mode === "strip") {
  for (const li of list.querySelectorAll("[data-panel]")) wirePanel(li);
  document.getElementById("add-before").hidden = false;
  document.getElementById("add-after").hidden = false;
  document.getElementById("add-before").addEventListener("click", () => addPanel(-1));
  document.getElementById("add-after").addEventListener("click", () => addPanel(1));
  refreshPanels();
}

renderNow();
