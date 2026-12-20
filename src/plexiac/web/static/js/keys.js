// "/" focuses the search box, except while typing in a field or with a dialog open. That is the only shortcut.
//
// Page scripts that still call register(spec, fn) keep working: it keeps a small table of handlers for single keys.
// shortcut: the old pages register their own keys here until their lanes replace them; delete register() then.

import { modalOpen } from "./ui.js";

const handlers = new Map();          // key -> [fn, ...] (the most recently registered runs first)

export function register(key, fn) {
  const list = handlers.get(key) ?? [];
  list.unshift(fn);
  handlers.set(key, list);
  return () => {
    const rest = (handlers.get(key) ?? []).filter((f) => f !== fn);
    if (rest.length) handlers.set(key, rest); else handlers.delete(key);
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

register("/", () => {
  const field = document.querySelector("[data-search-input], input[type=search]");
  if (!field) return false;
  field.focus();
  field.select?.();
});

document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return;
  if (event.key === "Escape") {
    if (!modalOpen() && isTyping(event.target)) { event.target.blur(); event.preventDefault(); }
    return;
  }
  if (isTyping(event.target) || modalOpen()) return;
  const spec = event.shiftKey && event.code === "Comma" ? "Shift+," : event.shiftKey && event.code === "Period" ? "Shift+." : event.key;
  for (const fn of handlers.get(spec) ?? []) {
    if (fn(event) !== false) { event.preventDefault(); return; }
  }
});
