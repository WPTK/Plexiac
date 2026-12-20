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
  let current = null;             // the button now highlighted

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
    current = null;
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
      if (data?.lines.length) { all = data.lines; before = data.more_before; after = data.more_after; draw(); highlight(t); }
      return;
    }
    if (after && t >= end.start_ms - NEAR_MS) {
      data = await fetchLines(`after=${end.seq}`);
      if (data) { all = mergeLines(all, data.lines); after = data.more_after; draw(); highlight(t); }
    } else if (before && t <= first.end_ms + NEAR_MS) {
      data = await fetchLines(`before=${first.seq}`);
      if (data) { all = mergeLines(all, data.lines); before = data.more_before; draw(); highlight(t); }
    }
  }

  function highlight(t, { scroll = true } = {}) {
    const index = lineIndexAt(all, t);
    const seq = index >= 0 ? String(all[index].seq) : null;
    const next = seq ? list.querySelector(`[data-seq="${seq}"]`) : null;
    if (next === current) return;
    if (current) { current.classList.remove("cur"); current.removeAttribute("aria-current"); }
    current = next;
    if (current) {
      current.classList.add("cur");
      current.setAttribute("aria-current", "true");
      if (scroll) current.closest("li").scrollIntoView({ block: "nearest" });
    }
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
    ensure,
    /** The line at `t`, or null. */
    lineAt: (t) => all[lineIndexAt(all, t)] ?? null,
    /** The subtitles moved by `delta` ms: every line follows at once. */
    shift(delta) {
      all = all.map((l) => ({ ...l, start_ms: l.start_ms + delta, end_ms: l.end_ms + delta }));
      draw();
    },
  };
}
