// The saved gallery: "More" appends the next page; the item page has the output bar and a confirmed Delete.

import { fetchBlob, fetchText } from "./net.js";
import { announce, openDialog } from "./ui.js";
import { initOutputBar } from "./share.js";
import { safeFileName } from "./make-core.js";

const base = document.body.dataset.root || "/";

function grid() {
  if (document.getElementById("deleted-note")) announce("Deleted");
  // Elements are looked up when the button is pressed, so nothing here can hold on to a removed one.
  document.addEventListener("click", async (event) => {
    const more = event.target instanceof Element ? event.target.closest("#saved-more") : null;
    if (!more) return;
    event.preventDefault();
    const list = document.getElementById("saved-grid");
    const error = document.getElementById("saved-error");
    more.setAttribute("aria-busy", "true");
    error.hidden = true;
    try {
      // The next page is the server's own page, so a card looks exactly as it does on first load.
      const html = await fetchText(more.href, { key: "saved-more" });
      const doc = new DOMParser().parseFromString(html, "text/html");
      const cards = [...doc.querySelectorAll("#saved-grid > li")].map((card) => document.adoptNode(card));
      list.append(...cards);
      announce(`${cards.length} more loaded`);
      const next = doc.getElementById("saved-more");
      if (next) {
        more.href = next.getAttribute("href");
        more.removeAttribute("aria-busy");
      } else {
        more.remove();            // the button had focus: it moves to the first new card below
      }
      cards[0]?.querySelector("a")?.focus();
    } catch (e) {
      if (e.aborted) return;
      more.removeAttribute("aria-busy");
      error.textContent = e.message;
      error.hidden = false;
    }
  });
}

function itemPage(root) {
  const id = root.dataset.id;
  const animated = root.dataset.animated === "true";
  const mime = root.dataset.mime;
  const ext = mime.split("/")[1].replace("jpeg", "jpg");
  const fetchFile = () => fetchBlob(`${base}api/saved/${id}/file`, { key: "saved-file" });
  const bar = initOutputBar(document.querySelector("[data-output]"), {
    getBlob: fetchFile,
    fileName: safeFileName(root.dataset.title, ext),
    mime,
    animated,
    linkUrl: `${base}saved/${id}`,
  });
  if (bar.wants()) bar.prepare(fetchFile());      // have the file ready before anyone taps Share or Copy

  const dialog = document.getElementById("delete-dialog");
  const open = document.getElementById("delete-open");
  const error = document.getElementById("delete-error");
  open?.addEventListener("click", (event) => {
    event.preventDefault();
    error.hidden = true;
    openDialog(dialog);
  });
  document.getElementById("delete-confirm").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.setAttribute("aria-busy", "true");
    button.disabled = true;
    try {
      try {
        await fetchText(`${base}api/saved/${id}`, { method: "DELETE", key: "saved-delete", retries: 0 });
      } catch (e) {
        if (e.status !== 404) throw e;      // already gone is fine
      }
      window.location.assign(`${base}saved?deleted=1`);
    } catch (e) {
      button.removeAttribute("aria-busy");
      button.disabled = false;
      button.focus();                        // disabling it dropped focus
      error.textContent = e.message || "It could not be deleted. Try again.";
      error.hidden = false;
    }
  });
  dialog.addEventListener("close", () => open?.focus());
}

const item = document.querySelector("[data-saved-item]");
if (item) itemPage(item); else grid();
