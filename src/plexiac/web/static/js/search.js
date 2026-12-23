// The results page and the Filter sheet. Search-as-you-type, Show more and the warming poll are htmx (see search.html and
// _results.html); this file adds what htmx cannot:
//   - one history entry per settled search (the server picks push or replace from the state sent here)
//   - the busy state, the count announcement, focus after Show more, an honest error when a request itself fails
//   - the Filter sheet: fetched when opened, the title finder, and the number on the main button
// Without script the form submits, Show more is a link and Filter is a plain page.
//
// No element of the page is kept in a module variable: each is looked up when it is needed and listeners sit on
// `document`, so replacing the results can never strand a listener on a detached element.

import { announce, openSheet, closeSheet, leaving } from "./ui.js";
import { fetchText } from "./net.js";

// htmx reports every search it replaces while the person is still typing as a console error ("htmx:sendAbort"). That is
// the expected outcome of typing, not a fault, so those two lines are dropped and nothing else is touched.
// shortcut: wraps console.error for this page only; drop it when htmx lets the abort be reported quietly.
const consoleError = console.error.bind(console);
console.error = (...args) => {
  if (args.length === 1 && (args[0] === "htmx:sendAbort" || args[0] === "htmx:afterRequest")) return;
  consoleError(...args);
};

const $ = (sel, root = document) => root.querySelector(sel);
const field = () => $("[data-search-input]");
const region = () => document.getElementById("results-region");
const results = () => document.getElementById("results");

// ---- requests: prefix while typing, busy state, announcements, focus, errors -----------------------------------------
let appendFrom = null;     // how many cells were on the page when "Show more" was pressed

// History: every search the person settled on is one entry. The page tells the server whether the entry it is on is
// settled (a load, Enter, a link, Back or Forward) or was made by typing and is still being edited; the server picks
// HX-Push-Url or HX-Replace-Url from that (see `_history_header` in pages_search.py).
// A load starts settled. Back and Forward may restore the page from the browser's back/forward cache instead of loading
// it again, keeping this variable as it was; `pageshow` fires for every way a page becomes current (load, reload, cache
// restore), and whatever entry the person comes back to is settled, so it settles the state each time.
let settled = true;
// Is the start page the entry directly below this one? Only the entry itself can say, so it is kept in history.state. The
// app's own pages send no Referer (Referrer-Policy: no-referrer), but the start page asks for same-origin, so a search begun
// there arrives with it. The referrer is believed only on a brand-new entry (no state yet): a reload can keep it, and the
// entry reloaded may be one pushed above later searches. htmx replaces the state of the entry it is on before it pushes or
// replaces, so the mark is carried over on that same entry; a pushed entry starts without it.
const replaceState = history.replaceState.bind(history);
history.replaceState = (state, ...rest) => replaceState(history.state?.fromStart ? { ...state, fromStart: true } : state, ...rest);
const referrerIsStart = () => {
  try {
    const from = new URL(document.referrer);
    const home = new URL($(".bar .home")?.href ?? "/", location.href);
    return from.origin === home.origin && from.pathname === home.pathname && !from.search;
  } catch { return false; }
};
// A new tab has nothing below it, and a #fragment entry has this same search below it.
if (results() && location.search && !location.hash && history.length > 1 && history.state === null && referrerIsStart()) {
  history.replaceState({ fromStart: true }, "");
}

window.addEventListener("pageshow", () => { settled = true; });
const kinds = new WeakMap();   // request config -> "typing" | "more" | "settled"
const cells = () => [...document.querySelectorAll("#wall > .hit")];

