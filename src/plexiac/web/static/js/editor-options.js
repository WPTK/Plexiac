// The Options sheet: Caption (Top or Bottom), Size (Small, Medium, Large), File and Captions (GIF mode only: GIF or Video
// with sound; One or Each line), Subtitle timing and Black bars. Nothing opens inside
// it. Position and size are remembered on this device (localStorage inside try/catch; the page works without it).
// Timing is kept on the server per title: each press of Earlier or Later moves the lines by 0.25 s.

import { fetchJSON } from "./net.js";
import { announce } from "./ui.js";
import { clamp, shiftWords } from "./make-core.js";

const KEY = "plexiac.editor";
const LIMIT_MS = 600000;

export function remembered() {
  try {
    const value = JSON.parse(localStorage.getItem(KEY) ?? "{}");
    return value && typeof value === "object" ? value : {};
  } catch { return {}; }
}

function remember(values) {
  try { localStorage.setItem(KEY, JSON.stringify({ ...remembered(), ...values })); } catch { /* no storage: fine */ }
}

export function createOptions({ sheet, itemId, href, position, size, file, follow, offsetMs, onChange, onShift, onCrop }) {
  const state = { position, size, file, follow, offsetMs };
  const output = sheet.querySelector("#shift");
  const problem = sheet.querySelector("#timing-error");
  let queue = Promise.resolve();

  function paint() {
    for (const group of sheet.querySelectorAll("[data-opt]")) {
      for (const b of group.querySelectorAll("button")) b.setAttribute("aria-pressed", String(b.dataset.value === state[group.dataset.opt]));
    }
    output.hidden = state.offsetMs === 0;
    output.textContent = shiftWords(state.offsetMs);
  }

  async function setOffset(next) {
    const wanted = clamp(next, -LIMIT_MS, LIMIT_MS);
    if (wanted === state.offsetMs) return;
    const previous = state.offsetMs;
    try {
      await fetchJSON(href(`/api/items/${itemId}/offset`), { method: "PUT", body: { sub_offset_ms: wanted }, retries: 1 });
    } catch {
      problem.textContent = "Couldn't change the timing";
      problem.hidden = false;
      announce("Couldn't change the timing");
      return;
    }
    problem.hidden = true;
    state.offsetMs = wanted;
    paint();
    onShift(wanted - previous);
    announce(`Subtitle timing ${shiftWords(wanted)}`);
  }

  const bars = sheet.querySelector("#bars");
  const BARS_WORDS = { cropped: "Cropped", uncropped: "Not cropped", off: "Off in Settings", unknown: "" };

  function paintBars(answer) {
    bars.textContent = BARS_WORDS[answer.state] ?? "";
    bars.hidden = !bars.textContent;
  }

  async function setCrop(mode) {
    const buttons = [...sheet.querySelectorAll("[data-crop]")];
    const focused = buttons.find((b) => b === document.activeElement);
    for (const b of buttons) b.disabled = true;   // detection takes a while: no second press queues behind the first
    try {
      const answer = await fetchJSON(href(`/api/items/${itemId}/crop`), { method: "PUT", body: { mode }, retries: 0, key: "crop" });
      problem.hidden = true;
      paintBars(answer);
      onCrop();
    } catch {
      problem.textContent = "Couldn't change black bars";
      problem.hidden = false;
      announce("Couldn't change black bars");
    } finally {
      for (const b of buttons) b.disabled = false;
      focused?.focus();
    }
  }

  fetchJSON(href(`/api/items/${itemId}/crop`), { key: "crop-state" }).then(paintBars, () => { /* no status: the buttons still work */ });

  sheet.addEventListener("click", (event) => {
    const button = event.target instanceof Element ? event.target.closest("button") : null;
    if (!button) return;
    const group = button.closest("[data-opt]");
    if (group) {
      state[group.dataset.opt] = button.dataset.value;
      remember({ [group.dataset.opt]: button.dataset.value });
      paint();
      onChange({ position: state.position, size: state.size, file: state.file, follow: state.follow });
    } else if (button.dataset.crop) {
      queue = queue.then(() => setCrop(button.dataset.crop));
    } else if (button.dataset.shift !== undefined) {
      const amount = Number(button.dataset.shift);
      queue = queue.then(() => setOffset(amount === 0 ? 0 : state.offsetMs + amount));   // presses are answered in order
    }
  });

  paint();
  return {
    get position() { return state.position; },
    get size() { return state.size; },
    get file() { return state.file; },
    get follow() { return state.follow; },
    /** Rows that belong to one mode (data-only="gif") show only in it. */
    showFor(mode) {
      for (const row of sheet.querySelectorAll("[data-only]")) row.hidden = row.dataset.only !== mode;
    },
  };
}

