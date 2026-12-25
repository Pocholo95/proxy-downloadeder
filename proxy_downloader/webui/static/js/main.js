// Navigation (hash routes) and the header.
import { html, icon, patch, speed } from "./core.js";
import { groupOf, onTasks, refresh, store } from "./tasks.js";
import downloads from "./downloads.js";
import uploads from "./uploads.js";
import files from "./files.js";
import watchers from "./watchers.js";
import history from "./history.js";
import settings from "./settings.js";

const VIEWS = {
  descargas: ["down", downloads], subidas: ["up", uploads], archivos: ["folder", files],
  vigiladas: ["eye", watchers], historial: ["clock", history], ajustes: ["sliders", settings],
};
let current = null;

function drawHeader() {
  const busy = (list) => list.filter((t) => ["active", "queued"].includes(groupOf(t))).length;
  const badge = { descargas: busy(store.downloads), subidas: busy(store.uploads), vigiladas: watchers.unseen() };
  patch(document.getElementById("nav"), html`${Object.entries(VIEWS).map(([id, [ico, view]]) => html`
    <a href="#/${id}" data-key="${id}" ${id === current ? html`aria-current="page"` : ""}>${icon(ico)}<span>${view.title}</span>${badge[id] ? html`<b class="badge">${badge[id]}</b>` : ""}</a>`)}`);
  const rate = (list) => list.reduce((n, t) => n + (groupOf(t) === "active" ? t.speed : 0), 0);
  const [d, u] = [rate(store.downloads), rate(store.uploads) + store.downloads.reduce((n, t) => n + (t.up || 0), 0)];
  patch(document.getElementById("speeds"), html`${d ? html`<span title="Bajando">${icon("down")}${speed(d)}</span>` : ""}${u ? html`<span title="Subiendo">${icon("up")}${speed(u)}</span>` : ""}`);
  document.title = d ? `${speed(d)} · Proxy Downloader` : `${VIEWS[current][1].title} · Proxy Downloader`;
}

function route() {
  const [id, ...rest] = location.hash.replace(/^#\/?/, "").split("/");
  const next = VIEWS[id] ? id : "descargas";
  if (next !== current) window.scrollTo(0, 0);
  current = next;
  for (const v of Object.keys(VIEWS)) document.getElementById(`view-${v}`).hidden = v !== current;
  let path = "";
  try { path = rest.map(decodeURIComponent).join("/"); } catch { /* a hand-typed, malformed address */ }
  VIEWS[current][1].show(path);
  drawHeader();
}

onTasks(() => {
  watchers.poll(current === "vigiladas").then(drawHeader);
  drawHeader();
  VIEWS[current][1].update?.();
});
window.addEventListener("hashchange", route);
route();
refresh();
