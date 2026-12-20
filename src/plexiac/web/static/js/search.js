// The search page: search-as-you-type is htmx (see search.html); this file adds what htmx cannot.
//   - the facet panel moves between the rail (wide) and the bottom sheet (phone)
//   - facet changes ask the search field to search again, and the panel keeps its open groups, typed filter text
//     and focus across swaps
//   - the count is announced, the first result's "more" list opens on wide screens
//   - keyboard: j / k / arrows move through results, m / s / c open Meme, Strip, Clip
//   - focus: "More results" moves it to the first new result, removing a filter chip moves it to the results
//   - an honest error state when the request itself fails
//
// No element of the page is kept in a module variable: each is looked up when it is needed and listeners sit on
// `document`, so replacing the body can never strand a listener on a detached element.

import { register } from "./keys.js";
import { announce, closeDialog } from "./ui.js";

// htmx reports every search it replaces while the person is still typing as a console error ("htmx:sendAbort"). That is
// the expected outcome of typing, not a fault, so those two lines are dropped and nothing else is touched.
// shortcut: wraps console.error for this page only; drop it when htmx lets the abort be reported quietly.
const consoleError = console.error.bind(console);
console.error = (...args) => {
  if (args.length === 1 && (args[0] === "htmx:sendAbort" || args[0] === "htmx:afterRequest")) return;
  consoleError(...args);
};

const $ = (sel, root = document) => root.querySelector(sel);
const wide = matchMedia("(min-width: 900px)");
const field = () => $("[data-search-input]");
const region = () => document.getElementById("results-region");
const results = () => document.getElementById("results");
const form = () => document.getElementById("search-form");
if (!form() || !field() || !results()) throw new Error("search page markup missing");

// ---- the facet panel lives in the rail on wide screens and in the sheet on phones ----------------------------------
function placePanel() {
  const body = $("#facet-body");
  const slot = $(wide.matches ? "#facet-slot-rail" : "#facet-slot-sheet");
  if (body && slot && body.parentElement !== slot) slot.append(body);
  $("#facet-rail").hidden = !wide.matches;
  $("#filters-chip").hidden = wide.matches;
  if (wide.matches) closeDialog($("#filter-sheet"));
}
wide.addEventListener("change", placePanel);

// Script is running: the typed-filter boxes only make sense now (the Apply button is inside <noscript>). Runs after every swap.
function enhanceFacets() {
  for (const box of document.querySelectorAll(".facet-filter")) box.hidden = false;
}

// ---- keep the panel's state across swaps ---------------------------------------------------------------------------
let saved = null;
function snapshot() {
  const body = $("#facet-body");
  if (!body) return;
  const active = document.activeElement;
  saved = {
    open: [...body.querySelectorAll("details.facet")].map((d) => [d.dataset.facet, d.open]),
    rest: [...body.querySelectorAll("details.facet-rest")].map((d) => [d.closest(".facet")?.dataset.facet, d.open]),
    text: [...body.querySelectorAll("[data-facet-filter]")].map((i) => [i.closest(".facet")?.dataset.facet, i.value]),
    focus: body.contains(active) && active.matches("input[type=checkbox]") ? [active.name, active.value] : null,
  };
}
function restore() {
  const body = $("#facet-body");
  if (!body || !saved) return;
  for (const [key, open] of saved.open) {
    const d = body.querySelector(`details.facet[data-facet="${CSS.escape(key)}"]`);
    if (d) d.open = open;
  }
  for (const [key, open] of saved.rest) {
    const d = body.querySelector(`details.facet[data-facet="${CSS.escape(key)}"] details.facet-rest`);
    if (d) d.open = open;
  }
  for (const [key, text] of saved.text) {
    const i = body.querySelector(`details.facet[data-facet="${CSS.escape(key)}"] [data-facet-filter]`);
    if (i && text) { i.value = text; filterFacet(i); }
  }
  if (saved.focus) {
    const [name, value] = saved.focus;
    const box = [...body.querySelectorAll("input[type=checkbox]")].find((c) => c.name === name && c.value === value);
    box?.focus({ preventScroll: true });
  }
  saved = null;
}

