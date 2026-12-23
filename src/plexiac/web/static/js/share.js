// The send row: Share, Copy and Save for one file. Every choice is a feature test, never a browser name.
//
//   <div class="send" data-send data-url data-mime data-name> with [data-act=share], [data-act=copy], a[data-act=save]
//   (templates/_send.html). This module wires every [data-send] on the page when it loads. A page that makes its own
//   file (the editor) takes the row over:
//
//     const send = sendRow(document.querySelector("[data-send]"));
//     send.setSource({ ready: () => Blob | null, load: () => Promise<Blob>, name: () => "a.jpg", mime: () => "image/jpeg" });
//     send.changed();                  // the file changed: Save points at the new one
//     send.stale();                    // an edit is on its way: Save waits for the next file
//     send.onAct((act) => { ... });    // Share, Copy or Save was pressed; the file is the one in hand
//     send.setSaved(idOrPromise);      // the file has a place in Saved: "Copy link" may be offered (when links are on)
//
// The rule for Share and Copy (iOS gives a tap only a short window to start them): both act on the file already in
// hand, inside the click. When the file is not ready yet the click waits for it; if the browser then refuses because
// the tap is used up, nothing breaks and a second tap works. A button that cannot work here is left out, never
// disabled. Without Share and Copy, Save is the filled button and one line says to press and hold the picture.

import { fetchJSON } from "./net.js";
import { announce } from "./ui.js";

const rows = new WeakMap();

/** What this page can do with a file of `mime`. */
export function capabilities(mime = "image/png", name = "picture") {
  const secure = typeof window !== "undefined" && window.isSecureContext === true;
  const clipboard = typeof navigator !== "undefined" ? navigator.clipboard : undefined;
  let copy = secure && !!clipboard && typeof clipboard.write === "function" && typeof ClipboardItem !== "undefined";
  if (copy && typeof ClipboardItem.supports === "function") {
    try { copy = ClipboardItem.supports("image/png") !== false; } catch { /* keep the answer above */ }
  }
  let share = false;
  try {
    if (secure && typeof navigator.canShare === "function" && typeof navigator.share === "function") {
      share = navigator.canShare({ files: [new File([], name, { type: mime })] });
    }
  } catch { share = false; }
  if (copy && mime === "image/gif") {
    // a GIF is copied as a GIF, only where the browser says it takes one (the clipboard has no other way to keep it moving)
    try { copy = typeof ClipboardItem.supports === "function" && ClipboardItem.supports("image/gif") === true; } catch { copy = false; }
  }
  const copyText = secure && !!clipboard && typeof clipboard.writeText === "function";
  return { secure, copy: !!copy && !mime.startsWith("video/"), share, copyText };
}

/** A PNG blob from any image blob (the clipboard takes PNG everywhere). */
export async function toPng(blob) {
  if (blob.type === "image/png") return blob;
  const bitmap = await createImageBitmap(blob);
  try {
    const canvas = document.createElement("canvas");
    canvas.width = bitmap.width;
    canvas.height = bitmap.height;
    canvas.getContext("2d").drawImage(bitmap, 0, 0);
    return await new Promise((resolve, reject) => canvas.toBlob((b) => (b ? resolve(b) : reject(new Error("no png"))), "image/png"));
  } finally {
    bitmap.close?.();
  }
}

/** True when this browser can put text on the clipboard. "Copy link" is left out of the page when it cannot. */
export function canCopyShareLink() {
  return capabilities().copyText;
}

/** Ask the app for the share link of one saved piece (the first time the app uploads the file) and put it on the
 *  clipboard. Resolves to the address, or throws an Error whose message is one sentence for the person.
 *  shortcut: the text is written after the wait, which Safari may refuse on the first tap; a second tap works because
 *  the app then answers at once. */
