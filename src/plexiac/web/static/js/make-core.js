// Pure helpers for the editor: no DOM, no network, so Node can test them (tests/test_make_core.py).

export const DEFAULT_FRAME_MS = 42;        // shortcut: 1/24 s until /api/items/{id}/media answers with the real frame length
export const WINDOW_MS = 24000;            // the span of the scrubber's strip
export const GAP_MS = 10000;               // a silence longer than this is a row of its own in the script
export const HEIGHTS = { small: 480, medium: 720, large: 1080 };
export const HOLD_FRAME_MS = 500;          // holding a chevron: frame by frame this long, then second by second
export const MAX_CAPTION = 300;
export const GIF_WINDOW_MS = 8000;         // the span of the strip of small frames in GIF mode
export const MAX_FRAMES = 4;               // frames in a strip
export const STRIP_WIDTHS = { small: 480, medium: 720, large: 1080 };    // the finished strip's width for each Size
export const CLIP_PRESETS = { small: "small", medium: "universal", large: "discord" };   // the clip preset for each Size

export function clamp(n, low, high) {
  return Math.min(high, Math.max(low, n));
}

/** 12:41 or 1:02:15; with `tenths` a trailing .5 (19:37.8). */
export function formatClock(ms, tenths = false) {
  const total = Math.max(0, Math.round(ms));
  const s = Math.floor(total / 1000);
  const base = s >= 3600
    ? `${Math.floor(s / 3600)}:${String(Math.floor(s / 60) % 60).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`
    : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  return tenths ? `${base}.${Math.floor((total % 1000) / 100)}` : base;
}

/** "0.5 s earlier", "1.25 s later", "On time". */
export function shiftWords(ms) {
  if (!ms) return "On time";
  const seconds = Math.abs(ms) / 1000;
  return `${Number(seconds.toFixed(2))} s ${ms < 0 ? "earlier" : "later"}`;
}

/** The moment `count` real frames away from `t` (frames of `frameMs`), on a frame boundary, never below 0. */
export function stepFrames(t, count, frameMs = DEFAULT_FRAME_MS) {
  const frame = Math.round(t / frameMs) + count;
  return Math.max(0, Math.round(frame * frameMs));
}

/** How far one tick of a held chevron moves: one frame for the first half second, then a second. */
export function holdStep(heldMs, direction) {
  return heldMs < HOLD_FRAME_MS ? { frames: direction } : { ms: direction * 1000 };
}

/** The window of the strip round `t`: `span` ms, kept inside the file. */
export function windowAround(t, durationMs, span = WINDOW_MS) {
  const length = durationMs > 0 ? Math.min(span, durationMs) : span;
  let start = Math.round(t - length / 2);
  if (durationMs > 0) start = Math.min(start, durationMs - length);
  start = Math.max(0, start);
  return { start, end: start + length };
}

/** The window itself while `t` is inside it; otherwise a window moved so `t` sits a quarter in from the end it passed. */
export function slideWindow(win, t, durationMs) {
  if (t >= win.start && t <= win.end) return win;
  const length = win.end - win.start;
  let start = t > win.end ? t - Math.round(length * 0.75) : t - Math.round(length * 0.25);
  if (durationMs > 0) start = Math.min(start, durationMs - length);
  start = Math.max(0, start);
  return { start, end: start + length };
}

/** Where `t` sits in the window, 0 to 100 (a plain number, for a CSS custom property). */
export function percentIn(t, win) {
  const span = win.end - win.start;
  return span > 0 ? clamp(((t - win.start) / span) * 100, 0, 100) : 0;
}

/** The index of the entry of `times` nearest to `t`, or -1 for an empty list. */
export function nearestIndex(times, t) {
  let best = -1;
  for (let i = 0; i < times.length; i++) {
    if (best < 0 || Math.abs(times[i] - t) < Math.abs(times[best] - t)) best = i;
  }
  return best;
}

/** The index of the line spoken at `t` (or ending up to 2 s before it), else -1. */
export function lineIndexAt(lines, t) {
  let best = -1;
  for (let i = 0; i < lines.length; i++) {
    const c = lines[i];
    if (c.start_ms <= t && t < c.end_ms) return i;
    if (c.end_ms <= t && t < c.end_ms + 2000) best = i;
  }
  return best;
}

/** The words of a line as a caption: speaker dashes removed, each speaker's part on its own row. */
export function captionFromLine(text) {
  const rows = [];
  for (const raw of String(text ?? "").replace(/\r/g, "").split("\n")) {
    const row = raw.trim();
    if (/^[-–—]\s*\S/.test(row)) {
      for (const part of row.replace(/^[-–—]\s*/, "").split(/\s+[-–—]\s+/)) {
        if (part.trim()) rows.push(part.trim());
      }
    } else if (row) {
      rows.push(row);
    }
  }
  return rows.join("\n");
}

/** The rows of the script: each line, with a gap row where more than `gapMs` of silence lies between two lines. */
export function scriptRows(lines, gapMs = GAP_MS) {
  const rows = [];
  lines.forEach((line, i) => {
    const before = lines[i - 1];
    if (before && line.start_ms - before.end_ms > gapMs) {
      rows.push({ type: "gap", start_ms: before.end_ms, end_ms: line.start_ms });
    }
    rows.push({ type: "line", line });
  });
  return rows;
}

