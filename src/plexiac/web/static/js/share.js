// Sharing: Copy, Share, Save, Keep and Copy link. Every choice is a feature test, never a browser name.
//
//   import { initOutputBar, capabilities } from "./share.js";
//   const bar = initOutputBar(document.querySelector("[data-output]"), {
//     getBlob: () => Promise<Blob>, fileName: "name.jpg", mime: "image/jpeg",
//     linkUrl: "/scene/3?t=1000", keepBody: () => ({ from: "meme", ... }), animated: false });
//   bar.update({ fileName, mime });   // when the picture changes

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

function absolute(path) {
  return new URL(path, window.location.href).href;
}

export function initOutputBar(root, options) {
  const opts = { ...options };
  const q = (act) => root.querySelector(`[data-act="${act}"]`);
  const copy = q("copy"), share = q("share"), save = q("save"), keep = q("keep"), link = q("link");
  const hint = root.querySelector("[data-role=hint]");
  const linkField = root.querySelector("[data-role=linkfield]");
  let saveUrl = null;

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

  async function blobNow() {
    const blob = await opts.getBlob();
    if (!blob) throw new Error("There is no picture yet.");
    return blob;
  }

  copy?.addEventListener("click", async () => {
    try {
      // Safari needs the ClipboardItem built from a promise created inside the click.
      const png = Promise.resolve(opts.getBlob()).then((b) => { if (!b) throw new Error("none"); return toPng(b); });
      await navigator.clipboard.write([new ClipboardItem({ "image/png": png })]);
      flash(copy, true, "Copied", "");
    } catch {
      flash(copy, false, "", "Could not copy");
    }
  });

  share?.addEventListener("click", async () => {
    try {
      const blob = await blobNow();
      const file = new File([blob], opts.fileName || "picture", { type: blob.type || opts.mime });
      await navigator.share({ files: [file] });
      flash(share, true, "Shared", "");
    } catch (error) {
      if (error?.name === "AbortError") return;      // the person closed the share sheet
      flash(share, false, "", "Could not share");
    }
  });

  save?.addEventListener("click", async (event) => {
    if (save.dataset.static !== undefined || !opts.getBlob) { flash(save, true, "Saving", ""); return; }
    event.preventDefault();
    try {
      const blob = await blobNow();
      if (saveUrl) URL.revokeObjectURL(saveUrl);
      saveUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = saveUrl;
      a.download = opts.fileName || "picture";
      document.body.append(a);
      a.click();
      a.remove();
      flash(save, true, "Saving", "");
    } catch {
      flash(save, false, "", "Could not save");
    }
  });

  keep?.addEventListener("click", async () => {
    if (!opts.keepBody) return;
    keep.setAttribute("aria-busy", "true");
    keep.disabled = true;
    try {
      const root_ = document.body.dataset.root || "/";
      const entry = await fetchJSON(`${root_}api/saved`, { method: "POST", body: opts.keepBody(), key: "keep", retries: 0 });
      const a = document.createElement("a");
      a.className = "btn btn-primary";
      a.href = `${root_}saved/${entry.id}`;
      a.textContent = "Kept. Open it in Saved";
      keep.replaceWith(a);
      announce("Kept in Saved");
    } catch (error) {
      keep.removeAttribute("aria-busy");
      keep.disabled = false;
      flash(keep, false, "", error.aborted ? "Cancelled" : (error.message || "Could not keep"));
    }
  });

  link?.addEventListener("click", async () => {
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
    /** Tell the bar the picture changed (a new file name or type). */
    update(next) { Object.assign(opts, next); show(); },
    destroy() { if (saveUrl) URL.revokeObjectURL(saveUrl); },
  };
}
