// The keyboard shortcut dispatcher.
//
//   import { register } from "/static/js/keys.js";
//   const off = register("j", () => focusNext(), { description: "Next result" });
//
// Specs: "j", "/", "?", "Escape", "Enter", ",", "Shift+," and two-key sequences like "g s" (second key within one second).
// Shortcuts never run while typing in a field or while a modal dialog is open (Escape and "?" excepted).
// Single-key shortcuts can be switched off in the Appearance sheet (shortcutsEnabled / setShortcuts).
// Built in: "/" focuses the search field, "g s|v|t" navigates, "?" opens the shortcut list, Escape leaves a field.

import { modalOpen, openDialog } from "./ui.js";

const STORE = "plexiac.shortcuts";   // "off" when this device has turned the single-key shortcuts off; absent means on
let remembered = null;               // the choice for this page when storage is blocked

/** Single-key shortcuts are on unless this device turned them off (WCAG 2.1.4). Works with storage blocked. */
export function shortcutsEnabled() {
  if (remembered !== null) return remembered;
  try { return localStorage.getItem(STORE) !== "off"; } catch { return true; }
}

export function setShortcuts(on) {
  try {
    if (on) localStorage.removeItem(STORE); else localStorage.setItem(STORE, "off");
    remembered = null;
  } catch { remembered = on; }
}

const handlers = new Map();          // spec -> [fn, ...] (the most recently registered runs first)
const prefixes = new Set();          // first keys of registered sequences
let pending = null;
let pendingTimer = 0;

/** Register a handler; returns a function that removes it. The handler may return false to let the key through. */
export function register(spec, fn) {
  const list = handlers.get(spec) ?? [];
  list.unshift(fn);
  handlers.set(spec, list);
  if (spec.includes(" ")) prefixes.add(spec.split(" ")[0]);
  return () => {
    const rest = (handlers.get(spec) ?? []).filter((f) => f !== fn);
    if (rest.length) handlers.set(spec, rest); else handlers.delete(spec);
  };
}

export function isTyping(target = document.activeElement) {
  if (!(target instanceof Element)) return false;
  if (target.isContentEditable) return true;
  if (target.matches("textarea, select")) return true;
  if (target instanceof HTMLInputElement) {
    return !["checkbox", "radio", "button", "submit", "reset", "range", "file", "image", "color"].includes(target.type);
  }
  return false;
}

function token(event) {
  if (event.code === "Comma") return event.shiftKey ? "Shift+," : ",";
  if (event.code === "Period") return event.shiftKey ? "Shift+." : ".";
  return event.key.length === 1 ? event.key : event.key;
}

function run(spec, event) {
  for (const fn of handlers.get(spec) ?? []) {
    if (fn(event) !== false) { event.preventDefault(); return true; }
  }
  return false;
}

function clearPending() {
  pending = null;
  clearTimeout(pendingTimer);
}

document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return;
  const key = token(event);
  if (["Shift", "Control", "Alt", "Meta"].includes(key)) return;
  const typing = isTyping(event.target);

  if (key === "Escape") {
    if (modalOpen()) return;                       // the dialog closes itself
    clearPending();
    if (run("Escape", event)) return;
    if (typing) { event.target.blur(); event.preventDefault(); }
    return;
  }
  if (typing) return;
  if (modalOpen() && key !== "?") return;
  // Keys that print a character (and Shift+, Shift+.) are the single-key shortcuts the person can turn off.
  if ((key.length === 1 || key.startsWith("Shift+")) && !shortcutsEnabled()) { clearPending(); return; }

  if (pending) {
    const spec = `${pending} ${key}`;
    clearPending();
    if (handlers.has(spec) && run(spec, event)) return;
  }
  if (prefixes.has(key) && !event.shiftKey) {
    pending = key;
    pendingTimer = setTimeout(clearPending, 1000);
    return;
  }
  run(key, event);
});

// ---- built in ----
const root = () => document.body.dataset.root || "/";
register("/", () => {
  const field = document.querySelector("[data-search-input], input[type=search]");
  if (!field) return false;
  field.focus();
  field.select?.();
});
register("g s", () => { location.assign(root()); });
register("g v", () => { location.assign(`${root()}saved`); });
register("g t", () => { location.assign(`${root()}status`); });
register("?", () => {
  const dialog = document.getElementById("shortcuts");
  if (!dialog) return false;
  if (dialog.open) dialog.close(); else openDialog(dialog);
});
