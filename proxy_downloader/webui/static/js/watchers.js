// Vigiladas: folders checked on a schedule, and what each check discovered.
import {
  ago, api, attempt, confirmDialog, copy, del, eta, filesHref, html, icon, iconBtn, onAct, parentDir,
  patch, patchApi, plural, post, previewDialog, promptDialog, relPath, siteLink, toast, when,
} from "./core.js";

const root = document.getElementById("view-vigiladas");
root.innerHTML = String(html`
  <div class="page-intro"><h1>Carpetas vigiladas</h1>
    <p class="muted">Se descargan al agregarlas y luego se revisan solas. Solo baja lo nuevo: si borras un archivo tuyo, no vuelve. Para juntar varios enlaces en una carpeta, ponles el mismo nombre.</p></div>
  <form class="panel watch-form">
    <label class="field wide"><span>Enlace de la carpeta o álbum</span><input type="url" name="url" required placeholder="https://bunkr.cr/a/…"></label>
    <label class="field"><span>Nombre (opcional)</span><input type="text" name="folder" list="watch-names" autocomplete="off"></label>
    <label class="field narrow"><span>Cada (horas)</span><input type="number" name="hours" min="1" value="24" required></label>
    <button type="submit" class="btn primary">Vigilar</button>
  </form>
  <datalist id="watch-names"></datalist>
  <div id="watch-list"></div>`);
const listEl = document.getElementById("watch-list");
const form = root.querySelector("form");
let items = null;
const open = new Set();
const finds = {}; // watcher id -> {sig, batches}
const shown = {}; // batch key -> files shown
const FILES = 12;

// ── What's new since the last visit (kept per browser) ───────────────
const SEEN = "watchers-seen";
const readSeen = () => Number(localStorage.getItem(SEEN)) || 0;
let seen = readSeen(); // finds after this are marked "Nuevo" during this visit
if (!seen) markSeen(); // first time here: don't flag the whole past
function markSeen() { localStorage.setItem(SEEN, String(Date.now() / 1000)); }
const isNew = (at) => at > seen;

// ── Drawing ──────────────────────────────────────────────────────────

const FILE_STATUS = {
  done: ["ok", ""], gone: ["", "Ya no está en disco"], missing: ["bad", "Sin descargar, se reintenta en la próxima revisión"],
  failed: ["bad", "Falló, se reintenta en la próxima revisión"], cancelled: ["bad", "Cancelado, se reintenta en la próxima revisión"],
  queued: ["", "En cola"], running: ["live", "Descargando"], skipped: ["ok", ""], needs_confirm: ["", "Ya no está en disco"],
};

function fileLine(f) {
  const [tone, text] = FILE_STATUS[f.status] || ["", f.status];
  const rel = f.path ? relPath(f.path) : null;
  const label = html`${icon(f.kind || "file")}<span>${f.name}</span>`;
  return html`<li class="find"><span class="dot ${tone}"></span>
    ${rel && f.kind ? html`<button type="button" class="file-name" data-act="preview" data-rel="${rel}" data-kind="${f.kind}">${label}</button>`
      : rel ? html`<a class="file-name" href="${filesHref(parentDir(rel))}">${label}</a>` : html`<span class="file-name">${label}</span>`}
    <span class="muted find-status">${text}</span>
    ${f.url ? html`<div class="acts">${siteLink(f.url, icon("open"), "icon-btn")}${iconBtn("copy-file", "link", "Copiar enlace", html`data-link="${f.url}"`)}</div>` : ""}</li>`;
}

function batch(w, b) {
  const key = `${w.id}:${b.at}`;
  // The initial download is context, not news: closed until asked for.
  const limit = shown[key] ?? (b.initial ? 0 : FILES);
  const rest = b.files.length - limit;
  const hidden = b.count - b.files.length;
  return html`<section class="batch" data-key="${key}">
    <h3>${b.initial ? `Descarga inicial, ${plural(b.count, "archivo", "archivos")}` : plural(b.count, "archivo nuevo", "archivos nuevos")}
      ${!b.initial && isNew(b.at) ? html`<span class="tag">Nuevo</span>` : ""}<span class="muted">${when(b.at)}</span></h3>
    <ul>${b.files.slice(0, limit).map(fileLine)}</ul>
    ${rest > 0 ? html`<button type="button" class="btn small quiet" data-act="more" data-batch="${key}" data-next="${limit ? b.files.length : 50}">${limit ? `Ver ${rest} más` : "Ver archivos"}</button>` : ""}
    ${rest <= 0 && hidden > 0 ? html`<p class="muted">Y ${hidden} más, en la carpeta.</p>` : ""}
  </section>`;
}

