// The clip builder: pick lines, fine tune the ends, check the length against the cap, make the clip, play it.

import { fetchJSON } from "./net.js";
import { announce, modalOpen } from "./ui.js";
import { initOutputBar } from "./share.js";
import {
  NUDGE_MS, capCheck, clamp, clipBody, coveredLines, fileStem, formatBytes, formatClock, formatLength, safeFileName,
} from "./make-core.js";

const form = document.getElementById("make-form");
const data = JSON.parse(document.getElementById("make-data").textContent);
const base = document.body.dataset.root || "/";
const item = data.item;
const caps = data.limits.clip_max_s;
const presets = new Map(data.limits.presets.map((p) => [p.name, p]));
const $ = (id) => document.getElementById(id);
const FORMAT_HELP = {
  mp4: "Smallest and sharpest. Plays almost everywhere, with no sound.",
  webp: "Loops like a picture in most chat apps. Larger than MP4.",
  gif: "Works everywhere, including old apps. The largest and roughest.",
};
const MIME = { mp4: "video/mp4", webp: "image/webp", gif: "image/gif" };

let cues = data.cues.slice();
let start = data.start;
let end = data.end;
let result = null;               // { blob, url, format }
let controller = null;           // the running render's AbortController
let clock = 0;
let filmTimer = 0;

const format = () => form.querySelector('input[name="format"]:checked').value;
const preset = () => $("preset").value;
const captionsOn = () => $("captions").checked;

function readStyle() {
  return {
    uppercase: form.querySelector('[data-style="uppercase"]').checked,
    outline: Number(form.querySelector('[data-style="outline"]').value),
    font: form.querySelector('[data-style="font"]:checked')?.value ?? "anton",
  };
}

function readBoxes() {
  return [...form.querySelectorAll("[data-box]")].map((set) => {
    const name = (p) => set.querySelector(`[name^="${p}-"]`);
    return {
      position: name("pos").value, x: Number(name("x").value), y: Number(name("y").value),
      text: set.querySelector("[data-text]").value, size: Number(set.querySelector("[data-size]").value),
      align: set.querySelector('input[type="radio"]:checked')?.value ?? "center",
    };
  });
}

function body() {
  return clipBody(item.id, start, end, format(), preset(), readBoxes(), readStyle(), captionsOn());
}

// --- lines and the length readout -------------------------------------------------------------------------------

function mergeCues(more) {
  const bySeq = new Map(cues.map((c) => [c.seq, c]));
  for (const c of more) bySeq.set(c.seq, c);
  cues = [...bySeq.values()].sort((a, b) => a.seq - b.seq);
}

async function loadAround(seq) {
  try {
    mergeCues((await fetchJSON(`${base}api/items/${item.id}/cues?around=${Math.max(0, seq)}&radius=30`, { key: "cues" })).cues);
  } catch (error) {
    if (!error.aborted) announce(error.message);
  }
}

const before = () => cues.filter((c) => c.end_ms <= start + 1).at(-1) ?? null;
const after = () => cues.find((c) => c.start_ms >= end - 1) ?? null;

