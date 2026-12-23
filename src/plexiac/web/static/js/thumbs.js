// Result thumbnails. An <img data-src> is loaded only when it is near the viewport, three at a time for the whole page
// (across result swaps), and only once the results have stopped changing for SETTLE_MS: while someone is typing, every
// intermediate list is swapped in and out, and none of them may start a picture. The picture is fetched (so a 429 can
// be retried after its Retry-After, by net.js) and shown from a blob. A failure leaves the neutral placeholder.
// Requests for pictures that left the page are aborted and give their slot back.

import { fetchBlob } from "./net.js";

const MAX_IN_FLIGHT = 3;                 // the server renders three at a time; a fourth waits and is refused (429) on a slow cold start
const SETTLE_MS = 300;
let settled = false;                 // no swap of the results for SETTLE_MS
let settleTimer = 0;
const queue = [];                    // images waiting for a slot
const running = new Map();           // img -> AbortController
const urls = new WeakMap();          // img -> the temporary address it shows
const reading = new WeakSet();       // pictures the browser has not finished reading yet

const observer = "IntersectionObserver" in window
  ? new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      observer.unobserve(entry.target);
      enqueue(entry.target);
    }
    pump();
  }, { rootMargin: "400px 0px" })
  : null;

// A queued picture is on its way (app.css pulses its box); one the observer has not reached may never be asked for.
function enqueue(img) {
  img.dataset.due = "";
  queue.push(img);
}

// Called whenever pictures arrive on or leave the page: nothing starts until the page has been quiet for SETTLE_MS.
function unsettle() {
  settled = false;
  clearTimeout(settleTimer);
  settleTimer = setTimeout(() => { settled = true; pump(); }, SETTLE_MS);
}

function pump() {
  while (settled && running.size < MAX_IN_FLIGHT && queue.length) {
    const img = queue.shift();
    if (!img.isConnected || !img.dataset.src) continue;   // replaced while waiting
    load(img);
  }
}

async function load(img) {
  const controller = new AbortController();
  running.set(img, controller);
  try {
    const blob = await fetchBlob(img.dataset.src, { signal: controller.signal, retries: 3 });
    if (!img.isConnected) return;
    const url = URL.createObjectURL(blob);
    urls.set(img, url);
    reading.add(img);
    const read = () => { reading.delete(img); if (!img.isConnected) release(img); };
    img.addEventListener("load", read, { once: true });
    img.addEventListener("error", read, { once: true });
    img.src = url;
    delete img.dataset.src;
  } catch (e) {
    // shortcut: any failure keeps the placeholder and is not retried until the results are reloaded
    if (!e.aborted) img.dataset.failed = "";     // a cancelled load (the page was restored, the picture left) is not a failure
  } finally {
    running.delete(img);
    pump();
  }
}

// A picture's temporary address lives as long as the picture is on the page, so that opening or saving the picture
// from the browser's own menu works, and is given back once the picture has left AND the browser has finished reading
// it: withdrawing an address that is still being read is a failed load (WebKit says so in the console).
function release(img) {
  const url = urls.get(img);
  if (!url) return;
  urls.delete(img);
  URL.revokeObjectURL(url);
}

function scan(root) {
  const images = root.matches?.("img[data-src]") ? [root] : [];
  images.push(...(root.querySelectorAll?.("img[data-src]") ?? []));
  if (images.length) unsettle();
  for (const img of images) {
    if (observer) observer.observe(img); else { enqueue(img); pump(); }
  }
}

function dropped(root) {
  const images = root.matches?.("img") ? [root] : [];
  images.push(...(root.querySelectorAll?.("img") ?? []));
  if (images.length) unsettle();
  for (const img of images) {
    observer?.unobserve(img);
    const waiting = queue.indexOf(img);
    if (waiting >= 0) queue.splice(waiting, 1);
    running.get(img)?.abort();
    if (!reading.has(img)) release(img);
  }
}

// A page restored from the back/forward cache comes back with whatever loads were in flight when it was frozen, and those
// may never finish. Give every slot back, queue the pictures again and start only once the page is quiet.
window.addEventListener("pageshow", (event) => {
  if (!event.persisted) return;
  unsettle();
  for (const [img, controller] of [...running]) {
    if (!queue.includes(img)) queue.push(img);
    controller.abort();
  }
});

// Watches the whole body for results coming and going, so replacing the results region (or the body itself) cannot
// leave it watching a detached element.
function start() {
  const inResults = (node) => node.closest?.("#results-region") ?? null;
  const first = document.getElementById("results-region");
  if (first) scan(first);
  new MutationObserver((records) => {
    for (const record of records) {
      for (const node of record.removedNodes) if (node.nodeType === 1) dropped(node);
      for (const node of record.addedNodes) {
        if (node.nodeType !== 1) continue;
        if (node.id === "results-region" || inResults(node) || node.querySelector?.("#results-region")) scan(node);
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
}

start();
