// Shell helpers every page can import: the polite live region and dialog wiring.
//
//   announce("38 lines in 21 episodes")     speaks through the one polite live region
//   openDialog(dialog)                      showModal(); the browser returns focus to the opener on close
//   markup:  <button data-open-dialog="#id">   <button data-close-dialog>   (delegated, so swapped-in markup works)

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

// closedby="any" (light dismiss) is not in every browser yet. Where the attribute is unknown, a click that lands on
// the dialog element itself and outside its box is a click on the backdrop.
const nativeLightDismiss = "closedBy" in HTMLDialogElement.prototype;

document.addEventListener("click", (event) => {
  const target = event.target instanceof Element ? event.target : null;
  if (!target) return;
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
  if (!nativeLightDismiss && target instanceof HTMLDialogElement && target.open
      && target.getAttribute("closedby") === "any") {
    const box = target.getBoundingClientRect();
    const outside = event.clientX < box.left || event.clientX > box.right
      || event.clientY < box.top || event.clientY > box.bottom;
    if (outside) target.close();
  }
});

// Builders: a control that takes focus must not sit under the sticky preview, the sticky top bar or the bottom bar.
// Scroll padding only helps when the browser has to scroll; a control that is already on screen but covered is
// moved clear here.
function clearOfBars(el) {
  const rect = el.getBoundingClientRect();
  let top = 0;
  let bottom = window.innerHeight;
  const sticky = (node) => node && getComputedStyle(node).position === "sticky";
  const bar = document.querySelector(".topbar");
  if (sticky(bar)) top = Math.max(top, bar.getBoundingClientRect().bottom);
  const stage = document.querySelector(".make .stage-band");
  if (sticky(stage)) top = Math.max(top, stage.getBoundingClientRect().bottom);
  const nav = document.querySelector(".nav");
  if (nav && getComputedStyle(nav).position === "fixed") {
    const box = nav.getBoundingClientRect();
    if (box.width >= window.innerWidth / 2) bottom = Math.min(bottom, box.top);
  }
  const gap = 8;
  if (rect.top < top + gap) window.scrollBy({ top: rect.top - top - gap, behavior: "instant" });
  else if (rect.bottom > bottom - gap) window.scrollBy({ top: rect.bottom - bottom + gap, behavior: "instant" });
}

document.addEventListener("focusin", (event) => {
  const el = event.target instanceof Element ? event.target : null;
  if (!el || !el.closest(".make-form") || el.closest(".stage")) return;
  // After the browser's own scroll-into-view for this focus change.
  requestAnimationFrame(() => { if (document.activeElement === el) clearOfBars(el); });
});
