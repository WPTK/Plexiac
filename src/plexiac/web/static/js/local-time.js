// Shows every <time data-local datetime="..."> in the reader's own zone. The text inside the element is the plain
// date the server wrote; it stays when script is off. The datetime value carries an offset, so any zone is right.
const day = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
const full = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

for (const el of document.querySelectorAll("time[data-local][datetime]")) {
  const when = new Date(el.getAttribute("datetime"));
  if (Number.isNaN(when.getTime())) continue;
  el.textContent = (el.dataset.local === "time" ? full : day).format(when);
}
