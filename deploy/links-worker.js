// Serves shared pieces from one private bucket, and nothing else.
//
//   GET or HEAD /                    -> a redirect to env.HOME (the project's page)
//   GET or HEAD /robots.txt          -> every crawler is asked to stay out
//   GET or HEAD /<name>.<ext>        -> the object "<name>.<ext>" from env.BUCKET, with range requests
//   anything else                    -> the same 404 as a name that does not exist
//
// A name is 14 to 64 lowercase letters and digits: random words and a random tail, made by the app with a secure
// random generator. The Worker never lists the bucket, never writes to it, and has no other binding. The address is
// matched without regard to letter case, so a link shown with capitals works however it is typed.

const TYPES = { gif: "image/gif", mp4: "video/mp4", jpg: "image/jpeg", png: "image/png", webp: "image/webp" };
const NAME = /^\/([a-z0-9]{14,64})\.(gif|mp4|jpg|png|webp)$/;

const COMMON = {
  "X-Content-Type-Options": "nosniff",
  "X-Robots-Tag": "noindex, nofollow",
  "Referrer-Policy": "no-referrer",
  "Content-Security-Policy": "default-src 'none'; img-src 'self'; media-src 'self'; style-src 'unsafe-inline'",
};

function notFound() {
  return new Response("Not found\n", {
    status: 404,
    headers: { ...COMMON, "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" },
  });
}

/** "bytes=a-b", "bytes=a-" or "bytes=-n" as an R2 range, or null when there is no usable single range. */
export function parseRange(header, size) {
  const m = /^bytes=(\d*)-(\d*)$/.exec((header || "").trim());
  if (!m || (m[1] === "" && m[2] === "")) return null;
  if (m[1] === "") {
    const n = Number(m[2]);
    if (!Number.isSafeInteger(n) || n <= 0) return null;
    const length = Math.min(n, size);
    return { offset: size - length, length };
  }
  const start = Number(m[1]);
  const end = m[2] === "" ? size - 1 : Math.min(Number(m[2]), size - 1);
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start >= size || end < start) return null;
  return { offset: start, length: end - start + 1 };
}

export default {
  async fetch(request, env) {
    if (request.method !== "GET" && request.method !== "HEAD") return notFound();
    const path = new URL(request.url).pathname;
    if (path === "/") {
      return new Response(null, { status: 302, headers: { ...COMMON, Location: env.HOME, "Cache-Control": "no-store" } });
    }
    if (path === "/robots.txt") {
      return new Response("User-agent: *\nDisallow: /\n", {
        headers: { ...COMMON, "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "public, max-age=86400" },
      });
    }
    const m = NAME.exec(path.toLowerCase());
    if (!m) return notFound();
    const key = `${m[1]}.${m[2]}`;

    const head = await env.BUCKET.head(key);
    if (!head) return notFound();
    const headers = {
      ...COMMON,
      "Content-Type": TYPES[m[2]],
      "Content-Disposition": `inline; filename="plexiac.${m[2]}"`,
      "Accept-Ranges": "bytes",
      "Cache-Control": "public, max-age=300",
      ETag: head.httpEtag,
    };

    const asked = request.headers.get("Range");
    const range = asked ? parseRange(asked, head.size) : null;
    if (asked && !range) {
      return new Response(null, { status: 416, headers: { ...headers, "Content-Range": `bytes */${head.size}` } });
    }
    if (range) {
      headers["Content-Range"] = `bytes ${range.offset}-${range.offset + range.length - 1}/${head.size}`;
      headers["Content-Length"] = String(range.length);
    } else {
      headers["Content-Length"] = String(head.size);
    }
    const status = range ? 206 : 200;
    if (request.method === "HEAD") return new Response(null, { status, headers });

    const object = await env.BUCKET.get(key, range ? { range } : undefined);
    if (!object) return notFound();
    return new Response(object.body, { status, headers });
  },
};
