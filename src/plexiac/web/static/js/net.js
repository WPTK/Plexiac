// Network helpers: fetchJSON and fetchBlob.
//
//   const data = await fetchJSON("/api/search?q=hello", { key: "search" });
//
// - `key` gives "latest wins": a new request with the same key aborts the previous one.
// - A 429 is retried after its Retry-After (at most three times, `retries` to change it).
// - Every failure is a NetError with a message a person can read; `error.aborted` marks a cancelled request,
//   which callers normally ignore.

export class NetError extends Error {
  constructor(message, { status = 0, aborted = false, retryAfter = null, cause } = {}) {
    super(message, { cause });
    this.name = "NetError";
    this.status = status;
    this.aborted = aborted;
    this.retryAfter = retryAfter;
  }
}

const inflight = new Map();   // key -> AbortController

function humanMessage(status, serverMessage) {
  if (serverMessage) return serverMessage;
  if (status === 0) return "Could not reach Plexiac. Check that it is running, then try again.";
  if (status === 404) return "There is nothing at this address.";
  if (status === 408) return "The request took too long. Try again.";
  if (status === 413) return "That is too large to send.";
  if (status === 429) return "Plexiac is busy. Try again in a moment.";
  if (status >= 500) return "Something went wrong on the server. Try again, and check Status if it keeps happening.";
  return "The request was not accepted. Check what you entered and try again.";
}

function sleep(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(new NetError("Cancelled.", { aborted: true }));
    const timer = setTimeout(() => { signal?.removeEventListener("abort", onAbort); resolve(); }, ms);
    function onAbort() { clearTimeout(timer); reject(new NetError("Cancelled.", { aborted: true })); }
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

function joinSignals(a, b) {
  if (!a) return b;
  if (typeof AbortSignal.any === "function") return AbortSignal.any([a, b]);
  const c = new AbortController();     // shortcut: older browsers, no cleanup of the listeners; fine for short requests
  for (const s of [a, b]) s.aborted ? c.abort() : s.addEventListener("abort", () => c.abort(), { once: true });
  return c.signal;
}

async function request(url, { key, signal, method = "GET", body, headers = {}, retries = 3, onResponse } = {}, read) {
  const controller = new AbortController();
  if (key) {
    inflight.get(key)?.abort();
    inflight.set(key, controller);
  }
  const combined = joinSignals(signal, controller.signal);
  const init = { method, headers: { ...headers }, signal: combined };
  if (body !== undefined) {
    const raw = typeof body === "string" || body instanceof Blob || body instanceof FormData || body instanceof URLSearchParams;
    init.body = raw ? body : JSON.stringify(body);
    if (!raw) init.headers["Content-Type"] = "application/json";
  }
  try {
    for (let attempt = 0; ; attempt++) {
      let response;
      try {
        response = await fetch(url, init);
      } catch (cause) {
        if (combined.aborted) throw new NetError("Cancelled.", { aborted: true, cause });
        throw new NetError(humanMessage(0), { cause });
      }
      if (response.status === 429 && attempt < retries) {
        const seconds = Number.parseFloat(response.headers.get("Retry-After") ?? "");
        await sleep(Math.min(Number.isFinite(seconds) ? seconds : 1, 30) * 1000, combined);
        continue;
      }
      if (!response.ok) {
        let serverMessage = "";
        try { serverMessage = (await response.json()).error ?? ""; } catch { /* not JSON */ }
        const retryAfter = Number.parseFloat(response.headers.get("Retry-After") ?? "");
        throw new NetError(humanMessage(response.status, serverMessage),
          { status: response.status, retryAfter: Number.isFinite(retryAfter) ? retryAfter : null });
      }
      onResponse?.(response);                  // a caller that wants a header, before the body is read
      try {
        return await read(response);
      } catch (cause) {
        if (combined.aborted) throw new NetError("Cancelled.", { aborted: true, cause });
        throw new NetError("The answer from Plexiac could not be read. Try again.", { status: response.status, cause });
      }
    }
  } finally {
    if (key && inflight.get(key) === controller) inflight.delete(key);
  }
}

export const fetchJSON = (url, options) => request(url, options, (r) => r.json());
export const fetchBlob = (url, options) => request(url, options, (r) => r.blob());
export const fetchText = (url, options) => request(url, options, (r) => r.text());

/** Cancel whatever request holds `key` (a Cancel button calls this). */
export function cancel(key) {
  inflight.get(key)?.abort();
}
