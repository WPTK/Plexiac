// Result thumbnails. An <img data-src> is loaded only when it is near the viewport, four at a time. The picture is
// fetched (so a 429 can be retried after its Retry-After, by net.js) and shown from a blob. A failure leaves the
// neutral placeholder. Requests for pictures that left the page are aborted.

import { fetchBlob } from "./net.js";

const MAX_IN_FLIGHT = 4;
const queue = [];                    // images waiting for a slot
const running = new Map();           // img -> AbortController
const urls = new WeakMap();          // img -> object URL it shows

const observer = "IntersectionObserver" in window
  ? new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      observer.unobserve(entry.target);
      queue.push(entry.target);
    }
    pump();
  }, { rootMargin: "400px 0px" })
  : null;

function pump() {
  while (running.size < MAX_IN_FLIGHT && queue.length) {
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
    img.src = url;
    delete img.dataset.src;
  } catch {
    // shortcut: any failure keeps the placeholder and is not retried until the results are reloaded
  } finally {
    running.delete(img);
    pump();
  }
}

function scan(root) {
  const images = root.matches?.("img[data-src]") ? [root] : [];
  images.push(...(root.querySelectorAll?.("img[data-src]") ?? []));
  for (const img of images) {
    if (observer) observer.observe(img); else { queue.push(img); pump(); }
  }
}

function dropped(root) {
  const images = root.matches?.("img") ? [root] : [];
  images.push(...(root.querySelectorAll?.("img") ?? []));
  for (const img of images) {
    running.get(img)?.abort();
    const url = urls.get(img);
    if (url) { URL.revokeObjectURL(url); urls.delete(img); }
  }
}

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
