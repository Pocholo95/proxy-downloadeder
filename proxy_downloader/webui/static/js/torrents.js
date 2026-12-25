// The two torrent windows: choosing what and where to download when one is
// added, and its details (files, peers, trackers) afterwards.
import {
  api, attempt, bytes, copy, del, eta, html, icon, join, onAct, openDialog, patch, pickFolder, plural, post, relPath, rootPath, speed, toast, when,
} from "./core.js";
import { refreshNow } from "./tasks.js";

const API = "/api/torrents/jobs";
const pct = (done, total) => (total ? Math.min(100, Math.floor((done / total) * 100)) : 100);

// ── File tree ────────────────────────────────────────────────────────

function buildTree(files) {
  const top = { dirs: new Map(), files: [], path: "" };
  // Every path of a multi-file torrent starts with the torrent's own name.
  const strip = files.length > 1 || files[0].path.includes("/") ? 1 : 0;
  for (const f of files) {
    const parts = f.path.split("/").slice(strip);
    let node = top;
    for (const dir of parts.slice(0, -1)) {
      if (!node.dirs.has(dir)) node.dirs.set(dir, { dirs: new Map(), files: [], path: join(node.path, dir), name: dir });
      node = node.dirs.get(dir);
    }
    node.files.push({ ...f, name: parts.at(-1) });
  }
  (function measure(n) {
    n.all = [...n.files];
    for (const d of n.dirs.values()) { measure(d); n.all.push(...d.all); }
    n.size = n.all.reduce((s, f) => s + f.size, 0);
  })(top);
  return top;
}
const byName = (a, b) => a.name.localeCompare(b.name, "es", { numeric: true, sensitivity: "base" });

// sel: Set of chosen indexes, or null for a read-only tree.
function treeRows(node, open, sel, depth = 0) {
  const pad = html`style="padding-left:${depth * 22 + 8}px"`;
  return [
    ...[...node.dirs.values()].sort(byName).flatMap((d) => [
      html`<li class="tree-row" data-key="d:${d.path}" ${pad}>
        <button type="button" class="icon-btn expand" data-act="fold" data-dir="${d.path}" aria-expanded="${open.has(d.path) ? "true" : "false"}" aria-label="Abrir ${d.name}">${icon("chevron")}</button>
        ${sel ? html`<input type="checkbox" data-pick="d:${d.path}" aria-label="Descargar ${d.name}">` : ""}
        <span class="tree-name">${icon("folder")}<span title="${d.name}">${d.name}</span></span>
        <span class="muted tree-size">${bytes(d.size)}</span></li>`,
      ...(open.has(d.path) ? treeRows(d, open, sel, depth + 1) : []),
    ]),
    ...node.files.sort(byName).map((f) => html`<li class="tree-row" data-key="f:${f.index}" ${pad}>
      <span class="tree-gap"></span>
      ${sel ? html`<input type="checkbox" data-pick="f:${f.index}" aria-label="Descargar ${f.name}">` : ""}
      <span class="tree-name ${f.selected || sel ? "" : "muted"}">${icon("file")}<span title="${f.name}">${f.name}</span></span>
      ${sel ? "" : html`<span class="muted tree-pct">${!f.selected ? "No se descarga" : f.done == null ? "" : `${pct(f.done, f.size)} %`}</span>`}
      <span class="muted tree-size">${bytes(f.size)}</span></li>`),
  ];
}
function dirsOf(node) { return [...node.dirs.values()].flatMap((d) => [d, ...dirsOf(d)]); }

// ── Limits ───────────────────────────────────────────────────────────