function news(w) {
  if (w.latest) {
    const { count, names, at } = w.latest;
    return html`<div class="news"><p><b>${plural(count, "archivo nuevo", "archivos nuevos")}</b> ${ago(at)}
        ${isNew(at) ? html`<span class="tag">Nuevo</span>` : ""}
        ${w.quiet_checks ? html`<span class="muted">Desde entonces, ${plural(w.quiet_checks, "revisión", "revisiones")} sin novedades</span>` : ""}</p>
      <p class="muted names">${names.join(", ")}${count > names.length ? ` y ${count - names.length} más` : ""}</p></div>`;
  }
  if (!w.last_check || w.last_status === "error") return "";
  return html`<div class="news"><p class="muted">Nada nuevo desde que la vigilas${w.initial_count ? `, aparte de la descarga inicial de ${plural(w.initial_count, "archivo", "archivos")}` : ""}.</p></div>`;
}

function row(w, shared) {
  const failed = w.last_status === "error";
  const isOpen = open.has(w.id);
  const soon = w.next_check - Date.now() / 1000;
  const next = w.checking ? "Revisando ahora" : !w.enabled ? "En pausa" : soon <= 60 ? "Se revisa en un momento" : `Próxima revisión en ${eta(soon)}`;
  const facts = [
    w.last_check ? `Revisada ${ago(w.last_check)}` : null, next, w.remote_count ? plural(w.remote_count, "archivo", "archivos") : null, w.site,
    w.retrying ? `${plural(w.retrying, "archivo pendiente", "archivos pendientes")} de antes` : null,
  ].filter(Boolean);
  const rel = relPath(w.folder);
  const detail = finds[w.id]?.batches;
  return html`<li class="task" data-key="${w.id}" data-id="${w.id}"><div class="task-row">
    <button type="button" class="icon-btn expand" data-act="toggle" aria-expanded="${isOpen ? "true" : "false"}" aria-label="Ver hallazgos y ajustes">${icon("chevron")}</button>
    <div class="task-main"><div class="task-name" title="${shared ? w.url : w.name || w.url}">${(!shared && w.name) || siteLink(w.url, w.url)}</div>
      ${w.name && !shared ? html`<div class="watch-url">${siteLink(w.url, w.url)}</div>` : ""}
      <div class="facts">${facts.map((f) => html`<span>${f}</span>`)}</div>
      ${failed ? html`<div class="msg bad-text">${w.last_error}</div>` : ""}</div>
    <div class="acts">
      <button type="button" class="btn small" data-act="check" ${w.checking ? "disabled" : ""}>Revisar ahora</button>
      ${rel != null && w.last_check && !shared ? html`<a class="btn small quiet" href="${filesHref(rel)}">Ver en Archivos</a>` : ""}
      ${iconBtn("copy", "link", "Copiar enlace")}
    </div></div>
    ${news(w)}
    ${isOpen ? html`<div class="watch-detail">
      ${!detail ? html`<p class="muted">Cargando…</p>` : detail.length ? detail.map((b) => batch(w, b)) : html`<p class="muted">Todavía no hay hallazgos.</p>`}
      <div class="watch-tools">
        <label class="every">Revisar cada <input type="number" min="1" data-ctl="${w.interval_hours}" value="${w.interval_hours}" aria-label="Horas entre revisiones"> horas</label>
        <span class="grow"></span>
        ${shared ? "" : html`<button type="button" class="btn small quiet" data-act="join">Agregar otro enlace</button>`}
        <button type="button" class="btn small quiet" data-act="pause">${w.enabled ? "Pausar" : "Reanudar"}</button>
        ${iconBtn("edit", "edit", "Cambiar enlace")}${iconBtn("remove", "trash", "Dejar de vigilar")}
      </div></div>` : ""}
  </li>`;
}
// Links that save in the same folder go together.
function folderGroup(list) {
  if (list.length === 1) return row(list[0]);
  const rel = relPath(list[0].folder);
  return html`<li class="watch-group" data-key="g:${list[0].folder}" data-id="${list[0].id}">
    <header><h2>${icon("folder")}${list[0].folder.replaceAll("\\", "/").split("/").pop()}</h2><span class="muted">${plural(list.length, "enlace", "enlaces")}</span><span class="grow"></span>
      <button type="button" class="btn small quiet" data-act="join">Agregar otro enlace</button>
      ${rel != null ? html`<a class="btn small quiet" href="${filesHref(rel)}">Ver en Archivos</a>` : ""}</header>
    <ul class="tasks">${list.map((w) => row(w, true))}</ul></li>`;
}
function draw() {
  const order = (w) => w.latest?.at || 0;
  const groups = new Map();
  for (const w of [...(items || [])].sort((a, b) => order(b) - order(a) || b.created_at - a.created_at)) {
    groups.set(w.folder, [...(groups.get(w.folder) || []), w]);
  }
  patch(document.getElementById("watch-names"), html`${[...new Set((items || []).map((w) => w.name).filter(Boolean))].map((n) => html`<option value="${n}"></option>`)}`);
  patch(listEl, !items ? html`<p class="muted">Cargando…</p>` : items.length
    ? html`<ul class="tasks">${[...groups.values()].map(folderGroup)}</ul>`
    : html`<p class="empty">Todavía no vigilas ninguna carpeta.</p>`);
}

