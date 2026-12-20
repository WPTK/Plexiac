// Status and Settings enhancements. Every page works without this file.
//   - the 5 second refresh waits while the tab is hidden, a dialog is open or the Details section is closed
//   - an answer that carries data-announce is spoken through the live region
//   - choosing a look takes effect at once
//   - "Find a title" never submits as a page load when script is running
//   - the first visit to Settings tells the server this device's time zone, which "At night" is read in
import { fetchJSON } from "./net.js";
import { announce, modalOpen } from "./ui.js";

const live = [...document.querySelectorAll("[data-live]")];

// A refresh that was sent before Pause, Resume or another action answered must not paint over that answer.
let actions = 0;

document.body.addEventListener("htmx:beforeSwap", (event) => {
  const sent = event.detail.xhr?.actionsAtSend;                  // set on refreshes only
  if (sent !== undefined && sent !== actions) event.detail.shouldSwap = false;
});

document.body.addEventListener("htmx:beforeRequest", (event) => {
  const el = event.detail.elt;
  const target = event.detail.target;
  if (event.detail.requestConfig?.verb?.toLowerCase() === "get" && target instanceof HTMLElement && target.hasAttribute("data-live")) {
    const closed = target.closest("details:not([open])") !== null;
    if (document.hidden || modalOpen() || closed) event.preventDefault();      // a background refresh waits
    else if (event.detail.xhr) event.detail.xhr.actionsAtSend = actions;
    return;
  }
  if (el instanceof HTMLFormElement) {
    actions += 1;
    for (const b of el.querySelectorAll("button[type=submit]")) b.setAttribute("aria-busy", "true");
  }
});

document.body.addEventListener("htmx:afterRequest", (event) => {
  const el = event.detail.elt;
  if (el instanceof HTMLFormElement) {
    actions += 1;
    for (const b of el.querySelectorAll("button[type=submit]")) b.removeAttribute("aria-busy");
  }
});

function noteIn(target) {
  if (!target) return null;
  return target.matches?.("[data-announce]") ? target : target.querySelector?.("[data-announce]");
}

document.body.addEventListener("htmx:afterSwap", (event) => {
  // an outerHTML swap leaves the old element behind: look the new one up by id
  const old = event.detail.target;
  const target = (old?.id && document.getElementById(old.id)) || old;
  const note = noteIn(target);
  if (note) announce(note.getAttribute("data-announce"));
  // a ".problem" has role=alert and is spoken when it appears: announcing it here would say it twice
});

// A refresh answered by the server is read once. Coming back to the tab refreshes straight away.
document.addEventListener("visibilitychange", () => {
  if (document.hidden || !window.htmx) return;
  for (const el of live) {
    if (el.closest("details:not([open])")) continue;
    window.htmx.ajax("GET", el.getAttribute("hx-get"), { target: el, swap: "innerHTML" });
  }
});

// A look is shown the moment it is chosen; the server keeps it for every device. If the save fails, the page goes
// back to the look that is stored.
document.addEventListener("click", (event) => {
  const sw = event.target instanceof Element ? event.target.closest("[data-look] .sw") : null;
  if (sw?.value) document.documentElement.dataset.theme = sw.value;
});

function storedLook() {
  const pressed = document.querySelector("[data-look] .sw[aria-pressed=true]");
  if (pressed?.value) document.documentElement.dataset.theme = pressed.value;
}

document.body.addEventListener("htmx:afterSwap", (event) => {
  if (event.detail.target?.id === "sec-look" || document.getElementById("sec-look")?.contains(event.detail.target)) storedLook();
});
for (const name of ["htmx:responseError", "htmx:sendError", "htmx:timeout"]) {
  document.body.addEventListener(name, (event) => {
    if (event.detail.elt instanceof Element && event.detail.elt.closest("[data-look]")) storedLook();
  });
}

// The question in "Find a title" is kept in the address, so Back to this page finds it again.
document.body.addEventListener("htmx:afterRequest", (event) => {
  if (event.detail.elt?.id !== "find-q") return;
  try {
    const here = new URL(location.href);
    const q = event.detail.elt.value.trim();
    if (q) here.searchParams.set("q", q);
    else here.searchParams.delete("q");
    history.replaceState(history.state, "", here);
  } catch { /* the address is only a convenience */ }
});

// "Saved." on the Web address page arrives with the page. Script speaks it through the live region instead of the note.
const savedNote = document.getElementById("web-saved");
if (savedNote) {
  savedNote.removeAttribute("role");
  announce(savedNote.dataset.announce);
}

document.querySelector("form.find")?.addEventListener("submit", (event) => event.preventDefault());

// The server has no time zone of its own. Once, when none is stored, Settings reports the reader's.
(async () => {
  if (!document.querySelector("[data-report-zone]")) return;
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (!zone) return;
  const url = document.body.dataset.root.replace(/\/?$/, "/") + "api/settings";
  try {
    if (!(await fetchJSON(url)).time_zone) await fetchJSON(url, { method: "PUT", body: { time_zone: zone } });
  } catch { /* the next visit tries again */ }
})();
