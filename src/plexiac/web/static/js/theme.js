// The appearance sheet: mode (System, Light, Dark), colour theme and results layout, with live preview.
//
// Data model for the mode, as the platform guide describes it:
//   System = no stored value, <meta name="color-scheme"> says "light dark"
//   Light / Dark = stored literally in localStorage["color-scheme"]
// A stored value is never removed because the system happens to match it. The tiny inline script in <head> applies
// the stored values before first paint; this module only runs the sheet and keeps other tabs in step.

import { fetchJSON } from "./net.js";
import { announce, openDialog } from "./ui.js";
import { setShortcuts, shortcutsEnabled } from "./keys.js";

const KEY = { mode: "color-scheme", theme: "plexiac.theme", layout: "plexiac.layout" };
const root = document.documentElement;
// Page elements are looked up when they are needed and listeners sit on `document`, so replacing the body can never
// leave this module holding a detached element.
const meta = () => document.querySelector('meta[name="color-scheme"]');
const form = () => document.getElementById("appearance-form");
const dark = matchMedia("(prefers-color-scheme: dark)");

function read(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}
function write(key, value) {
  try {
    if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, value);
  } catch { /* blocked storage: the choice still applies to this page */ }
}

export function currentMode() {
  const stored = read(KEY.mode);
  return stored === "light" || stored === "dark" ? stored : "system";
}

export function setMode(mode) {
  if (mode === "system") {
    write(KEY.mode, null);
    if (meta()) meta().content = "light dark";
  } else {
    write(KEY.mode, mode);
    if (meta()) meta().content = mode;
  }
}

export function setTheme(id) { root.dataset.theme = id; write(KEY.theme, id); }
export function setLayout(id) { root.dataset.layout = id; write(KEY.layout, id); }

function syncForm() {
  const f = form();
  if (!f) return;
  const set = (name, value) => {
    const input = f.querySelector(`input[name="${name}"][value="${CSS.escape(value ?? "")}"]`);
    if (input) input.checked = true;
  };
  set("mode", currentMode());
  set("theme", root.dataset.theme);
  set("layout", root.dataset.layout);
  const shortcuts = f.elements.shortcuts;
  if (shortcuts) shortcuts.checked = shortcutsEnabled();
  const help = f.querySelector("[data-system-help]");
  if (help) help.textContent = `System follows this device, which is ${dark.matches ? "dark" : "light"} right now, and changes with it.`;
}

// Follow another tab, and a mode pinned elsewhere.
window.addEventListener("storage", (event) => {
  if (event.key === KEY.mode || event.key === null) {
    if (meta()) meta().content = currentMode() === "system" ? "light dark" : currentMode();
  }
  if (event.key === KEY.theme && event.newValue) root.dataset.theme = event.newValue;
  if (event.key === KEY.layout && event.newValue) root.dataset.layout = event.newValue;
  syncForm();
});
dark.addEventListener("change", syncForm);

// "Make this the default for all devices": saved server side; devices that chose their own look keep it.
async function saveDefault() {
  const f = form();
  const toggle = f?.elements["make-default"];
  if (!toggle) return;
  if (!toggle.checked) return;
  try {
    await fetchJSON(`${document.body.dataset.root || "/"}api/settings`, {
      method: "PUT", key: "default-look",
      body: { default_theme: root.dataset.theme, default_layout: root.dataset.layout },
    });
    announce("Saved as the default look for all devices.");
  } catch (error) {
    if (error.aborted) return;
    toggle.checked = false;
    announce(`Could not save the default. ${error.message}`);
    const help = f.querySelector("[data-default-help]");
    if (help) help.textContent = `Could not save the default. ${error.message}`;
  }
}

document.addEventListener("change", (event) => {
  const input = event.target;
  if (!(input instanceof HTMLInputElement) || !input.closest("#appearance-form")) return;
  if (input.name === "shortcuts") { setShortcuts(input.checked); announce(`Keyboard shortcuts ${input.checked ? "on" : "off"}.`); return; }
  if (input.name === "mode") setMode(input.value);
  else if (input.name === "theme") setTheme(input.value);
  else if (input.name === "layout") setLayout(input.value);
  else if (input.name !== "make-default") return;
  saveDefault();
});
document.addEventListener("submit", (event) => {
  if (event.target instanceof Element && event.target.id === "appearance-form") event.preventDefault();
});

document.addEventListener("click", (event) => {
  if (event.target instanceof Element && event.target.closest("[data-open-appearance]")) {
    syncForm();
    openDialog(document.getElementById("appearance"));
  }
});

syncForm();