function refresh() {
  const covered = coveredLines(cues, start, end);
  const list = $("lines");
  list.replaceChildren();
  if (covered.length === 0) {
    const li = document.createElement("li");
    li.className = "muted";
    li.textContent = "No spoken lines here. Add a line, or make a silent clip.";
    list.append(li);
  }
  for (const c of covered) {
    const li = document.createElement("li");
    const tc = document.createElement("span");
    tc.className = "tc";
    tc.textContent = formatClock(c.start_ms);
    const text = document.createElement("span");
    text.dir = "auto";
    text.textContent = c.text;
    li.append(tc, text);
    list.append(li);
  }
  const f = format();
  const check = capCheck(start, end, caps[f], f);
  $("length-text").textContent = `${formatLength(Math.max(0, check.length_ms))} of ${caps[f]} seconds`;
  const bar = $("length-bar");
  bar.max = caps[f];
  bar.value = clamp(check.length_ms / 1000, 0, caps[f]);
  $("cap-notice").hidden = !check.over;
  $("cap-reason").textContent = check.message;
  $("make-clip").disabled = check.over || controller !== null;
  form.querySelector('[data-act="drop-first"]').disabled = covered.length <= 1;
  form.querySelector('[data-act="drop-last"]').disabled = covered.length <= 1;
  form.querySelector('[data-act="add-before"]').disabled = !before() && start <= 0;
  form.querySelector('[data-act="add-after"]').disabled = !after() && end >= item.duration_ms;
  const range = `${formatClock(start, true)} to ${formatClock(end, true)}`;
  document.querySelector("[data-range-clock]").textContent = range;
  document.querySelector("[data-start-clock]").textContent = formatClock(start, true);
  document.querySelector("[data-end-clock]").textContent = formatClock(end, true);
  $("preview").src = `${base}api/frame?item=${item.id}&t=${Math.max(0, start)}`;
  clearTimeout(filmTimer);
  filmTimer = setTimeout(filmstrip, 400);
  try {
    const url = new URL(window.location.href);
    url.searchParams.set("item", String(item.id));
    url.searchParams.set("start", String(start));
    url.searchParams.set("end", String(end));
    window.history.replaceState(null, "", url);
  } catch { /* the address stays as it was */ }
}

async function filmstrip() {
  const length = Math.max(1000, end - start);
  const span = Math.min(120000, Math.round(length * 1.5 + 2000));
  try {
    const frames = await fetchJSON(
      `${base}api/strip?item=${item.id}&t=${Math.round((start + end) / 2)}&span=${span}&count=9&h=120`, { key: "film" });
    const list = $("filmstrip-frames");
    list.replaceChildren();
    for (const frame of frames) {
      const li = document.createElement("li");
      const img = document.createElement("img");
      img.src = `${base}${frame.url.replace(/^\//, "")}`;
      img.alt = "";
      img.width = 160;
      img.height = 90;
      img.decoding = "async";
      li.title = formatClock(frame.t);
      li.append(img);
      list.append(li);
    }
    const lo = frames[0]?.t ?? start;
    const hi = frames.at(-1)?.t ?? end;
    const width = Math.max(1, hi - lo);
    const strip = $("filmstrip");
    strip.style.setProperty("--from", String(clamp((start - lo) / width, 0, 1)));
    strip.style.setProperty("--to", String(clamp((end - lo) / width, 0, 1)));
    $("film-note").textContent = `The shaded part is the clip. The pictures run from ${formatClock(lo)} to ${formatClock(hi)}.`;
  } catch (error) {
    if (!error.aborted) $("film-note").textContent = "The preview pictures could not be loaded.";
  }
}

// --- choosing lines ---------------------------------------------------------------------------------------------

async function act(name) {
  const covered = coveredLines(cues, start, end);
  if (name === "add-before") {
    let line = before();
    if (!line && cues.length) { await loadAround((cues[0]?.seq ?? 1) - 1); line = before(); }
    if (!line) { announce("There is no earlier line."); return; }
    start = line.start_ms;
  } else if (name === "add-after") {
    let line = after();
    if (!line && cues.length) { await loadAround((cues.at(-1)?.seq ?? 0) + 1); line = after(); }
    if (!line) { announce("There is no later line."); return; }
    end = Math.min(line.end_ms, item.duration_ms || line.end_ms);
  } else if (name === "drop-first" && covered.length > 1) {
    start = covered[1].start_ms;
  } else if (name === "drop-last" && covered.length > 1) {
    end = covered.at(-2).end_ms;
  }
  refresh();
  announce(`Clip is now ${formatLength(end - start)}`);
}

