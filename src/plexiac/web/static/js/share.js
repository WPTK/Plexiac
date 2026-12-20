// Sharing: Copy, Share, Save, Keep and Copy link. Every choice is a feature test, never a browser name.
//
//   import { initOutputBar, capabilities } from "./share.js";
//   const bar = initOutputBar(document.querySelector("[data-output]"), {
//     getBlob: () => Promise<Blob>, fileName: "name.jpg", mime: "image/jpeg",
//     linkUrl: "/scene/3?t=1000", keepBody: () => ({ from: "meme", ... }), animated: false });
//   bar.update({ fileName, mime });   // when the picture changes
//   bar.prepare(blobOrPromise);       // the finished picture, ready before anyone taps
//   bar.invalidate();                 // the picture is out of date (an edit is on its way)
//
// The rule for Share, Copy and Save (iOS gives a tap only a short window to start them): the picture is made ready
// ahead of the tap, and when it is ready the tap calls navigator.share / clipboard.write / the download link straight
// away, with no await in front of it. When it is not ready the tap waits for it, and if the browser then refuses
// because the tap is used up, the person is told to tap again (the picture is ready by then).

import { fetchJSON } from "./net.js";
import { announce } from "./ui.js";

const FLASH_MS = 2000;

/** What this page can do with a picture of `mime`. Animated files are never copied as images. */
export function capabilities(mime = "image/png", fileName = "picture") {
  const secure = typeof window !== "undefined" && window.isSecureContext === true;
  const clipboard = typeof navigator !== "undefined" ? navigator.clipboard : undefined;
  const copyImage = secure && !!clipboard && typeof clipboard.write === "function" && typeof ClipboardItem !== "undefined";
  let share = false;
  try {
    if (typeof navigator.canShare === "function" && typeof navigator.share === "function") {
      share = navigator.canShare({ files: [new File([], fileName, { type: mime })] });
    }
  } catch { share = false; }
  const copyText = secure && !!clipboard && typeof clipboard.writeText === "function";
  return { secure, copyImage, share, copyText };
}

/** A PNG blob from any image blob (the clipboard takes PNG everywhere). */
export async function toPng(blob) {
  if (blob.type === "image/png") return blob;
  const bitmap = await createImageBitmap(blob);
  try {
    let canvas;
    if (typeof OffscreenCanvas !== "undefined") {
      canvas = new OffscreenCanvas(bitmap.width, bitmap.height);
    } else {
      canvas = document.createElement("canvas");
      canvas.width = bitmap.width;
      canvas.height = bitmap.height;
    }
    canvas.getContext("2d").drawImage(bitmap, 0, 0);
    if (canvas.convertToBlob) return await canvas.convertToBlob({ type: "image/png" });
    return await new Promise((resolve, reject) => canvas.toBlob((b) => (b ? resolve(b) : reject(new Error("no png"))), "image/png"));
  } finally {
    bitmap.close?.();
  }
}

function flash(button, ok, doneText, failText) {
  if (!button) return;
  const label = button.querySelector("[data-label]");
  const original = button.dataset.original ?? label?.textContent ?? "";
  button.dataset.original = original;
  button.dataset.state = ok ? "ok" : "error";
  if (label) label.textContent = ok ? doneText : failText;
  clearTimeout(button._flash);
  button._flash = setTimeout(() => {
    delete button.dataset.state;
    if (label) label.textContent = original;
  }, FLASH_MS);
  announce(ok ? doneText : failText);
}

/** Another action is starting: whatever the live region still says belongs to an earlier one. */
function clearStatus() {
  announce("");
}

function absolute(path) {
  return new URL(path, window.location.href).href;
}

/** True when this browser can put text on the clipboard. "Copy link" is left out of the page when it cannot. */
export function canCopyShareLink() {
  return capabilities().copyText;
}