if (field() && results()) {
  document.body.addEventListener("htmx:configRequest", (event) => {
    const d = event.detail;
    const isField = d.elt?.matches?.("[data-search-input]");
    const type = d.triggeringEvent?.type;
    const typing = isField && type === "input";
    d.headers["Plexiac-Entry"] = settled ? "settled" : "open";
    if (isField && type === "submit-search") d.headers["Plexiac-Submit"] = "1";
    if (typing) d.parameters.prefix = "1";
    kinds.set(d, typing ? "typing" : d.target?.id === "more" ? "more" : "settled");
  });

  // The entry changes state only when its answer arrives; an aborted or failed request leaves it as it was.
  document.body.addEventListener("htmx:afterRequest", (event) => {
    const kind = kinds.get(event.detail.requestConfig);
    if (kind && event.detail.successful && kind !== "more") settled = kind !== "typing";
    region()?.removeAttribute("aria-busy");
  });

  document.body.addEventListener("htmx:beforeRequest", (event) => {
    // An empty box with no filter or title chosen is the start page, at the start page's address: the current entry is
    // replaced (no new one) and no half-state like /search?q=&prefix=1 is ever shown.
    const elt = event.detail.elt;
    if (elt?.matches?.("[data-search-input]") && !elt.value.trim() && !$("#search-form input[name^='f.'], #search-form input[name='item']")) {
      event.preventDefault();
      leaving();
      // The start page is directly below: go back to it, so one more Back press leaves it (replacing the entry would leave
      // two copies of the start page). Anything else below: the entry is replaced.
      if (history.state?.fromStart) history.back();
      else location.replace($(".bar .home")?.href ?? "/");
      return;
    }
    const target = event.detail.target;
    if (!target?.closest?.("#results-region") && target?.id !== "more") return;
    region()?.setAttribute("aria-busy", "true");
    if (target.id === "more") appendFrom = cells().length;
  });

  let lastAnswer = "";       // the address of the last answer announced: the same words for a new query are still news
  document.body.addEventListener("htmx:afterSettle", (event) => {
    const t = event.detail.target;
    const reg = region();
    if (!t || !reg) return;
    const appended = t.id === "more";
    if (!appended && !(reg.contains(t) || t === reg)) return;
    reg.removeAttribute("aria-busy");
    if (appended) {
      const first = cells()[appendFrom ?? 0];
      appendFrom = null;
      first?.querySelector("a.go")?.focus();
      return;
    }
    const text = [...reg.querySelectorAll("[data-announce]")].map((n) => n.textContent.trim()).filter(Boolean).join(". ");
    const answer = event.detail.pathInfo?.finalRequestPath || event.detail.xhr?.responseURL || "";
    if (text && (answer !== lastAnswer || !answer)) announce(text);
    lastAnswer = answer;
  });

  // The error box hides what was there instead of removing it, so that it can be taken back, pictures and all. An element
  // with its own trigger (the warming poll) is removed instead: hidden, it would still fire and write over the box.
  let takeBack = null;       // takes back the box that is up; does nothing once a swap has replaced it
  const showError = (message) => {
    takeBack?.();
    region()?.removeAttribute("aria-busy");
    const box = document.createElement("div");
    box.className = "empty";
    box.setAttribute("role", "alert");
    const line = document.createElement("p");
    line.className = "none";
    line.textContent = message;
    const retry = document.createElement("button");
    retry.className = "btn";
    retry.type = "button";
    retry.dataset.retry = "";
    retry.textContent = "Try again";
    box.append(line, retry);
    const polls = [...results().querySelectorAll("[hx-trigger]")].map((node) => {
      window.htmx.trigger(node, "htmx:abort");     // and a request of its own already on the way is ended
      const place = document.createComment("");
      node.replaceWith(place);
      return [place, node];
    });
    const hidden = [...results().children].filter((node) => !node.hidden);
    for (const node of hidden) node.hidden = true;
    results().prepend(box);
    takeBack = () => {
      takeBack = null;
      if (!box.isConnected) return false;
      box.remove();
      for (const node of hidden) node.hidden = false;
      for (const [place, node] of polls) {
        const fresh = node.cloneNode(true);        // htmx does not restart an element it has already set up
        place.replaceWith(fresh);
        window.htmx.process(fresh);
      }
      return true;
    };
  };
  document.body.addEventListener("htmx:responseError", () => showError("The search failed."));
  document.body.addEventListener("htmx:sendError", () => showError("Could not reach the server."));
  // Back and Forward to another document: WebKit fails the request still on its way as a network error, and says so
  // before it says anything about leaving, so at that moment the two cannot be told apart. The box is therefore taken
  // back when the page really is left (pagehide; beforeunload also fires for a navigation that never happens). A page
  // kept in the back/forward cache then comes back with older results, so the field goes back to their query, the one in
  // the address. Nothing is requested: that would drop the Forward history and what "Show more" had added.
  let tookBack = false;
  window.addEventListener("pagehide", () => { if (takeBack?.()) tookBack = true; }, true);
  window.addEventListener("pageshow", (event) => {
    if (!tookBack || !event.persisted) return;
    tookBack = false;
    // htmx remembers the last value it searched for and ignores it typed again ("changed"), and only a new element
    // forgets it.
    const old = field();
    const fresh = old.cloneNode(true);
    fresh.value = new URL(location.href).searchParams.get("q") ?? "";
    old.replaceWith(fresh);
    window.htmx.process(fresh);
  });
  document.addEventListener("click", (event) => {
    if (event.target instanceof Element && event.target.closest("[data-retry]")) window.htmx.trigger(field(), "submit-search");
  });

  // Enter and the search button submit the form. The field already searches through htmx (and pushes the one history
  // entry), so the browser's own submit is turned into that same request; otherwise one Enter navigated the page and
  // also pushed a second entry. Without script the form still submits normally.
  document.addEventListener("submit", (event) => {
    if (event.target !== $("#search-form") || !window.htmx) return;
    event.preventDefault();
    window.htmx.trigger(field(), "submit-search");
  });

  if (matchMedia("(min-width: 900px)").matches && matchMedia("(pointer: fine)").matches && !field().value) field().focus();
}