for (const name of ["add-before", "add-after", "drop-first", "drop-last"]) {
  form.querySelector(`[data-act="${name}"]`).addEventListener("click", () => act(name));
}
for (const button of form.querySelectorAll("[data-nudge]")) {
  button.addEventListener("click", () => {
    const delta = Number(button.dataset.ms) || NUDGE_MS;
    if (button.dataset.nudge === "start") start = clamp(start + delta, 0, end - 100);
    else end = clamp(end + delta, start + 100, item.duration_ms || end + delta);
    refresh();
  });
}

form.addEventListener("change", (event) => {
  if (event.target.matches('input[name="format"]')) $("format-help").textContent = FORMAT_HELP[format()];
  if (event.target.id === "captions") $("caption-fields").hidden = !captionsOn();
  refresh();
});
form.addEventListener("input", (event) => {
  if (event.target.matches('input[type="range"]')) {
    const out = form.querySelector(`output[for="${event.target.id}"]`);
    if (out) out.textContent = event.target.dataset.size !== undefined ? `${Number(event.target.value).toFixed(1)}x` : event.target.value;
  }
});
form.addEventListener("submit", (event) => { event.preventDefault(); makeClip(); });
form.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.ctrlKey && !event.metaKey && event.target.matches('input[type="text"]')) {
    event.preventDefault();          // Enter in a caption must not send the page
  }
});

// --- making the clip --------------------------------------------------------------------------------------------

function showNotice(title, message, kind = "danger", retry = false) {
  const host = $("make-notice");
  host.replaceChildren();
  if (!title) return;
  const box = document.createElement("div");
  box.className = `notice notice-${kind}`;
  const inner = document.createElement("div");
  inner.className = "notice-body";
  const strong = document.createElement("span");
  strong.className = "notice-title";
  strong.textContent = title;
  const detail = document.createElement("span");
  detail.textContent = message;
  inner.append(strong, detail);
  box.append(inner);
  if (retry) {
    const again = document.createElement("button");
    again.type = "button";
    again.className = "btn btn-sm";
    again.textContent = "Try again";
    again.addEventListener("click", makeClip);
    box.append(again);
  }
  host.append(box);
  // Keep the notice clear of the bottom bar: the page's scroll padding already leaves room for it.
  host.scrollIntoView?.({ block: "nearest" });
}

function setRunning(on) {
  const hadFocus = document.activeElement === $("make-clip") || document.activeElement === $("cancel-clip");
  $("make-clip").setAttribute("aria-busy", on ? "true" : "false");
  $("cancel-clip").hidden = !on;
  $("make-progress").hidden = !on;
  clearInterval(clock);
  if (on) {
    const began = Date.now();
    $("make-elapsed").textContent = "0 s";
    clock = setInterval(() => { $("make-elapsed").textContent = `${Math.floor((Date.now() - began) / 1000)} s`; }, 1000);
  }
  refresh();
  // The focused button is disabled or hidden by now: Cancel takes focus while a render runs, the make button gets it back.
  if (hadFocus) (on ? $("cancel-clip") : $("make-clip")).focus();
}

function note(kind, title, text) {
  const box = document.createElement("div");
  box.className = `notice notice-${kind}`;
  const inner = document.createElement("div");
  inner.className = "notice-body";
  const strong = document.createElement("span");
  strong.className = "notice-title";
  strong.textContent = title;
  const detail = document.createElement("span");
  detail.textContent = text;
  inner.append(strong, detail);
  box.append(inner);
  $("result-notes").append(box);
}

