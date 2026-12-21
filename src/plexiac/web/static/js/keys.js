// "/" focuses the search box, except while typing in a field or with a dialog open. That is the only shortcut.

import { modalOpen } from "./ui.js";

export function isTyping(target = document.activeElement) {
  if (!(target instanceof Element)) return false;
  if (target.isContentEditable) return true;
  if (target.matches("textarea, select")) return true;
  if (target instanceof HTMLInputElement) {
    return !["checkbox", "radio", "button", "submit", "reset", "range", "file", "image", "color"].includes(target.type);
  }
  return false;
}

document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return;
  if (event.key === "Escape") {
    if (!modalOpen() && isTyping(event.target)) { event.target.blur(); event.preventDefault(); }
    return;
  }
  if (isTyping(event.target) || modalOpen()) return;
  if (event.key !== "/") return;
  const field = document.querySelector("[data-search-input], input[type=search]");
  if (!field) return;
  field.focus();
  field.select?.();
  event.preventDefault();
});
