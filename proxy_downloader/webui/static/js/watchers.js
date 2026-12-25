// Vigiladas: folders checked on a schedule for new files.
import { api, attempt, confirmDialog, copy, del, eta, filesHref, html, iconBtn, onAct, patch, patchApi, post, promptDialog, relPath, toast, when } from "./core.js";

const root = document.getElementById("view-vigiladas");
root.innerHTML = String(html`
  <div class="page-intro"><h1>Carpetas vigiladas</h1>
    <p class="muted">Se descargan al agregarlas y luego se revisan solas. Solo baja lo nuevo: si borras un archivo tuyo, no vuelve.</p></div>
  <form class="panel watch-form">
    <label class="field wide"><span>Enlace de la carpeta o álbum</span><input type="url" name="url" required placeholder="https://bunkr.cr/a/…"></label>
    <label class="field"><span>Nombre (opcional)</span><input type="text" name="folder"></label>
    <label class="field narrow"><span>Cada (horas)</span><input type="number" name="hours" min="1" value="24" required></label>
    <button type="submit" class="btn primary">Vigilar</button>
  </form>
  <div id="watch-list"></div>`);
const listEl = document.getElementById("watch-list");
const form = root.querySelector("form");
let items = null;

function row(w) {
  const failed = w.last_status === "error";
  const soon = w.next_check - Date.now() / 1000;
  const status = w.checking ? "Revisando ahora" : !w.enabled ? "En pausa" : soon <= 60 ? "Se revisa en un momento" : `Próxima revisión en ${eta(soon)}`;
  const news = failed ? null : w.last_check ? (w.last_new ? `${w.last_new} nuevos en la última revisión` : "Sin novedades") : null;
  const rel = relPath(w.output_dir);
  return html`<li class="task" data-key="${w.id}" data-id="${w.id}"><div class="task-row">
    <span class="dot ${w.checking ? "live" : failed ? "bad" : w.enabled ? "ok" : ""}"></span>
    <div class="task-main"><div class="task-name" title="${w.url}">${w.name || w.url}</div>
      <div class="facts"><span>${status}</span><span>${w.site}</span>${news ? html`<span>${news}</span>` : ""}
        ${w.remote_count ? html`<span>${w.remote_count} archivos en total</span>` : ""}${w.last_check ? html`<span>Revisada ${when(w.last_check)}</span>` : ""}</div>
      ${failed ? html`<div class="msg bad-text">${w.last_error}</div>` : ""}</div>
    <div class="acts">
      <label class="every">Cada <input type="number" min="1" data-ctl="${w.interval_hours}" value="${w.interval_hours}" aria-label="Horas entre revisiones"> h</label>
      <button type="button" class="btn small" data-act="check" ${w.checking ? "disabled" : ""}>Revisar ahora</button>
      <button type="button" class="btn small quiet" data-act="pause">${w.enabled ? "Pausar" : "Reanudar"}</button>
      ${rel != null && w.dir_name ? html`<a class="btn small quiet" href="${filesHref(rel ? `${rel}/${w.dir_name}` : w.dir_name)}">Ver</a>` : ""}
      ${iconBtn("copy", "link", "Copiar enlace")}${iconBtn("edit", "edit", "Cambiar enlace")}${iconBtn("remove", "trash", "Dejar de vigilar")}
    </div></div></li>`;
}
function draw() {
  patch(listEl, !items ? html`<p class="muted">Cargando…</p>` : items.length ? html`<ul class="tasks">${items.map(row)}</ul>`
    : html`<p class="empty">Todavía no vigilas ninguna carpeta.</p>`);
}
async function load() {
  try { items = await api("/api/watchers"); } catch { return; } // the offline banner already says so
  draw();
}
const of = (btn) => items.find((w) => w.id === btn.closest("[data-id]").dataset.id);
const act = (fn) => async (btn) => { await attempt(() => fn(of(btn))); load(); };
onAct(listEl, {
  check: act((w) => post(`/api/watchers/${w.id}/check`)),
  pause: act((w) => patchApi(`/api/watchers/${w.id}`, { enabled: !w.enabled })),
  copy: (btn) => copy(of(btn).url),
  edit: act(async (w) => {
    const url = await promptDialog("Cambiar enlace", "Enlace nuevo, por ejemplo si el sitio cambió de dominio", w.url, "Guardar");
    if (url && url !== w.url) await patchApi(`/api/watchers/${w.id}`, { url });
  }),
  remove: act(async (w) => {
    if (await confirmDialog("Dejar de vigilar", "Ya no se buscarán archivos nuevos. Lo descargado se queda.", "Dejar de vigilar")) await del(`/api/watchers/${w.id}`);
  }),
});
listEl.addEventListener("change", async (e) => {
  await attempt(() => patchApi(`/api/watchers/${of(e.target).id}`, { interval_hours: e.target.value }));
  e.target.blur();
  load();
});
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = form.elements;
  const ok = await attempt(() => post("/api/watchers", { url: f.url.value.trim(), name: f.folder.value.trim() || null, interval_hours: f.hours.value }));
  if (ok) { form.reset(); toast("Carpeta vigilada"); }
  load();
});

export default { title: "Vigiladas", show() { draw(); load(); }, update: load };
