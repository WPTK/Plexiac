// Status and Settings enhancements: pause the status refresh while the tab is hidden or a dialog is open,
// let a rejected save (422) swap in so its messages show, say what was saved, and show a busy state.
import { announce, modalOpen } from "./ui.js";

const live = document.getElementById("status-live");

document.body.addEventListener("htmx:beforeRequest", (event) => {
  const el = event.detail.elt;
  if (el === live && (document.hidden || modalOpen())) {
    event.preventDefault();       // a background refresh waits; a person's own action never does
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

document.body.addEventListener("htmx:afterSwap", (event) => {
  // an outerHTML swap leaves the old element behind: look the new one up by id
  const old = event.detail.target;
  const target = (old?.id && document.getElementById(old.id)) || old;
  const note = target?.matches?.("[data-announce]") ? target : target?.querySelector?.("[data-announce]");
  if (note) announce(note.getAttribute("data-announce"));
  const bad = target?.querySelector?.("[aria-invalid=true]");
  if (bad) {                                  // a refused save: say so and put the person on the first problem
    announce("Nothing was saved. Fix the fields marked in the form.");
    bad.focus();
  }
});

// Coming back to the tab refreshes the status straight away.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && live && window.htmx) window.htmx.ajax("GET", live.getAttribute("hx-get"), { target: live, swap: "innerHTML" });
});

// A refresh answered by the server is read once; keep focus where it was (htmx keeps it by element id).