const num = (v) => (v ? String(v) : "");
export function limitFields(l) {
  const mode = !l.seed ? "no" : l.seed_ratio || l.seed_minutes ? "until" : "always";
  return html`<div class="grid2">
      <label class="field"><span>Límite de bajada (KB/s)</span><input type="number" min="0" step="1" name="down" value="${num(l.down_limit_kb)}" placeholder="Sin límite"></label>
      <label class="field"><span>Límite de subida (KB/s)</span><input type="number" min="0" step="1" name="up" value="${num(l.up_limit_kb)}" placeholder="Sin límite"></label></div>
    <label class="field"><span>Al terminar</span><select name="share">
      ${[["no", "Dejar de compartir"], ["until", "Compartir hasta un ratio o un tiempo"], ["always", "Compartir hasta que lo detenga"]].map(([v, text]) =>
        html`<option value="${v}" ${v === mode ? "selected" : ""}>${text}</option>`)}</select></label>
    <div class="grid2" data-until ${mode === "until" ? "" : "hidden"}>
      <label class="field"><span>Ratio</span><input type="number" min="0" step="any" name="ratio" value="${num(l.seed_ratio)}" placeholder="No cuenta"></label>
      <label class="field"><span>Horas compartiendo</span><input type="number" min="0" step="any" name="hours" value="${l.seed_minutes ? +(l.seed_minutes / 60).toFixed(2) : ""}" placeholder="No cuenta"></label>
      <p class="muted hint">Para con lo primero que se cumpla. Ratio 1 es subir tanto como pesa el torrent.</p></div>`;
}
export function watchLimits(root) {
  const share = root.querySelector("[name=share]");
  share.addEventListener("change", () => { root.querySelector("[data-until]").hidden = share.value !== "until"; });
}
export function readLimits(root) {
  const v = (k) => Number(root.querySelector(`[name=${k}]`).value) || 0;
  const mode = root.querySelector("[name=share]").value;
  const until = mode === "until";
  if (until && !v("ratio") && !v("hours")) throw new Error("Pon un ratio o unas horas, o elige otra opción en Al terminar");
  return {
    down_limit_kb: Math.round(v("down")), up_limit_kb: Math.round(v("up")), seed: mode !== "no",
    seed_ratio: until ? v("ratio") || null : null, seed_minutes: until && v("hours") ? Math.max(1, Math.round(v("hours") * 60)) : null,
  };
}
export function goalText(l) {
  if (!l.seed) return "Dejar de compartir al terminar";
  const goals = [l.seed_ratio ? `ratio ${l.seed_ratio}` : null, l.seed_minutes ? eta(l.seed_minutes * 60) : null].filter(Boolean);
  return goals.length ? `Compartir hasta ${goals.join(" o ")}` : "Compartir hasta detenerlo";
}
const limitsText = (l) => [
  goalText(l), l.down_limit_kb ? `bajada hasta ${speed(l.down_limit_kb)}` : null, l.up_limit_kb ? `subida hasta ${speed(l.up_limit_kb)}` : null,
].filter(Boolean).join(", ");

// For a torrent already in the list; a finished one can be shared again.
export async function editLimits(id) {
  let job;
  if (!(await attempt(async () => { job = await api(`${API}/${id}`); }))) return;
  const again = job.status === "done";
  const dlg = openDialog(again ? "Compartir de nuevo" : "Límites del torrent", html`<div class="torrent-add"><p class="wrap">${job.name || "Torrent"}</p>
    ${limitFields(again && !job.seed ? { ...job, seed: true } : job)}<p class="bad-text" role="alert" data-error></p></div>
    <footer><button type="button" class="btn" data-close>Volver</button><button type="submit" class="btn primary">${again ? "Compartir" : "Guardar"}</button></footer>`);
  watchLimits(dlg);
  dlg.querySelector("form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const limits = readLimits(dlg);
      if (again && !limits.seed) throw new Error("Elige hasta cuándo compartirlo");
      await post(`${API}/${id}/${again ? "start" : "limits"}`, again ? { limits } : limits);
      toast(again ? "Compartiendo de nuevo" : "Límites guardados");
      dlg.close();
      refreshNow();
    } catch (err) { dlg.querySelector("[data-error]").textContent = err.message; }
  });
}

// ── Adding ───────────────────────────────────────────────────────────

