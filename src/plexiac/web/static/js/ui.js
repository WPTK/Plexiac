// Shell helpers every page can import: the polite live region, dialog wiring and the bottom sheet.
//
//   announce("38 lines in 21 episodes")     speaks through the one polite live region
//   openDialog(dialog) / closeDialog(dialog)
//   markup:  <button data-open-dialog="#id">   <button data-close-dialog>          a modal <dialog>
//            <button data-open-sheet="id">     <button data-close-sheet>           a <dialog class="sheet">
//   Both pairs are delegated, so swapped-in markup works. A sheet closes on its close button, on Escape and on a tap
//   on the backdrop; focus goes back to the button that opened it.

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

const openers = new WeakMap();                 // sheet -> the element that opened it

/** Open a <dialog class="sheet"> by id and remember the opener. Escape and the backdrop close it natively or below. */
export function openSheet(id, opener = null) {
  const sheet = document.getElementById(id);
  if (!(sheet instanceof HTMLDialogElement) || sheet.open) return;
  if (opener) openers.set(sheet, opener);
  sheet.showModal();
}

export function closeSheet(sheet) {
  if (sheet?.open) sheet.close();
}

function returnFocus(sheet) {
  const opener = openers.get(sheet);
  openers.delete(sheet);
  if (opener?.isConnected) opener.focus();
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
