// The picture: the finished file from the server, shown as an image.
//
// A request is debounced (about 150 ms) and the one before it is aborted (net.js, one key). The last picture stays up
// until the next arrives, so nothing flickers or jumps. While the scrubber is dragged a small frame already loaded
// stands in for the picture; the exact one is asked for on release.

import { cancel, fetchBlob } from "./net.js";
import { busy } from "./ui.js";

const DEBOUNCE_MS = 150;

export function createPicture({ img, fail, retry, figure, href, onChange, onMissing }) {
  let latest = 0;                    // number of the newest request
  let failed = 0;                    // number of the request that failed last, so a click can ask again
  let shown = 0;                     // number of the request whose picture is on screen
  let blob = null;                   // the picture on screen, once a render has arrived
  let objectUrl = null;
  let last = null;                   // { path, body } of the newest request
  let timer = 0;
  const waiters = [];                // { resolve, reject } of load() calls, answered by the newest request
  let firstDone;
  const first = new Promise((resolve) => { firstDone = resolve; });   // the first picture has arrived (or failed)

  function settle(error, value) {
    for (const w of waiters.splice(0)) (error ? w.reject(error) : w.resolve(value));
  }

  async function run(number, request) {
    try {
      let missing = "";
      const result = await fetchBlob(href(request.path), { method: "POST", body: request.body, key: "render",
        onResponse: (r) => { missing = decodeURIComponent(r.headers.get("X-Plexiac-Caption-Missing") ?? ""); } });
      if (number !== latest) return;                       // a newer request exists: its answer is the one that counts
      const url = URL.createObjectURL(result);
      img.src = url;
      try { await img.decode(); } catch { /* the load event below still tells us */ }
      if (number !== latest) { URL.revokeObjectURL(url); return; }
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      objectUrl = url;
      blob = result;
      shown = number;
      onMissing?.(missing);                                // the characters no font draws, or ""
      if (fail.contains(document.activeElement)) document.getElementById("caption")?.focus({ preventScroll: true });
      fail.hidden = true;
      busy(figure, false);
      onChange?.(blob);
      firstDone();
      settle(null, blob);
    } catch (error) {
      if (error.aborted || number !== latest) return;
      failed = number;
      onMissing?.("");                                     // the note belonged to a picture this render did not replace
      fail.hidden = false;
      busy(figure, false);
      firstDone();
      settle(error);
    }
  }

  return {
    /** Ask for a picture. `now` skips the debounce (the first one, Try again). */
    request(request, { now = false } = {}) {
      last = request;
      const number = ++latest;
      busy(figure, true);
      clearTimeout(timer);
      if (now) run(number, request);
      else timer = setTimeout(() => run(number, request), DEBOUNCE_MS);
    },
    /** The scrubber is moving: drop what is in flight and show a small frame until the exact one is asked for. */
    preview(url) {
      clearTimeout(timer);
      latest++;
      cancel("render");
      busy(figure, true);
      if (img.getAttribute("src") !== url) img.src = url;
    },
    retry() { if (last) this.request(last, { now: true }); },
    /** The finished picture on screen when it matches the newest request, else null. */
    ready: () => (shown === latest ? blob : null),
    /** The picture for the newest request, waiting for it when it is not here yet. */
    load() {
      if (shown === latest && blob) return Promise.resolve(blob);
      if (!last) return Promise.reject(new Error("There is no picture yet."));
      if (failed === latest) this.request(last, { now: true });      // the click asks again
      return new Promise((resolve, reject) => waiters.push({ resolve, reject }));
    },
    first,
    setAlt(text) { img.alt = text; },
    retryButton: retry,
    figure,
  };
}

/**
 * A file made in the background, with no picture of its own (the finished strip): the same rules as the picture. A
 * request is debounced and the one before it is aborted; the newest request's file is `ready()` when it has arrived and
 * `load()` waits for it, so Share and Copy act on a file already in hand inside the click.
 */
export function createRenderer({ href, key, onChange }) {
  let latest = 0;
  let failed = 0;
  let shown = 0;
  let blob = null;
  let timer = 0;
  let last = null;
  const waiters = [];

  async function run(number, request) {
    try {
      const result = await fetchBlob(href(request.path), { method: "POST", body: request.body, key });
      if (number !== latest) return;
      blob = result;
      shown = number;
      onChange?.(blob);
      for (const w of waiters.splice(0)) w.resolve(blob);
    } catch (error) {
      if (error.aborted || number !== latest) return;
      failed = number;
      for (const w of waiters.splice(0)) w.reject(error);
    }
  }

  return {
    request(request, { now = false } = {}) {
      last = request;
      const number = ++latest;
      clearTimeout(timer);
      if (now) run(number, request);
      else timer = setTimeout(() => run(number, request), DEBOUNCE_MS);
    },
    /** Nothing is wanted now (another mode is open): drop what is in flight and the file in hand. */
    drop() {
      clearTimeout(timer);
      latest++;
      cancel(key);
      blob = null;
      last = null;
      for (const w of waiters.splice(0)) w.reject(new Error("There is no file."));
    },
    ready: () => (shown === latest ? blob : null),
    load() {
      if (shown === latest && blob) return Promise.resolve(blob);
      if (!last) return Promise.reject(new Error("There is no file yet."));
      if (failed === latest) this.request(last, { now: true });      // the click asks again
      return new Promise((resolve, reject) => waiters.push({ resolve, reject }));
    },
  };
}
