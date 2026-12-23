// Saved: "Show more" adds the next pieces in place, "Removed" is said after a removal, and the Remove link opens its
// sheet. Without this file every one of them still works as a plain link or form.

import { fetchText } from "./net.js";
import { announce, whileLoading } from "./ui.js";
import "./share.js";                              // wires the send row of the page of one piece

const MAX_LOADS = 30;                             // as MAX_THROUGH_PAGES in pages_saved.py
const wall = document.getElementById("wall");
const error = document.getElementById("more-error");

if (new URLSearchParams(location.search).has("deleted")) {
  announce("Removed");
  const clean = new URL(location.href);
  clean.searchParams.delete("deleted");
  history.replaceState(history.state, "", clean);
}
// A page restored from the back-forward cache keeps its elements: the word about a removal is not true twice.
window.addEventListener("pageshow", (event) => {
  if (event.persisted) document.querySelector("main > .note")?.remove();
});

// The arrow on the page of one piece is a link to Saved. When Saved is the entry just behind, going back to it keeps the
// loads "Show more" added and the place in the list; the link would draw the first load again, from the top. Saved sends a
// same-origin referrer (saved.html), believed only on a brand-new entry and then kept in history.state, as search.js does.
// A piece opened from anywhere else follows the link.
const arrow = document.querySelector("[data-saved-item]") && document.querySelector(".bar a[aria-label=Back]");
if (arrow) {
  let from = null;
  try { from = new URL(document.referrer); } catch { /* none */ }
  if (from?.origin === location.origin && from.pathname === arrow.pathname && history.length > 1 && history.state === null && !location.hash) {
    history.replaceState({ fromSaved: true }, "");
  }
  arrow.addEventListener("click", (event) => {
    if (!history.state?.fromSaved || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    history.back();
  });
}

// The Remove link is a page (?confirm=1) for browsers without script; with script ui.js opens its sheet instead.
document.querySelector("a[data-open-sheet]")?.addEventListener("click", (event) => event.preventDefault());

// Each tile's box waits (app.css) until its picture has loaded or failed.
function watch(root) {
  for (const image of root.querySelectorAll(".pic img")) whileLoading(image.closest(".pic"), image);
}
if (wall) watch(wall);

// Looked up when pressed, so nothing holds on to a removed element.
document.addEventListener("click", async (event) => {
  const more = event.target instanceof Element ? event.target.closest("#more") : null;
  if (!more || !wall) return;
  event.preventDefault();
  more.setAttribute("aria-busy", "true");
  error.hidden = true;
  try {
    // The next page is the server's own page, so a cell looks exactly as it does on first load.
    const html = await fetchText(more.href, { key: "saved-more" });
    const doc = new DOMParser().parseFromString(html, "text/html");
    const cells = [...doc.querySelectorAll("#wall > .hit")].map((cell) => document.adoptNode(cell));
    wall.append(...cells);
    for (const cell of cells) watch(cell);
    announce(`${cells.length} more`);
    const next = doc.getElementById("more");
    if (next) {
      more.href = next.getAttribute("href");
      more.removeAttribute("aria-busy");
    } else {
      more.remove();                              // it had focus: focus moves to the first new cell below
    }
    // The address now says how many loads are shown, replacing the entry (no new one), so Back to this page draws them all.
    const loads = Number(wall.dataset.loads || 1) + 1;
    wall.dataset.loads = String(loads);
    if (loads <= MAX_LOADS) {
      const here = new URL(location.href);
      here.searchParams.set("page", String(loads));
      history.replaceState(history.state, "", here);
    }
    cells[0]?.querySelector("a")?.focus();
  } catch (e) {
    if (e.aborted) return;
    more.removeAttribute("aria-busy");
    error.textContent = "Couldn't show more. Try again.";
    error.hidden = false;
  }
});
