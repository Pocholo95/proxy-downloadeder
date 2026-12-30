// Videos duplicados: starts a scan and goes through what it found.
import { ago, api, attempt, bytes, confirmDialog, del, html, icon, onAct, openDialog, parentDir, patch, plural, post, previewDialog, toast } from "./core.js";

const PAGE = 50;
const THUMB_TRIES = 4; // the server makes a few at a time and turns the rest away
const BUSY = ["running", "cancelling"];
const base = (p) => p.split("/").pop();
const place = (p) => (p ? p.split("/").join(" / ") : "Descargas");
function length(secs) {
  const s = Math.round(secs);
  const mm = String(Math.floor((s % 3600) / 60)).padStart(2, "0");
  return `${s >= 3600 ? `${Math.floor(s / 3600)}:` : ""}${mm}:${String(s % 60).padStart(2, "0")}`;
}

// `onDeleted` runs after files are deleted.
export function openDuplicates(path, onDeleted) {
  const dlg = openDialog("Videos duplicados", html`<div class="dup"></div>`, { wide: true });
  const body = dlg.querySelector(".dup");
  const marked = new Set(); // paths to delete
  const tries = new Map(); // thumbnail -> failed attempts
  let scan = null;
  let results = null;
  let limit = PAGE;
  let deleting = false;
  let deep = false;

  const all = () => results?.groups.flatMap((g) => g.items) || [];

  function row(group, item, index) {
    const on = marked.has(item.path);
    // One copy always stays.
    const last = !on && group.items.every((i) => i === item || marked.has(i.path));
    const url = `/api/files/thumb?path=${encodeURIComponent(item.path)}&v=${item.size}`;
    const failed = tries.get(url) || 0;
    return html`<li class="dup-item ${on ? "marked" : ""}" data-key="${item.path}">
      <input type="checkbox" data-ctl data-mark="${item.path}" ${on ? "checked" : ""} ${last || deleting ? "disabled" : ""}
        title="${last ? "Una copia siempre se queda" : "Marcar para borrar"}" aria-label="Marcar ${base(item.path)} para borrar">
      <button type="button" class="dup-thumb" data-act="preview" data-path="${item.path}" ${item.kind ? "" : "disabled"} aria-label="Ver ${base(item.path)}">
        ${item.kind && failed < THUMB_TRIES ? html`<img loading="lazy" alt="" data-url="${url}" src="${url}&try=${failed}">` : icon("video")}</button>
      <div class="task-main"><div class="task-name" title="${item.path}">${base(item.path)}</div>
        <div class="facts"><span>${place(parentDir(item.path))}</span></div>
        <div class="facts"><span>${bytes(item.size)}</span><span>${item.resolution || ""}</span><span>${item.codec || ""}</span>
          ${item.bitrate ? html`<span>${item.bitrate} kbps</span>` : ""}<span>${length(item.duration)}</span><span>${item.similarity} % parecido</span></div></div>
      ${index === 0 ? html`<span class="tag" title="Conviene conservar esta: la de mayor resolución y, si empatan, mayor bitrate">Conservar</span>` : ""}</li>`;
  }

  function draw() {
    if (!scan) return patch(body, html`<p class="muted">Cargando…</p>`);
    const busy = BUSY.includes(scan.status);
    const groups = results?.groups || [];
    const pick = all().filter((i) => marked.has(i.path));
    patch(body, html`
      <div class="dup-scan" data-key="scan">${busy ? html`
        <div class="task-main"><div>${scan.status === "cancelling" ? "Cancelando…" : `${scan.deep ? "Búsqueda profunda" : "Buscando"} en ${place(scan.path)}`}</div>
          <div class="facts"><span>${scan.total ? `${scan.done} de ${plural(scan.total, "video", "videos")}` : scan.downloading ? "Descargando la IA (unos 35 MB, solo esta vez)" : "Leyendo las carpetas"}</span></div>
          <div class="bar ${scan.total ? "" : "unknown"}"><i style="width:${scan.total ? scan.percent : 100}%"></i></div></div>
        <button type="button" class="btn small" data-act="cancel" ${scan.status === "cancelling" ? "disabled" : ""}>Cancelar</button>`
      : html`<div class="task-main"><div>Buscar en ${place(path)} y sus subcarpetas</div>
          <div class="msg">La primera vez puede tardar bastante. Las siguientes solo leen los videos nuevos.</div>
          <label class="check dup-deep"><input type="checkbox" data-ctl data-deep ${deep ? "checked" : ""}> Búsqueda profunda con IA</label>
          <div class="msg">Encuentra también copias espejadas, recortadas o editadas. Tarda más y usa más procesador. La primera vez descarga unos 35 MB.</div>
          ${scan.status === "error" ? html`<div class="msg bad-text">${scan.error}</div>` : scan.status === "cancelled" ? html`<div class="msg">Búsqueda cancelada</div>` : ""}</div>
        <button type="button" class="btn small primary" data-act="scan" ${deleting ? "disabled" : ""}>Buscar</button>`}</div>
      ${results?.finished_at ? html`<div class="dup-head" data-key="head"><p class="muted">${groups.length
        ? `${plural(groups.length, "grupo", "grupos")} en ${place(results.path)}, ${ago(results.finished_at)}`
        : `No hay duplicados en ${place(results.path)}, ${ago(results.finished_at)}`}</p>
        ${groups.length ? html`<button type="button" class="btn small quiet" data-act="suggest" ${deleting ? "disabled" : ""}>Marcar las demás copias</button>` : ""}</div>` : ""}
      ${groups.slice(0, limit).map((g) => html`<ul class="dup-group" data-key="${g.id}">${g.ai ? html`<li class="dup-note warn-text" data-key="note">Encontrado por la IA: míralos antes de borrar</li>` : ""}${g.items.map((i, n) => row(g, i, n))}</ul>`)}
      ${groups.length > limit ? html`<button type="button" class="btn quiet" data-key="more" data-act="more">Ver ${Math.min(PAGE, groups.length - limit)} más</button>` : ""}
      ${pick.length ? html`<footer class="dup-foot" data-key="foot"><button type="button" class="btn small quiet" data-act="clear" ${deleting ? "disabled" : ""}>Quitar marcas</button>
        <button type="button" class="btn small danger" data-act="delete" ${deleting ? "disabled" : ""}>${deleting ? "Borrando…" : `Borrar ${plural(pick.length, "video", "videos")} (${bytes(pick.reduce((n, i) => n + i.size, 0))})`}</button></footer>` : ""}`);
  }

  async function loadResults() {
    const data = await api("/api/duplicates?groups=1");
    ({ scan, results } = data);
    const alive = new Set(all().map((i) => i.path));
    for (const p of marked) if (!alive.has(p)) marked.delete(p);
    // Whatever changed, a group never ends up with every copy marked.
    for (const g of results.groups) if (g.items.every((i) => marked.has(i.path))) marked.delete(g.items[0].path);
    draw();
  }

  async function poll() {
    if (!dlg.isConnected) return;
    if (scan && BUSY.includes(scan.status)) {
      try {
        const next = (await api("/api/duplicates")).scan;
        if (BUSY.includes(next.status)) { scan = next; draw(); } else await loadResults();
      } catch { /* offline for a moment: try again */ }
    }
    setTimeout(poll, 1000);
  }

  onAct(dlg, {
    scan: () => attempt(async () => { ({ scan } = await post("/api/duplicates/scan", { path, deep })); draw(); }),
    cancel: () => attempt(async () => { await post("/api/duplicates/cancel"); scan = { ...scan, status: "cancelling" }; draw(); }),
    more: () => { limit += PAGE; draw(); },
    clear: () => { marked.clear(); draw(); },
    suggest() {
      marked.clear();
      // What only the AI matched is for the user to judge, one by one.
      for (const g of results.groups) if (!g.ai) g.items.slice(1).forEach((i) => marked.add(i.path));
      limit = Math.max(limit, results.groups.length); // nothing marked out of sight
      draw();
    },
    preview(btn) {
      const group = results.groups.find((g) => g.items.some((i) => i.path === btn.dataset.path));
      const list = group.items.filter((i) => i.kind).map((i) => ({ path: i.path, kind: i.kind }));
      previewDialog(btn.dataset.path, "video", list);
    },
    async delete() {
      const paths = [...marked];
      const what = paths.length === 1 ? `"${base(paths[0])}"` : plural(paths.length, "video", "videos");
      if (!(await confirmDialog("Borrar del disco", `Se va a borrar ${what} para siempre. No se puede deshacer.`, "Borrar", true))) return;
      deleting = true;
      draw();
      const errors = [];
      for (const p of paths) {
        try { await del("/api/files", { path: p }); marked.delete(p); } catch (err) { errors.push(`${base(p)}: ${err.message}`); }
      }
      deleting = false;
      if (errors.length) toast(errors.slice(0, 3).join(". ") + (errors.length > 3 ? ` (y ${errors.length - 3} más)` : ""), "error");
      else toast("Borrado");
      await attempt(loadResults);
      onDeleted();
    },
  });
  dlg.addEventListener("change", (e) => {
    if (e.target.matches("[data-deep]")) { deep = e.target.checked; draw(); return; }
    const p = e.target.dataset.mark;
    if (!p) return;
    if (e.target.checked) marked.add(p); else marked.delete(p);
    draw();
  });
  dlg.addEventListener("error", (e) => {
    const { url } = e.target.dataset;
    if (!url) return;
    const failed = (tries.get(url) || 0) + 1;
    setTimeout(() => { tries.set(url, failed); if (dlg.isConnected) draw(); }, 1000);
  }, true);

  draw();
  attempt(loadResults).then((ok) => { if (ok) poll(); });
}
