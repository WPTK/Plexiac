// Shell helpers every page can import: the polite live region, dialog wiring and the bottom sheet.
//
//   announce("38 lines in 21 episodes")     speaks through the one polite live region
//   openDialog(dialog) / closeDialog(dialog)
//   markup:  <button data-open-dialog="#id">   <button data-close-dialog>          a modal <dialog>
//            <button data-open-sheet="id">     <button data-close-sheet>           a <dialog class="sheet">
//   Both pairs are delegated, so swapped-in markup works. A sheet closes on its close button, on Escape and on a tap
//   on the backdrop; focus goes back to the button that opened it, unless it has already been moved somewhere else.

let announceTimer = 0;

/** Say something to screen readers through the page's single polite live region. */
export function announce(message) {
  const live = document.getElementById("live");
  if (!live) return;
  clearTimeout(announceTimer);
  live.textContent = "";                       // clear first so repeating the same text is spoken again
  announceTimer = setTimeout(() => { live.textContent = message; }, 60);
}

export function openDialog(dialog) {
  if (dialog && !dialog.open) dialog.showModal();
}

export function closeDialog(dialog) {
  if (dialog?.open) dialog.close();
}

/** True while a modal dialog is open. */
export function modalOpen() {
  return document.querySelector("dialog[open]") !== null;
}

const openers = new WeakMap();                 // sheet -> { opener, before: what had focus when it opened }

/** Open a <dialog class="sheet"> by id and remember the opener. Escape and the backdrop close it natively or below. */
export function openSheet(id, opener = null) {
  const sheet = document.getElementById(id);
  if (!(sheet instanceof HTMLDialogElement) || sheet.open) return;
  if (opener) openers.set(sheet, { opener, before: document.activeElement });
  sheet.showModal();
}

export function closeSheet(sheet) {
  if (sheet?.open) sheet.close();
}

function returnFocus(sheet) {
  const { opener, before } = openers.get(sheet) ?? {};
  openers.delete(sheet);
  if (!opener?.isConnected) return;
  // The close event comes a frame after the close. The browser has by then put focus back on what had it, or left it
  // nowhere; if it is on anything else, the person (or a script) has moved on, and it stays there.
  const now = document.activeElement;
  if (now && now !== document.body && now !== before && !sheet.contains(now)) return;
  opener.focus();
}

// The close event does not bubble; capture it on the document.
document.addEventListener("close", (event) => {
  if (event.target instanceof HTMLDialogElement && event.target.classList.contains("sheet")) returnFocus(event.target);
}, true);

document.addEventListener("click", (event) => {
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
  const sheetOpener = target.closest("[data-open-sheet]");
  if (sheetOpener) {
    openSheet(sheetOpener.getAttribute("data-open-sheet"), sheetOpener);
    return;
  }
  if (target.closest("[data-close-sheet]")) {
    closeSheet(target.closest("dialog"));
    return;
  }
  const opener = target.closest("[data-open-dialog]");
  if (opener) {
    openDialog(document.querySelector(opener.getAttribute("data-open-dialog")));
    return;
  }
  const closer = target.closest("[data-close-dialog]");
  if (closer) {
    closer.closest("dialog")?.close();
    return;
  }
  // A tap on the backdrop is a click that lands on the dialog element itself, outside its box.
  if (target instanceof HTMLDialogElement && target.open
      && (target.classList.contains("sheet") || target.getAttribute("closedby") === "any")) {
    const box = target.getBoundingClientRect();
    const outside = event.clientX < box.left || event.clientX > box.right
      || event.clientY < box.top || event.clientY > box.bottom;
    if (outside) target.close();
  }
});

// ---- leaving the page ends its own requests --------------------------------------------------------------------------
// A request still on its way when the person leaves the page is ended by the browser, and some browsers then report it
// to the page as a request that failed: htmx logs an error and the page's own "could not reach the server" answer runs
// for a request the person walked away from. Ended by the page itself first, the same request is an abort, which is
// what it is. The page knows it is leaving when a plain link or a plain form goes ahead, or when its own script
// loads another address (those call leaving() themselves).
// Back and Forward between entries htmx made stay in this document: popstate runs here before htmx loads the page again.
// shortcut: Back and Forward to another document give the page no moment before the browser ends its requests
// (pagehide comes after); upgrade if a browser offers one that does not cost the back/forward cache.
const asking = new Set();
document.addEventListener("htmx:beforeSend", (event) => { asking.add(event.detail.elt); });
document.addEventListener("htmx:afterRequest", (event) => { asking.delete(event.detail.elt); });

export function leaving() {
  for (const elt of asking) window.htmx?.trigger(elt, "htmx:abort");
  asking.clear();
}

// On window, so every handler on the way up has had its say: a click or submit that something handled is not a leave.
window.addEventListener("click", (event) => {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const link = event.target instanceof Element ? event.target.closest("a[href]") : null;
  if (!link || link.target === "_blank" || link.hasAttribute("download") || link.getAttribute("href").startsWith("#")) return;
  leaving();
});
window.addEventListener("submit", (event) => { if (!event.defaultPrevented) leaving(); });
window.addEventListener("popstate", (event) => { if (event.state?.htmx) leaving(); });
