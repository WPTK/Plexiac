// Strip mode: a row of small frames under the scrubber (two to four), the chosen one outlined. The big picture, the
// scrubber and the caption box act on the chosen frame. The model is a list of { t, caption, auto } and the index of the
// chosen one; while a frame is chosen the editor's own state (t, caption) is the truth for it and `sync()` copies it in.
//
//   a tap on a small frame chooses it         "Add frame" adds the line after the last (up to four; left out at four)
//   a small cross on the chosen frame removes it (left out while there are two)
//
// The finished strip (POST /api/strip) is made in the background after each change by the `renderer`, so Share, Copy and
// Save have a file in hand.

import { announce, whileLoading } from "./ui.js";
import { MAX_FRAMES, captionFromLine, stripBody } from "./make-core.js";

const THUMB_HEIGHT = 120;

const middle = (line) => Math.round((line.start_ms + line.end_ms) / 2);

export function createStrip({ panels, data, href, state, script, renderer, ctx, onChoose, initial = [], initialChosen = 0 }) {
  let frames = initial.map((f) => ({ t: f.t, caption: f.caption ?? "", auto: false }));
  let chosen = initialChosen < frames.length ? initialChosen : 0;

  const thumb = (t) => href(`/api/frame?item=${data.item.id}&t=${Math.round(t)}&h=${THUMB_HEIGHT}&accurate=false`);

  function element(tag, className) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    return node;
  }

  function render() {
    const active = panels.contains(document.activeElement) ? document.activeElement : null;
    const wanted = active?.dataset.frame ?? (active?.dataset.add !== undefined ? "add" : null);
    const nodes = frames.map((frame, i) => {
      const wrap = element("span", "pan-wrap");
      const pan = element("button", "pan");
      pan.type = "button";
      pan.dataset.frame = String(i);
      pan.setAttribute("aria-pressed", String(i === chosen));
      pan.setAttribute("aria-label", `Frame ${i + 1}`);
      const image = new Image();
      image.alt = "";
      image.draggable = false;            // a press and a move on it must not start the browser's own picture drag
      image.decoding = "async";
      image.addEventListener("load", () => { image.dataset.ready = ""; }, { once: true });
      image.src = thumb(frame.t);
      whileLoading(pan, image);
      pan.append(image);
      wrap.append(pan);
      if (i === chosen && frames.length > 2) {
        const cross = element("button", "rm");
        cross.type = "button";
        cross.dataset.remove = "";
        cross.setAttribute("aria-label", `Remove frame ${i + 1}`);
        const mark = element("span");
        mark.textContent = "×";
        mark.setAttribute("aria-hidden", "true");
        cross.append(mark);
        wrap.append(cross);
      }
      return wrap;
    });
    if (frames.length < MAX_FRAMES) {
      const add = element("button", "btn add");
      add.type = "button";
      add.dataset.add = "";
      add.textContent = "Add frame";
      nodes.push(add);
    }
    panels.replaceChildren(...nodes);
    if (wanted !== null) {
      const target = wanted === "add" ? panels.querySelector("[data-add]") : panels.querySelector(`[data-frame="${wanted}"]`);
      (target ?? panels.querySelector(`[data-frame="${chosen}"]`))?.focus({ preventScroll: true });
    }
  }

  function choose(index) {
    if (index === chosen || !frames[index]) return;
    chosen = index;
    render();
    onChoose(frames[index]);
    announce(`Frame ${index + 1}`);
  }

  /** The frame for the line after the one at `t`: its middle and its words; with no next line, two seconds on. */
  async function frameAfter(t) {
    let next = null;
    try {
      const line = script.lineAt(t);
      next = line ? await script.lineAfter(line.seq) : await script.lineStartingAfter(t);
    } catch { /* the script could not be read: the frame is two seconds on, with no words */ }
    if (next) return { t: middle(next), caption: captionFromLine(next.text), auto: true };
    const last = data.item.duration_ms > 0 ? data.item.duration_ms - 1 : Infinity;
    return { t: Math.min(t + 2000, last), caption: "", auto: true };
  }

  let entering = 0;                                 // bumped by enter() and leave(); an await that sees a new value stops

  async function add() {
    if (frames.length >= MAX_FRAMES) return;
    const token = entering;
    const frame = await frameAfter(frames[frames.length - 1].t);
    if (token !== entering || frames.length >= MAX_FRAMES) return;     // the mode was left meanwhile
    frames.push(frame);
    chosen = frames.length - 1;
    render();
    panels.querySelector(`[data-frame="${chosen}"]`)?.focus({ preventScroll: true });
    onChoose(frame);
    announce(`Frame ${chosen + 1} added`);
  }

  function remove() {
    if (frames.length <= 2) return;
    const gone = chosen;
    frames.splice(gone, 1);
    chosen = Math.min(gone, frames.length - 1);
    render();
    panels.querySelector(`[data-frame="${chosen}"]`)?.focus({ preventScroll: true });
    onChoose(frames[chosen]);
    announce(`Frame ${gone + 1} removed`);
  }

  panels.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target.closest("button") : null;
    if (!target) return;
    if (target.dataset.frame !== undefined) choose(Number(target.dataset.frame));
    else if (target.dataset.remove !== undefined) remove();
    else if (target.dataset.add !== undefined) add();
  });

  return {
    get frames() { return frames; },
    get chosen() { return chosen; },
    /** Open the mode: the frames it had, with the chosen one taken from the editor; the first time, this line and the next. */
    async enter() {
      const token = ++entering;
      if (!frames.length) {
        const first = { t: state.t, caption: state.caption, auto: state.captionAuto };
        const second = await frameAfter(state.t);
        if (token !== entering) return;             // the mode was left while the next line was fetched
        frames = [first, second];
        chosen = 0;
      } else {
        frames[chosen] = { t: state.t, caption: state.caption, auto: state.captionAuto };
      }
      panels.hidden = false;
      render();
    },
    leave() {
      entering++;
      panels.hidden = true;
      renderer.drop();
    },
    /** The editor's moment and caption are the chosen frame's. */
    sync() {
      const frame = frames[chosen];
      if (!frame) return;
      const moved = frame.t !== state.t;
      frame.t = state.t;
      frame.caption = state.caption;
      frame.auto = state.captionAuto;
      if (moved) {
        const image = panels.querySelector(`[data-frame="${chosen}"] img`);
        if (image) image.src = thumb(frame.t);
      }
    },
    /** The seqs of the line of every frame, the chosen frame's first (the script scrolls to it). */
    marks() {
      const order = [frames[chosen], ...frames.filter((_, i) => i !== chosen)].filter(Boolean);
      return order.map((f) => script.lineAt(f.t)?.seq).filter((seq) => seq !== undefined);
    },
    /** The finished strip's request. */
    request() {
      const c = ctx();
      return { path: "/api/strip", body: stripBody(data.item.id, frames, c.position, c.size) };
    },
    drawn() { renderer.request(this.request()); },
    /** The frame at this index, for the frame the editor shows. */
    frameAt: (index) => frames[index],
  };
}
