// GIF mode: two ends over one strip of small frames (about 8 seconds), a start time and an end time each with its own
// chevrons, the length between them, and the button that makes the GIF.
//
//   the ends     two native range inputs, one per end, laid over the strip. Each is wider than the strip by the width of
//                its thumb and shifted so the thumb lies outside the end it holds: the touch area is much wider than the
//                drawn end and grows outward only, and the two never cross. Positions of the drawn parts go through the
//                custom properties --x and --w.
//   keys         arrows one frame, Page Up and Page Down one second, Home and End the ends of the window
//   the span     opens on the line at the moment (line start to line end); it never passes the cap from
//                /api/media/limits: an end that would pass it pushes the other end along
//   the picture  the frame at the end that moved last (the start when the mode opens), with the caption on it
//   the script   the lines inside the span are the highlighted ones; a tap stretches, takes out or moves the span
//   Make GIF     one request, POST /api/clip. While it runs: "Making GIF", a bar with no number (the server does not say
//                how far it is) and Cancel. Made: the picture plays it in a loop, with the send row. Failed: one
//                sentence and Try again. Any change drops the made file and returns to "Make GIF".

import { cancel, fetchBlob, fetchJSON } from "./net.js";
import { announce, busy as setBusy, showFrames } from "./ui.js";
import { bindStep } from "./editor-scrubber.js";
import {
  DEFAULT_FRAME_MS, GIF_WINDOW_MS, adjustSpan, capSpan, captionFromLines, clamp, clipBody, fileFormat, fileStem,
  formatClock, lengthWords, linesInSpan, nearestIndex, percentIn, safeFileName, slideWindow, spanAfterTap, stepFrames,
  windowAround,
} from "./make-core.js";

const THUMB_COUNT = 12;
const THUMB_HEIGHT = 120;
const FALLBACK_CAP_MS = { gif: 8000, mp4: 20000 };     // shortcut: used until /api/media/limits answers; matches the server's defaults
const GIF_MIN_MS = 500;                                  // a GIF is never shorter than this: the two ends stay at least this far apart
const GAP_SPAN_MS = 1500;                                // a tap on a silence makes a span this long at most