/** Copy the share link of one saved piece: ask the app for it (the first time the app uploads the file), put it on
 *  the clipboard and say "Link copied". One sentence goes in `errorEl` when it fails. Resolves to true or false.
 *
 *  The clipboard is written from the tap with a promise for the text, so Safari accepts it after the wait. */
export async function copyShareLink(saveId, { errorEl = null, root = document.body.dataset.root || "/" } = {}) {
  const say = (message) => { if (errorEl) { errorEl.textContent = message; errorEl.hidden = !message; } };
  say("");
  clearStatus();
  const address = fetchJSON(`${root}api/saved/${encodeURIComponent(saveId)}/link`, { method: "POST", key: "share-link", retries: 0 })
    .then((answer) => answer.url);
  try {
    if (typeof ClipboardItem !== "undefined" && typeof navigator.clipboard?.write === "function") {
      const text = address.then((url) => new Blob([url], { type: "text/plain" }));
      await navigator.clipboard.write([new ClipboardItem({ "text/plain": text })]);
    } else {
      await navigator.clipboard.writeText(await address);
    }
  } catch (error) {
    const fromApp = await address.then(() => null, (e) => e);
    if (fromApp?.aborted) return false;
    say(fromApp ? fromApp.message : "Could not copy the link.");
    return false;
  }
  announce("Link copied");
  return true;
}

