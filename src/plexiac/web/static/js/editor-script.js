// The script: the lines round the moment, the current one highlighted. A tap on a line moves the scrubber to it and
// puts its words in the caption (onPick). A silence longer than 10 seconds is one dim row with its time; it can be
// tapped too. Further lines are loaded when the head moves past what is loaded.

import { fetchJSON } from "./net.js";
import { formatClock, lineIndexAt, mergeLines, scriptRows } from "./make-core.js";

const NEAR_MS = 15000;            // closer than this to an end of what is loaded: ask for more
const FAR_MS = 90000;             // further than this outside what is loaded: start over round the moment

export function createScript({ list, itemId, href, lines, moreBefore, moreAfter, onPick }) {
  let all = lines.slice();
  let before = moreBefore, after = moreAfter;
  let loading = false;
  let marked = [];                // the buttons now highlighted
  let markedSeqs = new Set();     // and the seqs they stand for, so a redraw puts the marks back

  function row(entry) {
    const li = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    const time = document.createElement("time");
    const text = document.createElement("span");
    text.dir = "auto";                                   // a line in Arabic or Hebrew reads from the right
    if (entry.type === "gap") {
      li.className = "gap";
      time.textContent = formatClock(entry.start_ms);
      text.textContent = `${Math.round((entry.end_ms - entry.start_ms) / 1000)} s`;
      button.dataset.gap = `${entry.start_ms}:${entry.end_ms}`;
    } else {
      time.textContent = formatClock(entry.line.start_ms);
      text.textContent = entry.line.text;
      button.dataset.seq = String(entry.line.seq);
    }
    button.append(time, text);
    li.append(button);
    return li;
  }

  // Redrawing replaces every row, so the focused row and the scroll position are put back afterwards: a person who
  // tapped or tabbed to a line keeps their place when more lines load.
  function draw() {
    const active = list.contains(document.activeElement) ? document.activeElement : null;
    const key = active?.dataset.seq ? `[data-seq="${active.dataset.seq}"]`
      : active?.dataset.gap ? `[data-gap="${active.dataset.gap}"]` : null;
    const scroller = list.closest(".lines");
    const top = scroller ? scroller.scrollTop : 0;
    list.replaceChildren(...scriptRows(all).map(row));
    marked = [];
    if (scroller) scroller.scrollTop = top;
    if (key) list.querySelector(key)?.focus({ preventScroll: true });
  }

  async function fetchLines(query) {
    if (loading) return;
    loading = true;
    try {
      const data = await fetchJSON(`${href("/edit/" + itemId + "/lines")}?${query}`, { key: "lines", retries: 1 });
      return data;
    } catch (error) {
      return null;
    } finally {
      loading = false;
    }
  }

  async function ensure(t) {
    if (!all.length) return;
    const first = all[0], end = all[all.length - 1];
    let data = null;
    if (t < first.start_ms - FAR_MS || t > end.end_ms + FAR_MS) {
      data = await fetchLines(`t=${Math.round(t)}`);
      if (data?.lines.length) { all = data.lines; before = data.more_before; after = data.more_after; draw(); remark(); }
      return;
    }
    if (after && t >= end.start_ms - NEAR_MS) {
      data = await fetchLines(`after=${end.seq}`);
      if (data) { all = mergeLines(all, data.lines); after = data.more_after; draw(); remark(); }
    } else if (before && t <= first.end_ms + NEAR_MS) {
      data = await fetchLines(`before=${first.seq}`);
      if (data) { all = mergeLines(all, data.lines); before = data.more_before; draw(); remark(); }
    }
  }

  // Scrolling to a line may move only the script: the list when it scrolls by itself (two columns), or the page when
  // the picture and the buttons are pinned. Otherwise the page would carry the scrubber away from the finger.
  function mayFollow() {
    const own = list.closest(".lines");
    if (own && getComputedStyle(own).overflowY !== "visible") return true;
    const pin = document.querySelector(".pin");
    return !!pin && getComputedStyle(pin).position === "sticky";
  }

  /** Highlight the lines with these seqs (any number); the first in the list is scrolled into view. */
  function mark(seqs, { scroll = true } = {}) {
    const order = [...seqs];
    const wanted = new Set(order);
    const same = wanted.size === markedSeqs.size && [...wanted].every((q) => markedSeqs.has(q))
      && marked.length === wanted.size && marked.every((b) => b.isConnected);
    if (same) return;
    for (const b of marked) { b.classList.remove("cur"); b.removeAttribute("aria-current"); }
    markedSeqs = wanted;
    marked = order.map((q) => list.querySelector(`[data-seq="${q}"]`)).filter(Boolean);
    for (const b of marked) { b.classList.add("cur"); b.setAttribute("aria-current", "true"); }
    if (scroll && marked[0] && mayFollow()) marked[0].closest("li").scrollIntoView({ block: "nearest" });
  }

  /** On load: bring the current line into view, once. Two columns scroll the script's own scroller; one column scrolls the
   *  page, and only where the block is pinned (the scroll margin puts the line just under it). Nowhere else moves. */
  function reveal() {
    const button = marked[0];
    if (!button) return;
    const li = button.closest("li");
    const own = list.closest(".lines");
    if (own && getComputedStyle(own).overflowY !== "visible") {
      const box = own.getBoundingClientRect(), row = li.getBoundingClientRect();
      if (row.top < box.top || row.bottom > box.bottom) own.scrollTop += row.top - box.top - (box.height - row.height) / 2;
    } else if (mayFollow()) {
      li.scrollIntoView({ block: "nearest" });
    }
  }

  function remark() {
    const seqs = [...markedSeqs];
    markedSeqs = new Set();
    mark(seqs, { scroll: false });
  }

  /** Highlight the line spoken at `t`. */
  function highlight(t, { scroll = true } = {}) {
    const index = lineIndexAt(all, t);
    mark(index >= 0 ? [all[index].seq] : [], { scroll });
  }

  list.addEventListener("click", (event) => {
    const button = event.target instanceof Element ? event.target.closest("button") : null;
    if (!button) return;
    if (button.dataset.gap) {
      const [start, end] = button.dataset.gap.split(":").map(Number);
      onPick({ gap: true, t: Math.round((start + end) / 2) });
    } else {
      const line = all.find((l) => String(l.seq) === button.dataset.seq);
      if (line) onPick({ line });
    }
  });

  draw();

  return {
    highlight,
    mark,
    reveal,
    /** The lines loaded now, in order. */
    get lines() { return all; },
    /** The first line that starts after `t`: at once when it is loaded, else asked for. Resolves null at the end. */
    async lineStartingAfter(t) {
      const next = all.find((l) => l.start_ms > t);
      if (next || !after || !all.length) return next ?? null;
      return this.lineAfter(all[all.length - 1].seq);
    },
    /** The line after the one with this seq: at once when it is loaded, else asked for. Resolves null at the end. */
    async lineAfter(seq) {
      const next = all.find((l) => l.seq > seq);
      if (next || !after) return next ?? null;
      const data = await fetchLines(`after=${seq}`);
      if (!data) return null;
      all = mergeLines(all, data.lines);
      after = data.more_after;
      draw();
      remark();
      return all.find((l) => l.seq > seq) ?? null;
    },
    ensure,
    /** The line at `t`, or null. */
    lineAt: (t) => all[lineIndexAt(all, t)] ?? null,
    /** The subtitles moved by `delta` ms: every line follows at once. */
    shift(delta) {
      all = all.map((l) => ({ ...l, start_ms: l.start_ms + delta, end_ms: l.end_ms + delta }));
      draw();
      remark();
    },
  };
}
