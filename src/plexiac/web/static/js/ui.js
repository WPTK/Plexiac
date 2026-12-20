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