export function createGif({ root, data, href, state, script, ctx, onChange, onPreview, keep, send, afterFirstPicture = Promise.resolve() }) {
  const $ = (id) => document.getElementById(id);
  const scrubEl = root.querySelector("[data-scrub-gif]");
  const lo = $("gif-start"), hi = $("gif-end");
  const inputs = { start: lo, end: hi };
  const thumbsEl = $("gif-thumbs");
  const shadeL = $("gif-shade-l"), shadeR = $("gif-shade-r"), spanEl = $("gif-span");
  const clocks = { start: $("gif-start-clock"), end: $("gif-end-clock") };
  const lengthEl = $("gif-length");
  const pic = $("pic");
  const acts = root.querySelector(".acts");
  const sendRoot = root.querySelector("[data-send]");
  const makeBox = root.querySelector("[data-make]");
  const makeButton = $("make-gif");
  const busy = root.querySelector("[data-busy]");
  const cancelButton = $("cancel-gif");
  const problem = $("make-error");
  const retryButton = $("retry-gif");
  const optionsButton = root.querySelector("[data-options]");
  const changeButton = $("change-gif");
  const madeImage = $("made"), madeVideo = $("made-video"), mark = $("kind");
  const duration = data.item.duration_ms || 0;

  let span = null;                 // { start, end } in ms of the file
  let focus = "start";             // the end that moved last
  let win = { start: 0, end: GIF_WINDOW_MS };
  let times = [], urls = [];       // the moments of the small frames and their addresses
  let frameMs = DEFAULT_FRAME_MS;
  let limits = null;
  let active = false;
  let dragging = null;             // "start" or "end" while a thumb is held
  let previewed = false;           // a drag showed a small frame, so the exact one is still owed
  let typed = false;               // the caption was typed in since the last tap on the script
  let phase = "idle";              // idle, making, made, failed
  let run = 0;                     // number of the newest Make GIF press; an older answer is dropped
  let made = null;                 // { blob, url, request }

  const cap = () => {
    const seconds = limits?.clip_max_s?.[fileFormat(ctx().file).format];
    return seconds > 0 ? seconds * 1000 : FALLBACK_CAP_MS[fileFormat(ctx().file).format];
  };
  const rules = () => ({ cap: cap(), min: Math.max(GIF_MIN_MS, Math.round(frameMs)), duration });
  /** `next` made at least GIF_MIN_MS long (the end gives way, or the start where the file ends). */
  const atLeastMin = (next) => {
    if (next.end - next.start >= GIF_MIN_MS) return next;
    const end = duration > 0 ? Math.min(duration, next.start + GIF_MIN_MS) : next.start + GIF_MIN_MS;
    return { start: Math.max(0, Math.min(next.start, end - GIF_MIN_MS)), end };
  };
  const timeOf = (which) => span[which];
  /** The moment of the picture: the end that moved last (the last frame, when that end is the end of the file). */
  const focusTime = () => Math.min(timeOf(focus), duration > 0 ? duration - 1 : Infinity);

  // ---- drawing the ends -----------------------------------------------------------------------------------------------

  function paint() {
    for (const input of [lo, hi]) { input.min = String(win.start); input.max = String(win.end); }
    if (Number(lo.value) !== span.start) lo.value = String(span.start);
    if (Number(hi.value) !== span.end) hi.value = String(span.end);
    const a = percentIn(span.start, win), b = percentIn(span.end, win);
    shadeL.style.setProperty("--x", "0");
    shadeL.style.setProperty("--w", a.toFixed(2));
    shadeR.style.setProperty("--x", b.toFixed(2));
    shadeR.style.setProperty("--w", (100 - b).toFixed(2));
    spanEl.style.setProperty("--x", a.toFixed(2));
    spanEl.style.setProperty("--w", (b - a).toFixed(2));
    for (const which of ["start", "end"]) {
      const text = formatClock(span[which], true);
      clocks[which].textContent = text;
      inputs[which].setAttribute("aria-valuetext", text);
    }
    lengthEl.textContent = lengthWords(span.end - span.start);
  }

  async function loadThumbs() {
    const mine = win;
    const center = Math.round((win.start + win.end) / 2);
    setBusy(thumbsEl, true);
    try {
      const list = await fetchJSON(`${href("/api/strip")}?item=${data.item.id}&t=${center}&span=${win.end - win.start}&count=${THUMB_COUNT}&h=${THUMB_HEIGHT}`,
        { key: "gif-strip" });
      if (mine !== win) return;
      times = list.map((p) => p.t);
      urls = list.map((p) => href(p.url));
      if (times.length > 1) { win = { start: times[0], end: times[times.length - 1] }; paint(); }
      const settled = win;
      await afterFirstPicture;                 // the big picture is asked for first; the small frames wait their turn
      if (settled !== win) return;
      showFrames(thumbsEl, urls, { width: 213, height: 120 });
    } catch (error) {
      if (!error.aborted) { times = []; urls = []; thumbsEl.replaceChildren(); setBusy(thumbsEl, false); }   // the ends still work without pictures
    }
  }

  /** Keep the span inside the window: slide to the end that moved, and widen when the other end would be left out. */
  function fitWindow() {
    let next = slideWindow(win, timeOf(focus), duration);
    if (span.start < next.start || span.end > next.end) {
      const length = Math.max(GIF_WINDOW_MS, Math.round((span.end - span.start) * 1.25));
      next = windowAround(Math.round((span.start + span.end) / 2), duration, length);
    }
    if (next.start !== win.start || next.end !== win.end) { win = next; loadThumbs(); }
  }

  function setSpan(next, moved) {
    span = next;
    if (moved) focus = moved;
    fitWindow();
    paint();
  }

  // The length is shown on every paint but said once, when the changes settle (a drag ends, or 500 ms after the last step).
  let lengthTimer = 0;
  function sayLength(delay) {
    clearTimeout(lengthTimer);
    lengthTimer = setTimeout(() => announce(`${(Math.max(0, span.end - span.start) / 1000).toFixed(1)} seconds`), delay);
  }

  function move(which, value) {
    setSpan(adjustSpan(span, which, value, rules()), which);
    if (!dragging) sayLength(500);
  }

  function preview() {
    const i = nearestIndex(times, focusTime());
    if (i >= 0) { onPreview(urls[i]); previewed = true; }
  }

  function commit(speak = false) {
    previewed = false;
    onChange();
    if (speak) announce(formatClock(timeOf(focus), true));
  }

  // ---- the two ranges ---------------------------------------------------------------------------------------------------

  for (const which of ["start", "end"]) {
    const input = inputs[which];
    input.addEventListener("pointerdown", () => { dragging = which; focus = which; });
    input.addEventListener("input", () => {
      move(which, stepFrames(Number(input.value), 0, frameMs));
      if (dragging) preview(); else commit();
    });
    input.addEventListener("change", () => { move(which, stepFrames(Number(input.value), 0, frameMs)); commit(true); });
    input.addEventListener("keydown", (event) => {
      let next = null;
      switch (event.key) {
        case "ArrowLeft": case "ArrowDown": next = stepFrames(span[which], -1, frameMs); break;
        case "ArrowRight": case "ArrowUp": next = stepFrames(span[which], 1, frameMs); break;
        case "PageUp": next = span[which] + 1000; break;
        case "PageDown": next = span[which] - 1000; break;
        case "Home": next = win.start; break;
        case "End": next = duration > 0 ? Math.min(win.end, duration - 1) : win.end; break;
        default: return;
      }
      event.preventDefault();
      move(which, next);
      commit();
    });
  }
  const endDrag = () => {
    const wasDragging = dragging;
    dragging = null;
    if (wasDragging) sayLength(500);
    // Dragging away and back fires no "change"; once that event has had its turn, ask for the exact frame.
    setTimeout(() => { if (previewed) commit(true); }, 0);
  };
  window.addEventListener("pointerup", endDrag);
  window.addEventListener("pointercancel", endDrag);

  for (const button of scrubEl.querySelectorAll("[data-gif-step]")) {
    const direction = Number(button.dataset.gifStep);
    const which = button.dataset.end;
    bindStep(button, {
      once() { move(which, stepFrames(span[which], direction, frameMs)); commit(true); },
      tick(step) {
        move(which, step.frames ? stepFrames(span[which], step.frames * direction, frameMs) : span[which] + step.ms * direction);
        preview();
      },
      finish() { commit(true); },
    });
  }

  // ---- making the GIF -------------------------------------------------------------------------------------------------

  function dropMade() {
    if (!made) return;
    URL.revokeObjectURL(made.url);
    made = null;
    madeImage.hidden = true;
    madeImage.removeAttribute("src");
    madeVideo.hidden = true;
    madeVideo.pause();
    madeVideo.removeAttribute("src");
    madeVideo.load();
    mark.hidden = true;
    pic.removeAttribute("aria-hidden");
  }

  function show(next, message = "") {
    const had = acts.contains(document.activeElement);
    phase = next;
    root.dataset.gif = next;
    sendRoot.hidden = next !== "made";
    changeButton.hidden = next !== "made";
    makeBox.hidden = next !== "idle";
    busy.hidden = cancelButton.hidden = next !== "making";
    problem.hidden = retryButton.hidden = next !== "failed";
    problem.textContent = message;
    optionsButton.hidden = next === "making" || next === "failed";
    makeButton.classList.toggle("main", next === "idle");        // the one filled button on screen
    retryButton.classList.toggle("main", next === "failed");
    if (next === "made") send.changed();                         // Save points at the file, Share and Copy are chosen for its type
    const lost = document.activeElement?.closest?.("[hidden]");     // the browser lets go of a hidden control a moment later
    if (had && (lost || !acts.contains(document.activeElement))) {
      const target = [makeButton, cancelButton, retryButton, sendRoot.querySelector(".main")].find((b) => b && !b.hidden && b.getClientRects().length);
      target?.focus({ preventScroll: true });
    }
  }

  function release() {
    delete root.dataset.gif;
    phase = "idle";
    sendRoot.hidden = false;
    makeBox.hidden = busy.hidden = cancelButton.hidden = problem.hidden = retryButton.hidden = true;
    optionsButton.hidden = false;
    changeButton.hidden = true;
  }

  /** Where nothing is pinned the picture can be out of the window while the GIF is made: bring it in, if any part is out. */
  function showPicture() {
    const figure = pic.closest("figure");
    if (!figure || getComputedStyle(figure.closest(".pin") ?? figure).display !== "contents") return;
    const box = figure.getBoundingClientRect();
    if (box.top >= 0 && box.bottom <= innerHeight) return;
    const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
    figure.scrollIntoView({ block: "nearest", behavior: calm ? "instant" : "smooth" });
  }

  const sentence = (text) => String(text).split(/(?<=[.!?])\s/)[0];

  async function make() {
    if (phase === "making" || !span) return;
    const c = ctx();
    const request = { path: "/api/clip", body: clipBody(data.item.id, span.start, span.end, c.file, c.size, c.caption, c.position, c.follow) };
    const number = ++run;
    show("making");
    showPicture();
    clearTimeout(lengthTimer);                         // a length still waiting to be said must not replace these words
    announce("Making GIF");
    try {
      const blob = await fetchBlob(href(request.path), { method: "POST", body: request.body, key: "clip" });
      if (number !== run) return;                      // changed or cancelled meanwhile: this file is out of date
      const url = URL.createObjectURL(blob);
      made = { blob, url, request };
      const video = (blob.type || "").startsWith("video/") || request.body.format === "mp4";
      const alt = `GIF, ${formatClock(span.start, true)} to ${formatClock(span.end, true)}`;
      if (video) { madeVideo.src = url; madeVideo.setAttribute("aria-label", alt); madeVideo.hidden = false; }
      else { madeImage.src = url; madeImage.alt = alt; madeImage.hidden = false; }
      mark.hidden = false;
      setBusy(pic.closest("figure"), false);             // the made piece covers the picture: nothing under it is still waited for
      pic.setAttribute("aria-hidden", "true");           // the made piece is the figure now; do not read it twice
      show("made");
      showPicture();
      const saving = keep("clip", request);            // recorded in Saved at once; never blocks the buttons; "Copy link" waits for its id
      send.setSaved(saving);
      saving.catch(() => { if (made?.request === request) send.setSaved(null); });   // no place in Saved: nothing to link to
      announce("GIF made");
    } catch (error) {
      if (error.aborted || number !== run) return;
      show("failed", `Couldn't make this GIF. ${sentence(error.message)}`);
      announce(problem.textContent);
    }
  }

  makeButton.addEventListener("click", make);
  retryButton.addEventListener("click", make);
  changeButton.addEventListener("click", () => {
    dropMade();
    show("idle");
    makeButton.focus({ preventScroll: true });
  });
  cancelButton.addEventListener("click", () => {
    run++;
    cancel("clip");
    show("idle");
    makeButton.focus({ preventScroll: true });
    announce("Cancelled");
  });

  // ---- what the editor asks of the mode -----------------------------------------------------------------------------------

  function open(t, end = null) {
    const line = script.lineAt(t);
    let start = line ? line.start_ms : t;
    let finish = end > t ? end : (line ? line.end_ms : t + 1500);
    start = clamp(start, 0, duration > 0 ? duration - 1 : Infinity);
    if (end > t) start = t;
    const usual = Math.max(GIF_MIN_MS, finish - start);         // the length it would have if the file went on
    if (duration > 0 && finish > duration) {              // near the end of the file: move back so the span keeps its usual length
      finish = duration;
      if (!(end > t)) start = Math.max(0, finish - usual);
    }
    if (finish <= start) finish = start + Math.max(1, Math.round(frameMs));
    span = atLeastMin(capSpan({ start, end: finish }, cap(), duration));
    focus = "start";
    const length = Math.max(GIF_WINDOW_MS, Math.round((span.end - span.start) * 1.25));
    win = windowAround(Math.round((span.start + span.end) / 2), duration, length);
    paint();
    loadThumbs();
  }

  let asked = false;
  /** The cap and the frame length are asked for the first time the mode opens, not on every page load. */
  function learn() {
    if (asked) return;
    asked = true;
    fetchJSON(href("/api/media/limits"), { key: "limits", retries: 1 }).then((answer) => {
      limits = answer;
      if (active && span && phase === "idle" && recap()) { fitWindow(); paint(); onChange(); }   // never under a GIF being made or made
    }, () => {});
    fetchJSON(href(`/api/items/${data.item.id}/media`), { key: "gif-media", retries: 1 })
      .then((media) => { if (media.frame_ms > 0) frameMs = media.frame_ms; }, () => {});
  }

  /** The span again under the cap of the chosen file type. True when it changed. */
  function recap() {
    if (!span) return false;
    const next = capSpan(span, cap(), duration);
    if (next === span) return false;
    span = next;
    return true;
  }

  return {
    /** Open the mode. `end` is an end named by the address or a saved piece. The span stays when the moment is inside it. */
    enter({ end = null } = {}) {
      active = true;
      learn();
      scrubEl.hidden = false;
      if (!span || end || state.t < span.start || state.t > span.end) open(state.t, end);
      else { fitWindow(); paint(); }
      release();
      show("idle");
    },
    leave() {
      active = false;
      clearTimeout(lengthTimer);
      run++;
      cancel("clip");
      dropMade();
      release();
      scrubEl.hidden = true;
    },
    get start() { return span?.start ?? state.t; },
    get end() { return span?.end ?? state.t; },
    /** The moment of the picture. */
    get t() { return span ? focusTime() : state.t; },
    /** A change was made (to the span, the caption or an option): the made file is out of date. */
    invalidate() {
      if (!active || phase === "idle") return;
      run++;
      cancel("clip");
      dropMade();
      show("idle");
    },
    /** The caption was typed in. */
    typed() { typed = true; },
    /** The File choice changed: the cap may have. True when the span changed. */
    recap() {
      const changed = recap();
      if (changed) { fitWindow(); paint(); }
      return changed;
    },
    /** The seqs of the lines inside the span. */
    marks() {
      if (!span) return [];
      const lines = script.lines;
      return linesInSpan(lines, span.start, span.end).map((i) => lines[i].seq);
    },
    /** A tap on a script line (or a silence). Returns the caption to put in the box, or null to leave it alone. */
    tap(pick) {
      const lines = script.lines;
      const before = span;
      let next;
      if (pick.line) next = spanAfterTap(lines, span, pick.line);
      else next = { start: pick.t, end: pick.t + GAP_SPAN_MS };
      next = { start: clamp(next.start, 0, duration > 0 ? duration - 1 : Infinity), end: duration > 0 ? Math.min(next.end, duration) : next.end };
      const startMoved = next.start !== before.start, endMoved = next.end !== before.end;
      if (startMoved && !endMoved) next = adjustSpan(before, "start", next.start, rules());
      else if (endMoved && !startMoved) next = adjustSpan(before, "end", next.end, rules());
      else next = capSpan(next, cap(), duration);
      next = atLeastMin(next);
      setSpan(next, endMoved && !startMoved ? "end" : "start");
      const words = captionFromLines(linesInSpan(lines, span.start, span.end).map((i) => lines[i]));
      const leaveAlone = typed;
      typed = false;
      return leaveAlone ? null : words;
    },
    /** The file in hand once the GIF is made, in the shape the send row takes. */
    source: {
      ready: () => made?.blob ?? null,
      load: () => (made ? Promise.resolve(made.blob) : Promise.reject(new Error("There is no GIF yet."))),
      name: () => safeFileName(fileStem(data.item.title, made?.request.body.start ?? span?.start ?? 0), made?.request.body.format ?? "gif"),
      mime: () => made?.blob.type || (made?.request.body.format === "mp4" ? "video/mp4" : "image/gif"),
    },
    get made() { return made; },
    get phase() { return phase; },
    /** The request that would make the GIF now (for Saved's duplicate check and for tests of the address). */
    request() {
      const c = ctx();
      return { path: "/api/clip", body: clipBody(data.item.id, span.start, span.end, c.file, c.size, c.caption, c.position, c.follow) };
    },
  };
}
