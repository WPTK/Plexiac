// The picture: the finished file from the server, shown as an image.
//
// A request is debounced (about 150 ms) and the one before it is aborted (net.js, one key). The last picture stays up
// until the next arrives, so nothing flickers or jumps. While the scrubber is dragged a small frame already loaded
// stands in for the picture; the exact one is asked for on release.

import { cancel, fetchBlob } from "./net.js";

const DEBOUNCE_MS = 150;

export function createPicture({ img, fail, retry, figure, href, onChange }) {
  let latest = 0;                    // number of the newest request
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
      const result = await fetchBlob(href(request.path), { method: "POST", body: request.body, key: "render" });
      if (number !== latest) return;                       // a newer request exists: its answer is the one that counts
      const url = URL.createObjectURL(result);
      img.src = url;
      try { await img.decode(); } catch { /* the load event below still tells us */ }
      if (number !== latest) { URL.revokeObjectURL(url); return; }
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      objectUrl = url;
      blob = result;
      shown = number;
      if (fail.contains(document.activeElement)) document.getElementById("caption")?.focus({ preventScroll: true });
      fail.hidden = true;
      onChange?.(blob);
      firstDone();
      settle(null, blob);
    } catch (error) {
      if (error.aborted || number !== latest) return;
      fail.hidden = false;
      firstDone();
      settle(error);
    }
  }

  return {
    /** Ask for a picture. `now` skips the debounce (the first one, Try again). */
    request(request, { now = false } = {}) {
      last = request;
      const number = ++latest;
      clearTimeout(timer);
      if (now) run(number, request);
      else timer = setTimeout(() => run(number, request), DEBOUNCE_MS);
    },
    /** The scrubber is moving: drop what is in flight and show a small frame until the exact one is asked for. */
    preview(url) {
      clearTimeout(timer);
      latest++;
      cancel("render");
      if (img.getAttribute("src") !== url) img.src = url;
    },
    retry() { if (last) this.request(last, { now: true }); },
    /** The finished picture on screen when it matches the newest request, else null. */
    ready: () => (shown === latest ? blob : null),
    /** The picture for the newest request, waiting for it when it is not here yet. */
    load() {
      if (shown === latest && blob) return Promise.resolve(blob);
      if (!last) return Promise.reject(new Error("There is no picture yet."));
      return new Promise((resolve, reject) => waiters.push({ resolve, reject }));
    },
    first,
    setAlt(text) { img.alt = text; },
    retryButton: retry,
    figure,
  };
}
