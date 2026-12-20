// Status and Settings enhancements. Every page works without this file.
//   - the 5 second refresh waits while the tab is hidden, a dialog is open or the Details section is closed
//   - an answer that carries data-announce is spoken through the live region
//   - choosing a look takes effect at once
//   - "Find a title" never submits as a page load when script is running
import { announce, modalOpen } from "./ui.js";

const live = [...document.querySelectorAll("[data-live]")];

document.body.addEventListener("htmx:beforeRequest", (event) => {
  const el = event.detail.elt;
  if (el instanceof HTMLElement && el.hasAttribute("data-live")) {
    const closed = el.closest("details:not([open])") !== null;
    if (document.hidden || modalOpen() || closed) event.preventDefault();      // a background refresh waits
    return;
  }
  if (el instanceof HTMLFormElement) {
    for (const b of el.querySelectorAll("button[type=submit]")) b.setAttribute("aria-busy", "true");
  }
});

document.body.addEventListener("htmx:afterRequest", (event) => {
  const el = event.detail.elt;
  if (el instanceof HTMLFormElement) {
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
  const problem = target?.querySelector?.(".problem[role=alert]");
  if (problem) announce(problem.textContent.trim());
});

// A refresh answered by the server is read once. Coming back to the tab refreshes straight away.
document.addEventListener("visibilitychange", () => {
  if (document.hidden || !window.htmx) return;
  for (const el of live) {
    if (el.closest("details:not([open])")) continue;
    window.htmx.ajax("GET", el.getAttribute("hx-get"), { target: el, swap: "innerHTML" });
  }
});

// A look is shown the moment it is chosen; the server keeps it for every device.
document.addEventListener("click", (event) => {
  const sw = event.target instanceof Element ? event.target.closest("[data-look] .sw") : null;
  if (sw?.value) document.documentElement.dataset.theme = sw.value;
});

document.querySelector("form.find")?.addEventListener("submit", (event) => event.preventDefault());