async function makeClip() {
  if (controller) return;
  const check = capCheck(start, end, caps[format()], format());
  if (check.over) { showNotice("This clip is too long", check.message, "warn"); return; }
  controller = new AbortController();
  const mine = controller;
  const requested = body();        // what this render is made from: the result keeps it, the form may move on
  showNotice("");
  setRunning(true);
  announce("Making the clip");
  try {
    let response;
    try {
      response = await fetch(`${base}api/clip`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(requested), signal: mine.signal,
      });
    } catch (error) {
      if (mine.signal.aborted) throw Object.assign(new Error("Cancelled"), { aborted: true });
      throw new Error("Could not reach Plexiac. Check that it is running, then try again.");
    }
    if (!response.ok) {
      let message = response.status === 429 ? "Plexiac is busy making other pictures. Try again in a moment." : "The clip could not be made. Try again.";
      try { message = (await response.json()).error || message; } catch { /* not JSON */ }
      throw new Error(message);
    }
    const blob = await response.blob();
    showResult(blob, requested, {
      attempts: Number(response.headers.get("X-Plexiac-Attempts") || 1),
      over: response.headers.get("X-Plexiac-Over-Budget") === "1",
      approximate: response.headers.get("X-Plexiac-Approximate-Colour") === "1",
    });
  } catch (error) {
    if (error.aborted) {
      showNotice("Cancelled", result ? "No new clip was made. The clip below is the earlier one." : "No clip was made.", "info");
      announce("Cancelled");
    } else {
      showNotice("The clip could not be made", error.message, "danger", true);
      announce("The clip could not be made");
    }
  } finally {
    controller = null;
    setRunning(false);
  }
}

const bar = initOutputBar(document.querySelector("[data-output]"), {
  getBlob: async () => result?.blob ?? null,
  fileName: safeFileName(fileStem(item.title, start), "mp4"),
  mime: "video/mp4",
  animated: true,
  linkUrl: () => `${base}scene/${item.id}?t=${result?.made.start ?? start}`,
  keepBody: () => ({ from: "clip", ...result.made, title: item.title }),     // the clip on screen, not the form
});

function showResult(blob, requested, facts) {
  if (result) URL.revokeObjectURL(result.url);
  const type = blob.type || MIME[requested.format];
  result = { blob, url: URL.createObjectURL(blob), format: requested.format, made: requested };
  const media = $("result-media");
  media.replaceChildren();
  let element;
  if (type === "video/mp4") {
    element = document.createElement("video");
    element.controls = true;
    element.loop = true;
    element.muted = true;
    element.playsInline = true;
    element.setAttribute("aria-label", "The finished clip");
  } else {
    element = document.createElement("img");
    element.alt = "The finished clip";
  }
  element.className = "result-el";
  element.src = result.url;
  media.append(element);
  const budget = presets.get(requested.preset)?.budget_bytes;
  const bits = [formatBytes(blob.size), formatLength(requested.end - requested.start), requested.format.toUpperCase()];
  if (facts.attempts > 1) bits.push(`${facts.attempts} tries to fit the size`);
  $("result-facts").textContent = bits.join("  ·  ");
  $("result-notes").replaceChildren();
  if (facts.over || (budget && blob.size > budget)) {
    note("warn", "Larger than the size you chose",
      `This file is ${formatBytes(blob.size)} and ${presets.get(requested.preset)?.label ?? "that size"} allows ${budget ? formatBytes(budget) : "less"}. Try a shorter clip, a smaller size, or MP4.`);
  }
  if (facts.approximate) note("info", "Colours are approximate", "This video uses a colour format that cannot be matched exactly, so the colours may look a little off.");
  $("result").hidden = false;
  bar.update({ fileName: safeFileName(fileStem(item.title, requested.start), requested.format), mime: type, animated: true });
  bar.prepare(blob);
  announce(`The clip is ready, ${formatBytes(blob.size)}`);
  element.scrollIntoView?.({ block: "nearest", behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
}

$("make-clip").addEventListener("click", makeClip);
$("cancel-clip").addEventListener("click", () => controller?.abort());

document.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    if (!$("make-clip").disabled) makeClip();
  } else if (event.key === "Escape" && controller && !modalOpen() && !document.querySelector("dialog[open]")) {
    event.preventDefault();
    controller.abort();
  }
});

refresh();
