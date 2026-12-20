// Setup enhancements. Every step works without this file; it only saves a click.
//   - show/hide for the token field
//   - the sign-in code is checked every 2 seconds and the page moves on by itself
//   - while the first read of the libraries runs, the page reloads when it is finished
import { fetchJSON } from "./net.js";

const root = document.body.dataset.root || "/";

for (const button of document.querySelectorAll("[data-toggle-secret]")) {
  const input = document.getElementById(button.dataset.toggleSecret);
  if (!input) continue;
  button.hidden = false;
  button.addEventListener("click", () => {
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    button.textContent = show ? "Hide" : "Show";
    button.setAttribute("aria-pressed", String(show));
  });
}

const pin = document.querySelector("[data-pin-poll]");
if (pin) {
  const status = pin.querySelector("[data-pin-status]");
  const started = Date.now();
  const tick = async () => {
    if (Date.now() - started > 10 * 60 * 1000) return;
    try {
      const result = await fetchJSON(`${root}api/plex/pin/${encodeURIComponent(pin.dataset.pinId)}`, { key: "pin", retries: 0 });
      if (result.done) {
        if (status) status.textContent = "Signed in. Moving on.";
        location.assign(pin.dataset.next);
        return;
      }
    } catch (error) {
      if (error.aborted) return;
      if (status) status.textContent = error.message;
      if (error.status === 404) return;      // expired: the page says so and the person starts again
    }
    setTimeout(tick, 2000);
  };
  setTimeout(tick, 2000);
}

const sync = document.querySelector("[data-sync-poll]");
if (sync) {
  const count = sync.querySelector("[data-sync-count]");
  const tick = async () => {
    try {
      const result = await fetchJSON(`${root}api/status`, { key: "sync", retries: 0 });
      if (!result.sync.running) { location.reload(); return; }
      const libs = await fetchJSON(`${root}api/libraries`, { key: "libs", retries: 0 });
      const found = libs.libraries.reduce((n, l) => n + l.items, 0);
      if (count) count.textContent = `${found} titles found so far`;
    } catch (error) {
      if (error.aborted) return;
    }
    setTimeout(tick, 2000);
  };
  setTimeout(tick, 2000);
}