const folderText = (dir) => {
  const rel = relPath(dir);
  return rel == null ? dir : rel ? `Descargas / ${rel.split("/").join(" / ")}` : "Descargas";
};

// Resolves when the window closes, whatever was chosen. The torrent waits on
// the server meanwhile, so closing the window (or the tab) loses nothing.
function chooseFiles(id) {
  return new Promise((resolve) => {
    const dlg = openDialog("Agregar torrent", html`<div data-body></div><div data-limits hidden></div><footer></footer>`, { wide: true });
    const body = dlg.querySelector("[data-body]");
    body.className = "torrent-add";
    const foot = dlg.querySelector("footer");
    const limits = dlg.querySelector("[data-limits]"); // drawn once: it holds what the user types
    limits.className = "torrent-add limits";
    const open = new Set();
    let job = null;
    let tree = null;
    let sel = null;
    let dir = "";
    let error = "";
    let timer;

    function draw() {
      const waiting = !tree;
      const size = tree ? tree.all.reduce((n, f) => n + (sel.has(f.index) ? f.size : 0), 0) : 0;
      const tight = tree && job.free != null && size > job.free;
      const stopped = waiting && ["error", "cancelled"].includes(job?.status);
      patch(body, html`
        <h3 class="wrap">${job?.name || "Torrent"}</h3>
        ${waiting ? html`<p class="${stopped ? "bad-text" : "muted"}" role="status">${stopped ? job.error || "Cancelado"
            : `Buscando la lista de archivos entre quienes lo comparten${job?.peers ? `, ${plural(job.peers, "conectado", "conectados")}` : ""}…`}</p>
          ${stopped ? "" : html`<div class="bar unknown"><i style="width:100%"></i></div>
          <p class="muted">Lo que tarde depende de cuánta gente lo comparta. Si cierras, sigue buscando y queda En espera.</p>`}`
        : html`
          <div class="field"><span>Guardar en</span><div class="inline">
            <button type="button" class="btn folder-btn" data-act="folder">${icon("folder")}<span>${folderText(dir)}</span></button></div></div>
          <div class="tree-head"><label class="check"><input type="checkbox" data-pick="d:"> ${sel.size} de ${plural(tree.all.length, "archivo", "archivos")}</label>
            <span class="${tight ? "bad-text" : "muted"}">${bytes(size)}${job.free != null ? `, ${bytes(job.free)} libres` : ""}</span></div>
          <ul class="tree">${treeRows(tree, open, sel)}</ul>
          ${tight ? html`<p class="bad-text">No cabe en el disco. Elige menos archivos u otra carpeta.</p>` : ""}
          ${error ? html`<p class="bad-text" role="alert">${error}</p>` : ""}
          <div class="tree-head"><span class="muted">${job.limitsText}</span>
            <button type="button" class="link" data-act="limits" aria-expanded="${limits.hidden ? "false" : "true"}">${limits.hidden ? "Cambiar límites" : "Ocultar límites"}</button></div>`}`);
      patch(foot, html`<button type="button" class="btn quiet" data-act="discard">${job && ["held", "queued", "metadata"].includes(job.status) || stopped ? "Descartar" : "Quitar de la lista"}</button>
        <span class="grow"></span>
        <button type="button" class="btn" data-close>${job?.status === "held" || waiting && !stopped ? "Dejar en espera" : "Cerrar"}</button>
        ${stopped ? html`<button type="button" class="btn primary" data-act="again">Reintentar</button>`
          : html`<button type="button" class="btn primary" data-act="go" ${waiting || !sel.size ? "disabled" : ""}>Descargar</button>`}`);
      for (const input of body.querySelectorAll("[data-pick]")) {
        const files = picked(input.dataset.pick);
        const on = files.filter((f) => sel.has(f.index)).length;
        input.checked = on > 0 && on === files.length;
        input.indeterminate = on > 0 && on < files.length;
      }
    }
    function picked(key) {
      const id2 = key.slice(2);
      if (key[0] === "f") return [{ index: Number(id2) }];
      return id2 ? dirsOf(tree).find((d) => d.path === id2).all : tree.all;
    }
    async function load() {
      clearTimeout(timer);
      try {
        const data = await api(`${API}/${id}`);
        if (!dlg.isConnected) return;
        job = data;
        if (job.files && !["queued", "metadata"].includes(job.status)) {
          tree = buildTree(job.files);
          sel = new Set(job.files.filter((f) => f.selected).map((f) => f.index));
          dir = job.output_dir;
          job.limitsText = limitsText(job);
          limits.innerHTML = String(limitFields(job));
          watchLimits(limits);
          // A short list opens whole; a long one starts folded.
          if (job.files.length <= 60) dirsOf(tree).forEach((d) => open.add(d.path));
        }
        draw();
        if (tree || ["error", "cancelled"].includes(job.status)) return;
      } catch (err) {
        if (!err.offline) { toast(err.message, "error"); dlg.close(); return; }
      }
      if (dlg.isConnected) timer = setTimeout(load, 1000);
    }
    body.addEventListener("change", (e) => {
      if (!e.target.dataset.pick) return;
      for (const f of picked(e.target.dataset.pick)) if (e.target.checked) sel.add(f.index); else sel.delete(f.index);
      draw();
    });
    limits.addEventListener("input", () => { try { job.limitsText = limitsText(readLimits(limits)); error = ""; } catch { return; } draw(); });
    onAct(dlg, {
      fold(btn) { if (!open.delete(btn.dataset.dir)) open.add(btn.dataset.dir); draw(); },
      limits() { limits.hidden = !limits.hidden; draw(); },
      async folder() {
        const rel = await pickFolder("Guardar en", relPath(dir) ?? "", "Guardar aquí");
        if (rel == null) return;
        dir = rootPath(rel);
        error = "";
        draw();
        await attempt(async () => { job.free = (await api(`${API}/${id}?dir=${encodeURIComponent(dir)}`)).free; });
        draw();
      },
      async go(btn) {
        btn.disabled = true;
        try {
          await post(`${API}/${id}/start`, { files: [...sel], output_dir: dir, limits: readLimits(limits) });
          toast("Torrent agregado");
          dlg.close();
        } catch (err) { error = err.message; draw(); btn.disabled = false; }
      },
      async again() { if (await attempt(() => post(`${API}/${id}/retry`))) load(); },
      async discard() { if (await attempt(() => del(`${API}/${id}`, { discard: true }))) dlg.close(); },
    });
    dlg.addEventListener("close", () => { clearTimeout(timer); refreshNow(); resolve(); });
    draw();
    load();
  });
}