export async function copyShareLink(saveId, root = document.body.dataset.root || "/") {
  let answer;
  try {
    answer = await fetchJSON(`${root}api/saved/${encodeURIComponent(saveId)}/link`, { method: "POST", key: "share-link", retries: 0 });
  } catch (error) {
    if (error?.aborted) throw error;
    throw new Error(error?.message || "Couldn't make the link");
  }
  try {
    await navigator.clipboard.writeText(answer.url);
  } catch {
    throw new Error("Couldn't copy the link");
  }
  return answer.url;
}

/** Wire one [data-send] element. Calling it twice for the same element returns the same controller. */
export function sendRow(root) {
  if (rows.has(root)) return rows.get(root);
  const q = (act) => root.querySelector(`[data-act="${act}"]`);
  const share = q("share"), copy = q("copy"), save = q("save");
  const copyLink = q("copy-link");                    // only on the page when links are set up (templates/_send.html)
  let savedId = Number.isInteger(Number(root.dataset.saved)) && root.dataset.saved ? Number(root.dataset.saved) : null;   // a number, or a promise of one (the editor)
  const handlers = [];
  let objectUrl = null;
  let fetched = null;                                 // the blob of data-url, once asked for
  let source = {
    ready: () => fetched?.blob ?? null,
    load: () => {
      if (!fetched) {
        const promise = fetch(root.dataset.url).then((r) => {
          if (!r.ok) throw new Error("fetch");
          return r.blob();
        });
        fetched = { promise, blob: null };
        promise.then((b) => { if (fetched?.promise === promise) { fetched.blob = b; } }, () => { fetched = null; });
      }
      return fetched.promise;
    },
    name: () => root.dataset.name || "picture",
    mime: () => root.dataset.mime || "image/jpeg",
  };
  const caps = () => capabilities(source.mime(), source.name());

  function show() {
    const c = caps();
    if (share) share.hidden = !c.share;
    if (copy) copy.hidden = !c.copy;
    // "Copy link" is for a moving piece that has a place in Saved, and only where the browser can write text
    const moving = source.mime() === "image/gif" || source.mime().startsWith("video/");
    if (copyLink) copyLink.hidden = !(c.copyText && moving && savedId != null);
    // the first button on offer is the filled one; Save when it is the only one
    const order = [share, copy, save].filter((b) => b && !b.hidden);
    for (const b of [share, copy, save]) b?.classList.toggle("main", b === order[0]);
    const holder = root.closest(".acts") ?? root;
    let hint = holder.parentElement?.querySelector("[data-hold]");
    const wantHint = !c.share && !c.copy && !source.mime().startsWith("video/");
    if (wantHint && !hint) {
      hint = document.createElement("p");
      hint.className = "hint";
      hint.dataset.hold = "";
      hint.textContent = "Press and hold the picture to share or copy it.";
      holder.after(hint);
    } else if (!wantHint && hint) {
      hint.remove();
    }
    if (save) save.setAttribute("download", source.name());
  }

  function dropUrl() {
    if (objectUrl) URL.revokeObjectURL(objectUrl);
    objectUrl = null;
  }

  /** Point Save at the file in hand, once there is one. */
  function pointSave() {
    const blob = source.ready();
    if (!save || !blob) return;
    dropUrl();
    objectUrl = URL.createObjectURL(blob);
    save.setAttribute("href", objectUrl);
  }

  // A failure is said beside the row (a sighted person sees it) and to the live region; the next success clears it.
  const note = root.closest("section, main, body")?.querySelector("[data-send-error]") ?? null;
  function report(message) {
    announce(message);
    if (!note) return;
    note.textContent = message;
    note.hidden = !message;
  }

  // The pressed control reads its result word for 2 seconds (CSS swaps the two words, the box stays the same size).
  // The live region says it once; the result word is aria-hidden, so a screen reader does not hear it twice.
  const flashing = new WeakMap();
  function unflash(button) {
    if (!button) return;
    clearTimeout(flashing.get(button));
    button.removeAttribute("data-flash");
  }
  function flash(button) {
    if (!button) return;
    unflash(button);
    button.setAttribute("data-flash", "");
    flashing.set(button, setTimeout(() => button.removeAttribute("data-flash"), 2000));
  }

  function fire(act) {
    for (const fn of handlers) {
      try { fn(act); } catch { /* a listener never breaks the buttons */ }
    }
  }

  share?.addEventListener("click", async () => {
    unflash(share);
    fire("share");
    try {
      const blob = source.ready() ?? await source.load();      // when ready, nothing is awaited before navigator.share
      const file = new File([blob], source.name(), { type: blob.type || source.mime() });
      await navigator.share({ files: [file] });
      report("");
      announce("Shared");
      flash(share);
    } catch (error) {
      if (error?.name === "AbortError") return;                // the person closed the share sheet
      report(error?.name === "NotAllowedError" ? "Tap Share again" : "Couldn't share this");
    }
  });

  copy?.addEventListener("click", async () => {
    unflash(copy);
    fire("copy");
    try {
      // Safari needs the ClipboardItem built inside the tap, from a promise for the picture.
      const ready = source.ready();
      const type = source.mime() === "image/gif" ? "image/gif" : "image/png";
      const file = (ready ? Promise.resolve(ready) : source.load()).then((b) => (type === "image/gif" ? b : toPng(b)));
      await navigator.clipboard.write([new ClipboardItem({ [type]: file })]);
      report("");
      announce("Copied");
      flash(copy);
    } catch (error) {
      report(error?.name === "NotAllowedError" ? "Tap Copy again" : "Couldn't copy this");
    }
  });

  let linking = false;                                          // one link request at a time
  copyLink?.addEventListener("click", async () => {
    if (linking) return;
    linking = true;
    unflash(copyLink);
    copyLink.setAttribute("aria-busy", "true");                 // an upload can take a while: the control shows it
    try {
      await copyShareLink(await savedId);
      report("");
      announce("Link copied");
      flash(copyLink);
    } catch (error) {
      if (error?.aborted) return;
      report(error?.message || "Couldn't copy the link");
    } finally {
      linking = false;
      copyLink.removeAttribute("aria-busy");
    }
  });

  // Two presses of Save must save once. A press is ignored while the first is still fetching the file (`saving`) and while
  // Save still reads its success word (data-flash): the word is the proof the file is already on its way to the disk. The
  // press this handler makes itself to start the download (`resaving`) passes, though the word is already showing by then.
  let resaving = false;
  let saving = false;
  save?.addEventListener("click", async (event) => {
    if (!resaving && (saving || save.hasAttribute("data-flash"))) { event.preventDefault(); return; }
    if (!resaving) { unflash(save); fire("save"); }
    if (objectUrl || (root.dataset.url && save.getAttribute("href") === root.dataset.url)) { announce("Saved"); flash(save); return; }
    event.preventDefault();                                    // no file in hand yet: wait for it, then download
    saving = true;
    try {
      await source.load();
      pointSave();
      report("");
      announce("Saved");
      flash(save);
      resaving = true;
      save.click();
      resaving = false;
    } catch {
      resaving = false;
      report("Couldn't save this");
    } finally {
      saving = false;
    }
  });

  const controller = {
    setSource(next) { source = { ...source, ...next }; show(); },
    changed() { dropUrl(); pointSave(); show(); },
    /** The file in hand is out of date (an edit is on its way): Save waits for the next one. */
    stale() { dropUrl(); save?.setAttribute("href", "#"); unflash(save); },   // an edit makes a new file: its Save is not a second press
    onAct(fn) { handlers.push(fn); },
    /** The saved id of the file in hand (a number or a promise of one), or null when it has none. */
    setSaved(id) { savedId = id ?? null; show(); },
  };
  rows.set(root, controller);
  show();
  if (root.dataset.url && (caps().share || caps().copy)) source.load().catch(() => {});   // ready before the tap
  return controller;
}

for (const root of document.querySelectorAll("[data-send]")) sendRow(root);
