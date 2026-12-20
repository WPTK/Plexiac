// The editor's modes. A mode is a small object that plugs into the editor; Meme is the first. The next ones (Strip,
// GIF) register themselves the same way from their own module and are imported by editor.js.
//
//   id        the word in the address (?mode=meme) and the key of the registry
//   label     the word on the mode switch
//   scrubber  what the scrubber shows: "head" is one moving head over the strip
//   main      what the main button does: "send" (Share, or Save where Share cannot work); a mode that makes a file in
//             several steps says "make" and the editor swaps the send row for its own button
//   saveKind  the `from` of POST /api/saved for what this mode makes
//   lineTap(line)  what a tap on a script line does: { t, caption }, where caption is the words to put in the box
//   request(ctx)   the picture to ask the server for: { path, body } (ctx: itemId, t, caption, position, size)

import { captionFromLine, memeBody } from "./make-core.js";

const registry = new Map();

export function registerMode(mode) {
  registry.set(mode.id, mode);
}

/** The mode for `id`; Meme when it is unknown or not built yet. */
export function getMode(id) {
  return registry.get(id) ?? registry.get("meme");
}

export function modeIds() {
  return [...registry.keys()];
}

registerMode({
  id: "meme",
  label: "Meme",
  scrubber: "head",
  main: "send",
  saveKind: "meme",
  lineTap: (line) => ({ t: Math.round((line.start_ms + line.end_ms) / 2), caption: captionFromLine(line.text) }),
  request: (ctx) => ({ path: "/api/meme", body: memeBody(ctx.itemId, ctx.t, ctx.caption, ctx.position, ctx.size) }),
});