export function initOutputBar(root, options) {
  const opts = { ...options };
  const q = (act) => root.querySelector(`[data-act="${act}"]`);
  const copy = q("copy"), share = q("share"), save = q("save"), keep = q("keep"), link = q("link");
  const hint = root.querySelector("[data-role=hint]");
  const linkField = root.querySelector("[data-role=linkfield]");
  let fallbackHref = save?.getAttribute("href") ?? null;   // what Save links to until a finished picture is ready
  let saveUrl = null;                                      // object URL of the ready picture
  let ready = null;                                        // the finished Blob, once known
  let pending = null;                                      // the promise for it

  function show() {
    const caps = capabilities(opts.mime || "image/png", opts.fileName || "picture");
    const animated = !!opts.animated;
    if (copy) copy.hidden = animated || !caps.copyImage;
    if (hint) hint.hidden = animated || caps.copyImage;
    if (share) share.hidden = !caps.share;
    if (keep) keep.hidden = !opts.keepBody;
    if (save && opts.fileName) save.setAttribute("download", opts.fileName);
  }
  show();

  const isStaticSave = () => save?.dataset.static !== undefined || !opts.getBlob;

  function dropSaveUrl() {
    if (saveUrl) URL.revokeObjectURL(saveUrl);
    saveUrl = null;
    if (save && !isStaticSave() && fallbackHref !== null) save.setAttribute("href", fallbackHref);
  }

  /** Make `source` (a Blob or a promise for one) the picture that is ready, and point Save at it. */
  function prepare(source) {
    ready = null;
    const mine = Promise.resolve(source);
    pending = mine;
    mine.then((blob) => {
      if (pending !== mine || !blob) return;
      ready = blob;
      if (save && !isStaticSave()) {
        if (saveUrl) URL.revokeObjectURL(saveUrl);
        saveUrl = URL.createObjectURL(blob);
        save.setAttribute("href", saveUrl);
      }
    }).catch(() => { if (pending === mine) pending = null; });
    return mine;
  }

  function invalidate() {
    ready = null;
    pending = null;
    dropSaveUrl();
  }

  /** The picture, waiting for it when it is not ready yet. */
  async function blobNow() {
    if (ready) return ready;
    const blob = await (pending ?? prepare(opts.getBlob()));
    if (!blob) throw new Error("There is no picture yet.");
    return blob;
  }

  copy?.addEventListener("click", async () => {
    clearStatus();
    const wasReady = ready !== null;
    try {
      // Safari needs the ClipboardItem built inside the tap, from a promise for the picture.
      const png = Promise.resolve(ready ?? pending ?? prepare(opts.getBlob())).then((b) => { if (!b) throw new Error("none"); return toPng(b); });
      await navigator.clipboard.write([new ClipboardItem({ "image/png": png })]);
      flash(copy, true, "Copied", "");
    } catch (error) {
      if (error?.name === "NotAllowedError" && !wasReady) flash(copy, true, "Ready. Tap Copy again.", "");
      else flash(copy, false, "", "Could not copy");
    }
  });

  share?.addEventListener("click", async () => {
    clearStatus();
    if (!capabilities(opts.mime || "image/png", opts.fileName || "picture").share) {
      flash(share, false, "", "Sharing is not available here");
      return;
    }
    const wasReady = ready !== null;
    try {
      const blob = ready ?? await blobNow();      // when ready, nothing is awaited before navigator.share
      const file = new File([blob], opts.fileName || "picture", { type: blob.type || opts.mime });
      await navigator.share({ files: [file] });
      flash(share, true, "Shared", "");
    } catch (error) {
      if (error?.name === "AbortError") { flash(share, false, "", "Not shared"); return; }      // the person closed the share sheet
      if (error?.name === "NotAllowedError" && !wasReady) flash(share, true, "Ready. Tap Share again.", "");
      else flash(share, false, "", "Could not share");
    }
  });

  save?.addEventListener("click", async (event) => {
    clearStatus();
    if (isStaticSave() || saveUrl) { flash(save, true, "Saving", ""); return; }   // the link already points at the file
    event.preventDefault();
    try {
      await blobNow();
      flash(save, true, "Saving", "");
      save.click();                                  // now the link has its href, so this downloads
    } catch {
      flash(save, false, "", "Could not save");
    }
  });

  let keeping = false;
  keep?.addEventListener("click", async () => {
    if (!opts.keepBody || keeping) return;
    clearStatus();
    keeping = true;
    keep.setAttribute("aria-busy", "true");          // not disabled: a disabled button would drop keyboard focus
    try {
      const root_ = document.body.dataset.root || "/";
      const entry = await fetchJSON(`${root_}api/saved`, { method: "POST", body: opts.keepBody(), key: "keep", retries: 0 });
      const a = document.createElement("a");
      a.className = "btn btn-primary";
      a.href = `${root_}saved/${entry.id}`;
      a.textContent = "Kept. Open it in Saved";
      const hadFocus = document.activeElement === keep || document.activeElement === document.body;
      keep.replaceWith(a);
      if (hadFocus) a.focus();
      announce("Kept in Saved");
    } catch (error) {
      keep.removeAttribute("aria-busy");
      flash(keep, false, "", error.aborted ? "Cancelled" : (error.message || "Could not keep"));
    } finally {
      keeping = false;
    }
  });

  link?.addEventListener("click", async () => {
    clearStatus();
    const target = absolute(typeof opts.linkUrl === "function" ? opts.linkUrl() : opts.linkUrl);
    const caps = capabilities();
    if (caps.copyText) {
      try {
        await navigator.clipboard.writeText(target);
        flash(link, true, "Link copied", "");
        return;
      } catch { /* fall through to the field */ }
    }
    if (linkField) {
      linkField.hidden = false;
      const input = linkField.querySelector("input");
      input.value = target;
      input.focus();
      input.select();
      announce("The link is selected. Copy it with your keyboard or menu.");
    } else {
      flash(link, false, "", "Could not copy the link");
    }
  });

  return {
    /** Tell the bar the picture changed (a new file name, type or fallback link). */
    update(next) {
      const { saveHref, ...rest } = next;
      Object.assign(opts, rest);
      if (saveHref !== undefined) { fallbackHref = saveHref; if (!saveUrl && save && !isStaticSave()) save.setAttribute("href", saveHref); }
      show();
    },
    prepare,
    invalidate,
    /** True when Share or Copy is on offer, so a page knows whether fetching the picture early is worth it. */
    wants: () => !!(share && !share.hidden) || !!(copy && !copy.hidden),
    destroy() { dropSaveUrl(); },
  };
}