function filterFacet(input) {
  const needle = input.value.trim().toLowerCase();
  const group = input.closest(".facet");
  for (const label of group.querySelectorAll(".facet-option")) label.hidden = needle !== "" && !label.dataset.label.includes(needle);
  const rest = group.querySelector("details.facet-rest");
  if (rest && needle) rest.open = true;
}

document.addEventListener("input", (event) => {
  const t = event.target;
  if (!(t instanceof Element)) return;
  if (t.matches("[data-facet-filter]")) filterFacet(t);
  if (t.matches("[data-search-input]")) syncClear();
});

// A facet change searches again with the current words; the field owns the request (hx-trigger "facets").
document.addEventListener("change", (event) => {
  const t = event.target;
  if (t instanceof HTMLInputElement && t.type === "checkbox" && t.form === form()) {
    snapshot();
    window.htmx.trigger(field(), "facets");
  }
});

// ---- requests: prefix while typing, busy state, announcements, focus, errors -----------------------------------------
let appendFrom = null;     // how many results were on the page when "More results" was pressed
let refocus = false;       // a filter chip was pressed: its link is replaced, so focus goes to the results

// History: every search the person settled on is one entry. The page tells the server whether the entry it is on is
// settled (a load, Enter, a filter or chip change, a link, Back or Forward) or was made by typing and is still being
// edited; the server picks HX-Push-Url or HX-Replace-Url from that (see `_history_header` in pages_search.py).
// A load starts settled. Back and Forward may restore the page from the browser's back/forward cache instead of loading
// it again, keeping this variable as it was; `pageshow` fires for every way a page becomes current (load, reload, cache
// restore), and whatever entry the person comes back to is settled, so it settles the state each time.
let settled = true;
window.addEventListener("pageshow", () => { settled = true; });
const kinds = new WeakMap();   // request config -> "typing" | "more" | "settled"

document.body.addEventListener("htmx:configRequest", (event) => {
  const d = event.detail;
  const field_ = d.elt?.matches?.("[data-search-input]");
  const type = d.triggeringEvent?.type;
  const typing = field_ && type === "input";
  d.headers["Plexiac-Entry"] = settled ? "settled" : "open";
  if (field_ && type === "submit-search") d.headers["Plexiac-Submit"] = "1";
  if (typing) d.parameters.prefix = "1";
  kinds.set(d, typing ? "typing" : d.target?.id === "more" ? "more" : "settled");
});

// The entry changes state only when its answer arrives; an aborted or failed request leaves it as it was.
document.body.addEventListener("htmx:afterRequest", (event) => {
  const kind = kinds.get(event.detail.requestConfig);
  if (kind && event.detail.successful && kind !== "more") settled = kind !== "typing";
});

document.body.addEventListener("htmx:beforeRequest", (event) => {
  const target = event.detail.target;
  if (!target?.closest?.("#results-region") && target?.id !== "more") return;
  region()?.setAttribute("aria-busy", "true");
  if (target.id === "more") appendFrom = hits().length;
  else if (event.detail.elt?.closest?.(".active-filters")) refocus = true;
  if (event.detail.elt?.matches?.("[data-search-input]") && !saved) snapshot();
});

// Whatever the outcome, the region is no longer busy once the request is over.
document.body.addEventListener("htmx:afterRequest", () => region()?.removeAttribute("aria-busy"));

let lastCount = "";
document.body.addEventListener("htmx:afterSettle", (event) => {
  const t = event.detail.target;
  const reg = region();
  if (!t || !reg) return;
  const appended = t.id === "more";
  if (!appended && !(reg.contains(t) || t === reg)) return;
  reg.removeAttribute("aria-busy");
  restore();
  afterResults();
  if (appended) {
    const first = hits()[appendFrom ?? 0];
    appendFrom = null;
    first?.querySelector("[data-hit-link]")?.focus();
    return;
  }
  if (refocus) { refocus = false; results()?.focus({ preventScroll: true }); }
  const text = [...reg.querySelectorAll("[data-announce]")].map((n) => n.textContent.trim()).filter(Boolean).join(". ");
  if (text && text !== lastCount) announce(text);
  lastCount = text;
});