let turn = Promise.resolve();
// Several torrents added together are reviewed one after the other.
export function reviewTorrents(ids) {
  for (const id of ids) turn = turn.then(() => chooseFiles(id));
  return turn;
}

// ── Details ──────────────────────────────────────────────────────────

const TABS = [["files", "Archivos"], ["peers", "Peers"], ["info", "Información"]];

export function torrentDetails(id) {
  const dlg = openDialog("Detalles del torrent", html`<div data-body></div>`, { wide: true });
  const body = dlg.querySelector("[data-body]");
  body.className = "torrent-add";
  const open = new Set();
  let tab = "files";
  let job = null;
  let tree = null;
  let timer;

  const fact = (label, value) => (value ? html`<div><dt>${label}</dt><dd>${value}</dd></div>` : "");
  const ratio = () => (job.bytes_done ? (job.uploaded / job.bytes_done).toFixed(2) : "0.00");

  function peers() {
    if (!["running", "seeding"].includes(job.status)) return html`<p class="empty">Los peers se ven mientras se descarga o se comparte.</p>`;
    if (!job.live_peers.length) return html`<p class="empty">Todavía no hay nadie conectado. Buscando…</p>`;
    return html`<div class="peer-wrap"><table class="peers"><thead><tr><th>Dirección</th><th>Programa</th><th>Tiene</th><th>Bajada</th><th>Subida</th></tr></thead>
      <tbody>${job.live_peers.map((p) => html`<tr data-key="${p.address}"><td>${p.address}</td><td>${p.client || "Desconocido"}</td>
        <td>${p.seed ? "Todo (seed)" : `${Math.floor(p.progress * 100)} %`}</td><td>${p.down_kb ? speed(p.down_kb) : ""}</td><td>${p.up_kb ? speed(p.up_kb) : ""}</td></tr>`)}</tbody></table></div>`;
  }
  function info() {
    return html`<dl class="info">
      ${fact("Carpeta", folderText(job.output_dir))}
      ${fact("Tamaño", `${bytes(job.total)}, ${job.file_count} de ${plural(job.all_files, "archivo", "archivos")}`)}
      ${fact("Límites", html`${limitsText(job)}`)}${fact("Tiempo compartido", eta(job.seeded_secs))}
      ${fact("Agregado", when(job.created_at))}${fact("Terminado", job.status === "done" ? when(job.finished_at) : "")}
      ${fact("Creado", job.created ? when(job.created) : "")}${fact("Comentario", job.comment)}
      ${fact("Tamaño de pieza", job.piece_size ? bytes(job.piece_size) : "")}${fact("Privado", job.private ? "Sí, solo usa sus trackers" : "")}
      ${fact("Hash", job.hash ? html`<code>${job.hash}</code> <button type="button" class="link" data-act="hash">Copiar</button>` : "")}
      ${fact("Trackers", job.trackers?.length ? html`${job.trackers.map((t) => html`<span class="wrap">${t}</span>`)}` : job.hash ? "Ninguno, busca pares por DHT" : "")}</dl>`;
  }
  function draw() {
    if (!job) return patch(body, html`<p class="muted">Cargando…</p>`);
    const live = ["running", "seeding"].includes(job.status);
    patch(body, html`<h3 class="wrap">${job.name || "Torrent"}</h3>
      <dl class="stats">
        ${fact("Descargado", `${pct(job.bytes_done, job.total || 1)} %, ${bytes(job.bytes_done)} de ${bytes(job.total)}`)}
        ${live ? html`${fact("Bajada", speed(job.speed_kb))}${fact("Subida", speed(job.up_kb))}
          ${fact("Seeds", String(job.seeds))}${fact("Peers", String(Math.max(0, job.peers - job.seeds)))}` : ""}
        ${fact("Subido", `${bytes(job.uploaded)} (ratio ${ratio()})`)}</dl>
      <div class="tabs" role="tablist">${TABS.map(([key, label]) => html`<button type="button" role="tab" class="tab" data-act="tab" data-tab="${key}" aria-selected="${key === tab ? "true" : "false"}">${label}</button>`)}</div>
      <div role="tabpanel" data-key="${tab}">${tab === "peers" ? peers() : tab === "info" ? info()
        : tree ? html`<ul class="tree">${treeRows(tree, open, null)}</ul>` : html`<p class="empty">Todavía no se conocen los archivos.</p>`}</div>`);
  }
  async function load() {
    try {
      const data = await api(`${API}/${id}`);
      if (!dlg.isConnected) return;
      const first = !tree;
      job = data;
      tree = job.files && buildTree(job.files);
      if (tree && first && job.files.length <= 60) dirsOf(tree).forEach((d) => open.add(d.path));
      draw();
      if (["done", "error", "cancelled", "held"].includes(job.status)) return;
    } catch (err) {
      if (!err.offline) { toast(err.message, "error"); dlg.close(); return; }
    }
    if (dlg.isConnected) timer = setTimeout(load, 1500);
  }
  onAct(dlg, {
    fold(btn) { if (!open.delete(btn.dataset.dir)) open.add(btn.dataset.dir); draw(); },
    tab(btn) { tab = btn.dataset.tab; draw(); },
    hash: () => copy(job.hash, "Hash copiado"),
  });
  dlg.addEventListener("close", () => clearTimeout(timer));
  draw();
  load();
}
