// Pure helpers for the builders: no DOM, no network, so Node can test them.

export const FRAME_MS = 42;          // shortcut: 1/24 s until /api/items/{id}/media answers with the real frame length
export const MIN_CLIP_MS = 1000;
export const NUDGE_MS = 100;

/** A time step in milliseconds, where a step of FRAME_MS (either way) means one real frame of `frameMs`. */
export function stepDelta(step, frameMs) {
  return Math.abs(step) === FRAME_MS ? Math.sign(step) * frameMs : step;
}

export function clamp(n, low, high) {
  return Math.min(high, Math.max(low, n));
}

/** 12:41 or 1:02:15; with `tenths` a trailing .5. */
export function formatClock(ms, tenths = false) {
  const total = Math.max(0, Math.round(ms));
  const s = Math.floor(total / 1000);
  const base = s >= 3600
    ? `${Math.floor(s / 3600)}:${String(Math.floor(s / 60) % 60).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`
    : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  return tenths ? `${base}.${Math.floor((total % 1000) / 100)}` : base;
}

/** "3.5 seconds" for the length readout. */
export function formatLength(ms) {
  const s = Math.round(ms / 100) / 10;
  return `${s} ${s === 1 ? "second" : "seconds"}`;
}

export function formatBytes(bytes) {
  if (bytes < 1000) return `${bytes} bytes`;
  if (bytes < 1_000_000) return `${(bytes / 1000).toFixed(0)} KB`;
  return `${(bytes / 1_000_000).toFixed(1)} MB`;
}

export function clampT(t, durationMs) {
  return durationMs > 0 ? clamp(Math.round(t), 0, durationMs - 1) : Math.max(0, Math.round(t));
}

/** The index of the line spoken at `t` (or ending up to 2 s before it), else -1. */
export function cueIndexAt(cues, t) {
  let best = -1;
  for (let i = 0; i < cues.length; i++) {
    const c = cues[i];
    if (c.start_ms <= t && t < c.end_ms) return i;
    if (c.end_ms <= t && t < c.end_ms + 2000) best = i;
  }
  return best;
}

/** A start moves to the beginning of its line, or of the next line when it falls in a gap. */
export function snapStart(cues, ms) {
  for (const c of cues) if (c.start_ms <= ms && ms < c.end_ms) return c.start_ms;
  for (const c of cues) if (c.start_ms >= ms) return c.start_ms;
  return ms;
}

/** An end moves to the end of its line, or of the line before it when it falls in a gap. */
export function snapEnd(cues, ms) {
  let previous = null;
  for (const c of cues) {
    if (c.start_ms < ms && ms <= c.end_ms) return c.end_ms;
    if (c.end_ms <= ms) previous = c;
  }
  return previous ? previous.end_ms : ms;
}

export function coveredLines(cues, start, end) {
  return cues.filter((c) => c.end_ms > start && c.start_ms < end);
}

/** { over, length_ms, cap_ms, message } for a clip length against the cap of its format. */
export function capCheck(startMs, endMs, capSeconds, formatName) {
  const length = endMs - startMs;
  const cap = capSeconds * 1000;
  const label = formatName.toUpperCase();
  if (length <= 0) {
    return { over: true, length_ms: length, cap_ms: cap, message: "The end must come after the start." };
  }
  if (length > cap) {
    return {
      over: true, length_ms: length, cap_ms: cap,
      message: `${label} clips can be at most ${capSeconds} seconds. This one is ${formatLength(length)}. Remove a line or choose another format.`,
    };
  }
  return { over: false, length_ms: length, cap_ms: cap, message: "" };
}

export function moveItem(list, index, direction) {
  const to = index + direction;
  if (to < 0 || to >= list.length) return list.slice();
  const copy = list.slice();
  [copy[index], copy[to]] = [copy[to], copy[index]];
  return copy;
}

/** The style the API takes, from the page's plain style values. */
export function apiStyle(style) {
  return { font: style.font, uppercase: !!style.uppercase, stroke_ratio: clamp(Number(style.outline) || 0, 0, 20) / 100 };
}

/** Boxes with text, in the API's shape. Empty boxes are left out. */
export function apiBoxes(boxes, maxBoxes = 6, maxText = 300) {
  return boxes
    .filter((b) => String(b.text ?? "").trim() !== "")
    .slice(0, maxBoxes)
    .map((b) => ({
      text: String(b.text).slice(0, maxText),
      position: b.position,
      x: clamp(Number(b.x), 0, 1),
      y: clamp(Number(b.y), 0, 1),
      size: clamp(Number(b.size) || 1, 0.3, 3),
      align: b.align,
    }));
}

export const memeBody = (item, t, boxes, style) => ({ item, t, boxes: apiBoxes(boxes), style: apiStyle(style) });

export const stripBody = (item, panels, style) => ({
  panels: panels.map((p) => ({ item, t: p.t, boxes: apiBoxes([{ position: "bottom", x: 0.5, y: 0.9, size: 1, align: "center", text: p.text }]) })),
  style: apiStyle(style),
});

export const clipBody = (item, start, end, format, preset, boxes, style, captions) => ({
  item, start, end, format, preset, boxes: captions ? apiBoxes(boxes) : [], style: apiStyle(style),
});

/** A line the meme or panel text still holds unedited can follow the line it came from. */
export function followsLine(text, previousLine) {
  return text === "" || text === previousLine;
}

/** A free box moved by arrow keys: fractions stay between 0 and 1. */
export function nudgeBox(box, dx, dy, step = 0.01) {
  return { ...box, x: clamp(Math.round((box.x + dx * step) * 1000) / 1000, 0, 1), y: clamp(Math.round((box.y + dy * step) * 1000) / 1000, 0, 1) };
}

/** 3m05s, or 1h2m03s: a moment written so it can sit in a file name (no colon). */
export function clockForName(ms) {
  const s = Math.floor(Math.max(0, Math.round(ms)) / 1000);
  const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, sec = String(s % 60).padStart(2, "0");
  return h ? `${h}h${m}m${sec}s` : `${m}m${sec}s`;
}

/** The one place a file name is made safe: characters Windows, macOS and chat apps refuse become spaces. */
export function safeFileName(stem, extension) {
  const clean = String(stem).replace(/[\\/:*?"<>|\u0000-\u001f]+/g, " ").replace(/\s+/g, " ").trim() || "plexiac";
  return `${clean}.${extension}`;
}

/** "Title 3m05s" for a picture taken at `atMs`; add the extension with safeFileName. */
export function fileStem(title, atMs) {
  return `${String(title).replace(/\s+/g, " ").trim() || "plexiac"} ${clockForName(atMs)}`;
}
