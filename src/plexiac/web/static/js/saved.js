// The saved gallery: "More" appends the next page; the item page has the output bar and a confirmed Delete.

import { fetchBlob, fetchJSON, fetchText } from "./net.js";
import { announce, openDialog } from "./ui.js";
import { initOutputBar } from "./share.js";

const base = document.body.dataset.root || "/";

function grid() {
  const list = document.getElementById("saved-grid");
  if (!list) {
    if (document.getElementById("deleted-note")) announce("Deleted");
    return;
  }
  if (document.getElementById("deleted-note")) announce("Deleted");
  const more = document.getElementById("saved-more");
  const error = document.getElementById("saved-error");
  if (!more) return;
  more.addEventListener("click", async (event) => {
    event.preventDefault();
    more.setAttribute("aria-busy", "true");
    error.hidden = true;
    try {
      const page = await fetchJSON(`${base}api/saved?limit=${more.dataset.limit}&before=${more.dataset.before}`, { key: "saved-more" });
      let first = null;
      for (const entry of page.items) {
        const card = document.getElementById("card-template").content.firstElementChild.cloneNode(true);
        const link = card.querySelector("a");
        link.href = `${base}saved/${entry.id}`;
        const thumb = card.querySelector(".thumb");
        if (entry.thumb_url) {
          const img = document.createElement("img");
          img.src = `${base}${entry.thumb_url.replace(/^\//, "")}`;
          img.alt = "";
          img.width = 320;
          img.height = 180;
          img.loading = "lazy";
          img.decoding = "async";
          thumb.prepend(img);
        }
        const kind = entry.kind.charAt(0).toUpperCase() + entry.kind.slice(1);
        card.querySelector("[data-title]").textContent = entry.title;
        card.querySelector("[data-kind]").textContent = kind;
        const when = card.querySelector("[data-when]");
        const date = new Date(entry.created_at * 1000);
        when.dateTime = date.toISOString();
        when.textContent = date.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
        if (entry.kind === "clip") {
          const badge = document.createElement("span");
          badge.className = "thumb-badge";
          badge.textContent = kind;
          thumb.append(badge);
        }
        list.append(card);
        first ??= link;
      }
      announce(`${page.items.length} more loaded`);
      if (page.next_before) {
        more.dataset.before = String(page.next_before);
        more.href = `${base}saved?before=${page.next_before}`;
        more.removeAttribute("aria-busy");
        first?.focus();
      } else {
        more.remove();
        first?.focus();
      }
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
  let blob = null;
  initOutputBar(document.querySelector("[data-output]"), {
    getBlob: async () => (blob ??= await fetchBlob(`${base}api/saved/${id}/file`, { key: "saved-file" })),
    fileName: `${root.dataset.title}.${ext}`,
    mime,
    animated,
    linkUrl: `${base}saved/${id}`,
  });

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
      error.textContent = e.message || "It could not be deleted. Try again.";
      error.hidden = false;
    }
  });
  dialog.addEventListener("close", () => open?.focus());
}

const item = document.querySelector("[data-saved-item]");
if (item) itemPage(item); else grid();
