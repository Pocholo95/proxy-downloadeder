// Historial: every file ever downloaded, used to avoid fetching it twice.
import { api, attempt, bytes, confirmDialog, copy, filesHref, html, icon, iconBtn, onAct, parentDir, patch, post, previewDialog, toast, when } from "./core.js";
import { refreshNow } from "./tasks.js";

const root = document.getElementById("view-historial");
root.innerHTML = String(html`
  <div class="page-intro"><h1>Historial</h1><p class="muted">Lo que ya bajaste. Si vuelves a pegar uno de estos enlaces, se omite.</p></div>
  <div class="list-tools"><input type="search" placeholder="Buscar por nombre, sitio o ruta" aria-label="Buscar en el historial">
    <button type="button" class="btn quiet" data-act="clear">Vaciar historial</button></div>
  <div id="history-list"></div>`);
const listEl = document.getElementById("history-list");
const search = root.querySelector("input");
const PAGE = 100;
let items = null;
let limit = PAGE;

function row(e) {
  const label = html`${icon(e.kind || "file")}<span>${e.name || e.file_id}</span>`;
  const canPreview = e.exists && e.kind && e.rel_path;
  return html`<li class="file history" data-key="${e.key}" data-id="${e.key}">
    ${canPreview ? html`<button type="button" class="file-name" data-act="preview">${label}</button>` : html`<span class="file-name">${label}</span>`}
    <span class="muted file-size">${e.exists ? bytes(e.size) : html`<span class="warn-text">Ya no está en disco</span>`}</span>
    <span class="muted file-date">${e.site}, ${when(e.recorded_at)}</span>
    <div class="acts">${e.exists && e.rel_path ? html`<a class="btn small quiet" href="${filesHref(parentDir(e.rel_path))}">Ver en Archivos</a>` : ""}
      <button type="button" class="btn small quiet" data-act="again">Descargar de nuevo</button>${e.url ? iconBtn("copy", "link", "Copiar enlace") : ""}${iconBtn("forget", "x", "Olvidar este registro")}</div></li>`;
}
function draw() {
  if (!items) return patch(listEl, html`<p class="muted">Cargando…</p>`);
  const q = search.value.trim().toLowerCase();
  const rows = items.filter((e) => `${e.name || ""} ${e.site} ${e.path || ""}`.toLowerCase().includes(q));
  patch(listEl, !rows.length ? html`<p class="empty">${items.length ? "Nada coincide con la búsqueda." : "Todavía no hay descargas registradas."}</p>`
    : html`<ul class="files">${rows.slice(0, limit).map(row)}</ul>
      ${rows.length > limit ? html`<button type="button" class="btn quiet more" data-act="more">Ver más (${rows.length - limit})</button>` : ""}`);
}
async function load() {
  if (await attempt(async () => { items = await api("/api/history"); })) draw();
}
const of = (btn) => items.find((e) => e.key === btn.closest("[data-id]").dataset.id);
onAct(root, {
  preview: (btn) => previewDialog(of(btn).rel_path, of(btn).kind),
  more() { limit += PAGE; draw(); },
  copy: (btn) => copy(of(btn).url),
  async forget(btn) { await attempt(() => post("/api/history/delete", { key: of(btn).key })); load(); },
  async again(btn) {
    const e = of(btn);
    if (e.exists && !(await confirmDialog("Descargar de nuevo", "Cuando la descarga termine, reemplaza al archivo actual. Si falla, el actual se queda como está.", "Descargar"))) return;
    if (await attempt(() => post("/api/history/redownload", { key: e.key }))) { toast("Agregado a Descargas"); refreshNow(); }
    load();
  },
  async clear() {
    if (!items?.length || !(await confirmDialog("Vaciar historial", `Se olvidan ${items.length} registros. Los archivos no se borran, pero un enlace repetido podría bajarse otra vez.`, "Vaciar", true))) return;
    await attempt(() => post("/api/history/clear"));
    load();
  },
});
search.addEventListener("input", () => { limit = PAGE; draw(); });

export default { title: "Historial", show() { draw(); load(); } };
