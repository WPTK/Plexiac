// The editor's modes: what each one is called, how its picture is asked for and what it is saved as. What a mode does
// on the page lives in its own module: Strip in editor-strip.js, GIF in editor-gif.js; Meme needs nothing more.
//
//   id        the word in the address (?mode=meme) and the key of the registry
//   label     the word on the mode switch
//   saveKind  the `from` of POST /api/saved for what this mode makes
//   request(ctx)   the picture on the stage: { path, body } (ctx: itemId, t, caption, position, size). Strip shows the
//                  chosen frame as a meme; GIF shows the frame at the end that moved last.

import { memeBody } from "./make-core.js";

const registry = new Map();

export function registerMode(mode) {
  registry.set(mode.id, mode);
}

/** The mode for `id`; Meme when it is unknown. */
export function getMode(id) {
  return registry.get(id) ?? registry.get("meme");
}

export function modeIds() {
  return [...registry.keys()];
}

const stage = (ctx) => ({ path: "/api/meme", body: memeBody(ctx.itemId, ctx.t, ctx.caption, ctx.position, ctx.size) });

registerMode({ id: "meme", label: "Meme", saveKind: "meme", request: stage });
registerMode({ id: "strip", label: "Strip", saveKind: "strip", request: stage });
registerMode({ id: "gif", label: "GIF", saveKind: "clip", request: stage });
