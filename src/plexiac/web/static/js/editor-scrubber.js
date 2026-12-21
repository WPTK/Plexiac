// The scrubber: a native range input laid over a strip of 12 small frames, a head, and the time with a chevron on
// each side. Positions are set through CSS custom properties (--x on the head), never style attributes.
//
//   drag     the nearest small frame already loaded is shown enlarged and the time updates; the exact frame is asked
//            for on release (onCommit)
//   tap      on the strip moves there
//   chevron  one tap is one real frame; holding repeats, frame by frame for half a second, then second by second;
//            the window slides when the head reaches an end
//   keys     arrows one frame, Page Up and Page Down one second, Home and End the ends of the window

import { fetchJSON } from "./net.js";
import { announce } from "./ui.js";
import {
  DEFAULT_FRAME_MS, WINDOW_MS, clamp, formatClock, holdStep, nearestIndex, percentIn, slideWindow, stepFrames,
  windowAround,
} from "./make-core.js";

const HOLD_DELAY_MS = 350;      // a press shorter than this is a tap
const HOLD_TICK_MS = 90;
const THUMB_HEIGHT = 120;
const THUMB_COUNT = 12;

/**
 * A chevron: a tap is one step (`once`); holding repeats (`tick`, given { frames } for the first half second and
 * { ms } after that, both for a forward step; the caller applies the direction) and `finish` runs when the hold ends.
 * A keyboard press (a click with no pointer) is one step too.
 */
export function bindStep(button, { once, tick, finish }) {
  let delay = 0, timer = 0, started = 0, ticked = false;
  const stop = () => {
    clearTimeout(delay);
    clearInterval(timer);
    if (ticked) finish();
    ticked = false;
  };
  button.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    once();
    started = performance.now();
    ticked = false;
    delay = setTimeout(() => {
      started = performance.now();
      timer = setInterval(() => {
        tick(holdStep(performance.now() - started, 1));
        ticked = true;
      }, HOLD_TICK_MS);
    }, HOLD_DELAY_MS);
  });
  for (const type of ["pointerup", "pointercancel", "pointerleave"]) button.addEventListener(type, stop);
  button.addEventListener("click", (event) => {
    if (event.detail !== 0) return;                 // a pointer press was handled above; this is the keyboard
    once();
  });
  button.addEventListener("contextmenu", (event) => event.preventDefault());
}

export function createScrubber({ root, itemId, durationMs, t, href, onPreview, onCommit, afterFirstPicture = Promise.resolve() }) {
  const range = root.querySelector("#scrubber");
  const clock = root.querySelector("#clock");
  const head = root.querySelector("#head");
  const thumbs = root.querySelector("#thumbs");
  let frameMs = DEFAULT_FRAME_MS;
  let win = windowAround(t, durationMs);
  let times = [];                  // the moments of the 12 small frames
  let urls = [];                   // and their addresses
  let now = t;
  let dragging = false;
  let previewed = false;           // the drag showed a small frame, so the exact one is still owed
  const last = () => (durationMs > 0 ? durationMs - 1 : Infinity);

  function paint() {
    range.min = String(win.start);
    range.max = String(win.end);
    range.value = String(now);
    head.style.setProperty("--x", percentIn(now, win).toFixed(2));
    const text = formatClock(now, true);
    clock.textContent = text;
    range.setAttribute("aria-valuetext", text);
  }

  async function loadStrip() {
    const center = Math.round((win.start + win.end) / 2);
    const mine = win;
    try {
      const list = await fetchJSON(`${href("/api/strip")}?item=${itemId}&t=${center}&span=${WINDOW_MS}&count=${THUMB_COUNT}&h=${THUMB_HEIGHT}`,
        { key: "strip" });
      if (mine !== win) return;
      times = list.map((p) => p.t);
      urls = list.map((p) => href(p.url));
      if (times.length > 1) { win = { start: times[0], end: times[times.length - 1] }; paint(); }
      const settled = win;
      await afterFirstPicture;                 // the big picture is asked for first; the small frames wait their turn
      if (settled !== win) return;
      thumbs.replaceChildren(...urls.map((src) => {
        const image = new Image();
        image.alt = "";
        image.draggable = false;            // a press and a move on it must not start the browser's own picture drag
        image.width = 213;
        image.height = 120;
        image.decoding = "async";
        image.src = src;
        return image;
      }));
    } catch (error) {
      if (!error.aborted) { times = []; urls = []; thumbs.replaceChildren(); }   // the scrubber still works without pictures
    }
  }

  /** Move to `t`, sliding the window when it is outside. Returns the moment actually used. */
  function place(next) {
    now = clamp(Math.round(next), 0, last());
    const slid = slideWindow(win, now, durationMs);
    if (slid !== win) { win = slid; loadStrip(); }
    paint();
    return now;
  }

  function preview() {
    const i = nearestIndex(times, now);
    if (i >= 0) { onPreview(urls[i]); previewed = true; }
  }

  function commit(speak = false) {
    previewed = false;
    onCommit(now);
    if (speak) announce(formatClock(now, true));
  }

  // dragging and tapping the strip
  range.addEventListener("pointerdown", () => { dragging = true; });
  const endDrag = () => {
    dragging = false;
    // Dragging away and back to the start fires no "change"; once that event has had its turn, ask for the exact frame.
    setTimeout(() => { if (previewed) commit(true); }, 0);
  };
  window.addEventListener("pointerup", endDrag);
  window.addEventListener("pointercancel", endDrag);
  range.addEventListener("input", () => {
    now = clamp(Number(range.value), 0, last());
    paint();
    if (dragging) preview(); else commit();
  });
  range.addEventListener("change", () => {
    now = clamp(Number(range.value), 0, last());
    commit(true);
  });

  range.addEventListener("keydown", (event) => {
    let next = null;
    switch (event.key) {
      case "ArrowLeft": case "ArrowDown": next = stepFrames(now, -1, frameMs); break;
      case "ArrowRight": case "ArrowUp": next = stepFrames(now, 1, frameMs); break;
      case "PageUp": next = now + 1000; break;
      case "PageDown": next = now - 1000; break;
      case "Home": next = win.start; break;
      case "End": next = Math.min(win.end, last()); break;
      default: return;
    }
    event.preventDefault();
    place(next);
    commit();
  });

  // the chevrons: a tap steps one frame; a hold repeats
  for (const button of root.querySelectorAll("[data-step]")) {
    const direction = Number(button.dataset.step);
    bindStep(button, {
      once() { place(stepFrames(now, direction, frameMs)); commit(true); },
      tick(step) { place(step.frames ? stepFrames(now, step.frames * direction, frameMs) : now + step.ms * direction); preview(); },
      finish() { commit(true); },
    });
  }

  paint();
  loadStrip();
  fetchJSON(`${href("/api/items/" + itemId + "/media")}`, { key: "media", retries: 1 })
    .then((media) => { if (media.frame_ms > 0) frameMs = media.frame_ms; }, () => {});

  return {
    get t() { return now; },
    /** Go to `next` from outside (a script line); the caller commits. */
    moveTo(next) { place(next); return now; },
  };
}