let lastLoad = 0;
async function load() {
  lastLoad = Date.now();
  try { items = await api("/api/watchers"); } catch { return; } // the offline banner already says so
  draw();
  items.filter((w) => open.has(w.id)).forEach(loadFinds);
}
// Reloaded only when something could have changed: another check, or a
// download of this folder still moving.
async function loadFinds(w) {
  const busy = w.job_status && !["done", "done_with_errors", "error", "cancelled"].includes(w.job_status);
  const sig = `${w.last_check}|${w.job_status}`;
  if (finds[w.id]?.sig === sig && !busy) return;
  try { finds[w.id] = { sig, batches: await api(`/api/watchers/${w.id}/finds`) }; } catch (err) {
    if (!err.offline) toast(err.message, "error");
    return;
  }
  draw();
}
const of = (btn) => items.find((w) => w.id === btn.closest("[data-id]").dataset.id);
const act = (fn) => async (btn) => { await attempt(() => fn(of(btn))); load(); };
onAct(listEl, {
  toggle(btn) {
    const w = of(btn);
    if (!open.delete(w.id)) { open.add(w.id); loadFinds(w); }
    draw();
  },
  more(btn) { shown[btn.dataset.batch] = Number(btn.dataset.next); draw(); },
  preview: (btn) => previewDialog(btn.dataset.rel, btn.dataset.kind),
  check: act((w) => post(`/api/watchers/${w.id}/check`)),
  pause: act((w) => patchApi(`/api/watchers/${w.id}`, { enabled: !w.enabled })),
  copy: (btn) => copy(of(btn).url),
  "copy-file": (btn) => copy(btn.dataset.link),
  edit: act(async (w) => {
    const url = await promptDialog("Cambiar enlace", "Enlace nuevo, por ejemplo si el sitio cambió de dominio", w.url, "Guardar");
    if (url && url !== w.url) await patchApi(`/api/watchers/${w.id}`, { url });
  }),
  join: act(async (w) => {
    const url = await promptDialog("Agregar otro enlace", "Enlace de otra carpeta o álbum. Se guarda en esta misma carpeta y se omite lo que ya esté", "", "Vigilar");
    if (url?.trim()) { await post("/api/watchers", { url: url.trim(), join: w.id }); toast("Enlace agregado"); }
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

export default {
  title: "Vigiladas",
  show() {
    seen = readSeen();
    markSeen();
    draw();
    load();
  },
  // Every poll while on screen; now and then otherwise, for the nav badge.
  async poll(visible) {
    if (visible) markSeen();
    if (visible || Date.now() - lastLoad > 30000) await load();
  },
  unseen: () => (items || []).reduce((n, w) => n + (w.latest && w.latest.at > readSeen() ? w.latest.count : 0), 0),
};