/** Add `incoming` lines to `lines` (both ordered by seq); a seq already there is replaced. */
export function mergeLines(lines, incoming) {
  const bySeq = new Map(lines.map((l) => [l.seq, l]));
  for (const l of incoming) bySeq.set(l.seq, l);
  return [...bySeq.values()].sort((a, b) => a.seq - b.seq);
}

/** The request body of the finished picture: one caption box (none when the caption is empty). */
export function memeBody(item, t, caption, position, size) {
  const text = String(caption ?? "").slice(0, MAX_CAPTION);
  return {
    item,
    t: Math.max(0, Math.round(t)),
    boxes: text.trim() === "" ? [] : [{ text, position: position === "top" ? "top" : "bottom", size: 1, align: "center" }],
    style: { font: "noto", uppercase: false },
    height: HEIGHTS[size] ?? HEIGHTS.medium,
  };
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

/** A length as the editor writes it: 1.6 s. */
export function lengthWords(ms) {
  return `${(Math.max(0, ms) / 1000).toFixed(1)} s`;
}

/**
 * The span after one end moved to `value`. `which` is "start" or "end"; the ends never cross (they stay `min` apart)
 * and the span never passes `cap`: an end that would pass it pushes the other end along. `duration` (0 when unknown)
 * is the end of the file.
 */
export function adjustSpan(span, which, value, { cap = Infinity, min = 1, duration = 0 } = {}) {
  const last = duration > 0 ? duration : Infinity;
  let { start, end } = span;
  if (which === "start") {
    start = clamp(Math.round(value), 0, Math.max(0, end - min));
    if (end - start > cap) end = Math.min(last, start + cap);
  } else {
    end = clamp(Math.round(value), Math.min(last, start + min), last);
    if (end - start > cap) start = Math.max(0, end - cap);
  }
  return { start, end };
}

/** The span again after the cap changed (the file type changed): the start stays, the end gives way. */
export function capSpan(span, cap, duration = 0) {
  if (span.end - span.start <= cap) return span;
  return adjustSpan(span, "start", span.start, { cap, duration });
}

/** The indices of the lines inside a span: those it covers by half of their length (or half a second). */
export function linesInSpan(lines, start, end) {
  const inside = [];
  lines.forEach((l, i) => {
    const overlap = Math.min(end, l.end_ms) - Math.max(start, l.start_ms);
    if (overlap > 0 && overlap >= Math.min((l.end_ms - l.start_ms) / 2, 500)) inside.push(i);
  });
  return inside;
}

/** The words of several lines as one caption, each line on its own row. */
export function captionFromLines(lines) {
  return lines.map((l) => captionFromLine(l.text)).filter(Boolean).join("\n");
}

/**
 * What a tap on `line` does to a span: the line just before or after it stretches the span over that line; the first
 * or last line inside a span of two or more takes it out; any other line moves the span onto that line.
 * Returns { start, end } (before the cap is applied). `lines` is ordered.
 */
export function spanAfterTap(lines, span, line) {
  const inside = linesInSpan(lines, span.start, span.end);
  const at = lines.findIndex((l) => l.seq === line.seq);
  if (inside.length && at >= 0) {
    const first = inside[0], last = inside[inside.length - 1];
    if (at === first - 1) return { start: line.start_ms, end: span.end };
    if (at === last + 1) return { start: span.start, end: line.end_ms };
    if (inside.length >= 2 && at === first) return { start: lines[first + 1].start_ms, end: span.end };
    if (inside.length >= 2 && at === last) return { start: span.start, end: lines[last - 1].end_ms };
  }
  return { start: line.start_ms, end: line.end_ms };
}

/** The request body of the finished strip: one caption box per frame (none when its caption is empty). */
export function stripBody(item, frames, position, size) {
  return {
    panels: frames.slice(0, MAX_FRAMES).map((f) => {
      const text = String(f.caption ?? "").slice(0, MAX_CAPTION);
      return { item, t: Math.max(0, Math.round(f.t)),
        boxes: text.trim() === "" ? [] : [{ text, position: position === "top" ? "top" : "bottom", size: 1, align: "center" }] };
    }),
    style: { font: "noto", uppercase: false },
    width: STRIP_WIDTHS[size] ?? STRIP_WIDTHS.medium,
  };
}

/** What the File choice means: GIF is a gif; Video with sound is an mp4 with sound. */
export function fileFormat(file) {
  return file === "video" ? { format: "mp4", sound: true } : { format: "gif", sound: false };
}

/** The request body of a made GIF (or video with sound): one caption box, as for a meme. */
export function clipBody(item, start, end, file, size, caption, position, follow = "one") {
  const text = String(caption ?? "").slice(0, MAX_CAPTION);
  return {
    item,
    start: Math.max(0, Math.round(start)),
    end: Math.max(0, Math.round(end)),
    ...fileFormat(file),
    preset: CLIP_PRESETS[size] ?? CLIP_PRESETS.medium,
    boxes: text.trim() === "" && follow !== "each" ? [] : [{ text: follow === "each" ? "" : text, position: position === "top" ? "top" : "bottom", size: 1, align: "center" }],
    style: { font: "noto", uppercase: false },
    ...(follow === "each" ? { follow: true } : {}),
  };
}