function showError(message) {
  region()?.removeAttribute("aria-busy");
  const node = $("#tpl-error").content.cloneNode(true);
  node.querySelector("[data-message]").textContent = message;
  results().replaceChildren(node);
}
document.body.addEventListener("htmx:responseError", () => showError("Plexiac answered with an error. Wait a moment and try again."));
document.body.addEventListener("htmx:sendError", () => showError("Could not reach Plexiac. Check that it is running, then try again."));
document.addEventListener("click", (event) => {
  if (event.target instanceof Element && event.target.closest("[data-retry]")) window.htmx.trigger(field(), "submit-search");
});

// ---- the search field ----------------------------------------------------------------------------------------------
// Enter and the Search button submit the form. The search field already searches through htmx (and pushes the one
// history entry), so the browser's own form submit is turned into that same request; otherwise one Enter navigated
// the page and also pushed a second entry. Without script the form still submits normally.
document.addEventListener("submit", (event) => {
  if (event.target !== form() || !window.htmx) return;
  event.preventDefault();
  window.htmx.trigger(field(), "submit-search");
});

function syncClear() {
  const clear = $("[data-clear]");
  if (clear && field()) clear.hidden = field().value === "";
}
document.addEventListener("click", (event) => {
  if (!(event.target instanceof Element) || !event.target.closest("[data-clear]")) return;
  event.preventDefault();
  field().value = "";
  syncClear();
  field().focus();
  window.htmx.trigger(field(), "submit-search");
});

// ---- after every results swap ---------------------------------------------------------------------------------------
function afterResults() {
  enhanceFacets();
  const first = $(".hit-more");
  if (first && wide.matches && !first.dataset.touched) first.open = true;
  syncClear();
  const chip = $("#filter-count");
  if (chip) {
    const n = Number($("#facet-body")?.dataset.active ?? 0);
    chip.textContent = String(n);
    chip.hidden = n === 0;
  }
}

// ---- keyboard ---------------------------------------------------------------------------------------------------------
let current = null;
const hits = () => [...document.querySelectorAll("#hit-list > .hit")];
function focusHit(hit) {
  if (!hit) return;
  current = hit;
  hit.querySelector("[data-hit-link]")?.focus();
  hit.scrollIntoView({ block: "nearest" });
}
function move(step) {
  const list = hits();
  if (!list.length) return false;
  const here = document.activeElement?.closest?.(".hit") ?? (current?.isConnected ? current : null);
  const i = here ? list.indexOf(here) : -1;
  focusHit(list[Math.min(list.length - 1, Math.max(0, i + step))]);
}
register("j", () => move(1));
register("k", () => move(-1));
// Arrows only take over while a result already has focus, so the page still scrolls normally.
register("ArrowDown", () => (document.activeElement?.closest?.(".hit") ? move(1) : false));
register("ArrowUp", () => (document.activeElement?.closest?.(".hit") ? move(-1) : false));
// Enter opens the focused result: its link is a real link, so the browser does it.
for (const [key, act] of [["m", "meme"], ["s", "strip"], ["c", "clip"]]) {
  register(key, () => {
    const hit = document.activeElement?.closest?.(".hit") ?? (current?.isConnected ? current : null);
    const link = hit?.querySelector(`[data-act="${act}"]`);
    if (!link) return false;
    location.assign(link.href);
  });
}
document.addEventListener("toggle", (event) => {
  if (event.target instanceof HTMLDetailsElement && event.target.classList.contains("hit-more")) event.target.dataset.touched = "1";
}, true);

// ---- start ------------------------------------------------------------------------------------------------------------
enhanceFacets();
placePanel();
afterResults();
if (wide.matches && matchMedia("(pointer: fine)").matches && !field().value) field().focus();