// ---- the Filter sheet -----------------------------------------------------------------------------------------------
const sheet = () => document.getElementById("filter-sheet");
const ENDPOINT = "/search/filter";

/** The address of the sheet for what is on the page now: the box's words and the filters in the address. */
function filterAddress(link) {
  const here = new URL(location.href).searchParams;
  const out = new URLSearchParams();
  const q = field()?.value.trim() ?? here.get("q") ?? "";
  if (q) out.set("q", q);
  for (const [key, value] of here) if (key.startsWith("f.") || key === "exact") out.append(key, value);
  const base = new URL(link.href);
  base.search = out.toString();
  base.searchParams.set("fragment", "1");
  return base.toString();
}

document.addEventListener("click", async (event) => {
  const link = event.target instanceof Element ? event.target.closest("#filter-open") : null;
  if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  try {
    const html = await fetchText(filterAddress(link), { key: "filter" });
    sheet().innerHTML = html;
    enhanceSheet();
    // Focus goes back to Filter when the sheet closes, but without scrolling: WebKit scrolls a sticky bar's control
    // into view from its place in the page, which moved the results up by the bar's height on every close. So ui.js
    // is not given the opener, and the focus is put back here.
    sheet().addEventListener("close", () => { if (link.isConnected) link.focus({ preventScroll: true }); }, { once: true });
    openSheet("filter-sheet");
  } catch (error) {
    if (!error.aborted) { leaving(); location.assign(link.href); }   // the plain page still works
  }
});

const kindOf = () => $("#filter-sheet .kinds input:checked, .filterpage .kinds input:checked")?.value ?? "";
const picks = () => document.querySelector("#filter-sheet .picks, .filterpage .picks");

function updateCount() {
  const list = picks();
  const show = document.querySelector("[data-show]");
  if (!list || !show) return;
  const chosen = [...list.querySelectorAll("input:checked")];
  const total = chosen.length
    ? chosen.reduce((sum, box) => sum + Number(box.closest("li").dataset.lines), 0)
    : Number(list.dataset[`totals${kindOf() ? kindOf()[0].toUpperCase() + kindOf().slice(1) : "All"}`]);
  const unit = list.dataset.unit;
  show.textContent = `Show ${total.toLocaleString("en-US")} ${total === 1 ? unit.slice(0, -1) : unit}`;
}

function narrow() {
  const list = picks();
  if (!list) return;
  const kind = kindOf();
  const needle = (document.querySelector("[data-find] input")?.value ?? "").trim().toLowerCase();
  for (const li of list.children) {
    const wrongKind = kind !== "" && li.dataset.kind !== kind;
    const checked = li.querySelector("input")?.checked;
    if (wrongKind && checked) li.querySelector("input").checked = false;   // a choice that cannot apply is dropped
    li.hidden = wrongKind || (needle !== "" && !li.dataset.name.includes(needle));
  }
  updateCount();
}

function enhanceSheet() {
  for (const box of document.querySelectorAll("[data-find]")) box.hidden = false;
  narrow();
}

document.addEventListener("input", (event) => {
  if (event.target instanceof Element && event.target.closest("[data-find]")) narrow();
});
document.addEventListener("change", (event) => {
  const t = event.target;
  if (!(t instanceof HTMLInputElement) || !t.closest("#filter-sheet, .filterpage")) return;
  if (t.type === "radio") narrow(); else updateCount();
});

// Clear drops the choices in the sheet; the person still presses Show.
document.addEventListener("click", (event) => {
  const clear = event.target instanceof Element ? event.target.closest("[data-clear]") : null;
  if (!clear || !$("#filter-sheet [data-clear]")) return;
  event.preventDefault();
  for (const box of document.querySelectorAll("#filter-sheet .picks input:checked")) box.checked = false;
  const all = $("#filter-sheet .kinds input[value='']");
  if (all) all.checked = true;
  const find = $("#filter-sheet [data-find] input");
  if (find) find.value = "";
  narrow();
});

// Apply: a plain page load with the choices in the address, without the empty "All" value.
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement) || form.id !== "filter-form") return;
  event.preventDefault();
  const out = new URLSearchParams();
  for (const [key, value] of new FormData(form)) if (value !== "") out.append(key, String(value));
  leaving();
  location.assign(`${form.action}?${out.toString()}`);
});

// The sheet closes on Escape (native), its close button and a tap outside (ui.js). A sheet left open when the page is
// restored from the back/forward cache is closed.
window.addEventListener("pageshow", () => closeSheet(sheet()));
if ($(".filterpage")) enhanceSheet();
