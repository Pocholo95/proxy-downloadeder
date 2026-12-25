// Archivos: browser for the downloads folder.
import {
  api, attempt, bytes, confirmDialog, del, filesHref, html, icon, iconBtn, join, onAct,
  openDialog, patch, plural, post, previewDialog, promptDialog, toast, when,
} from "./core.js";
import { uploadThese } from "./uploads.js";

const root = document.getElementById("view-archivos");
root.innerHTML = String(html`
  <div class="page-head"><nav class="crumbs" id="crumbs" aria-label="Ruta"></nav>
    <div class="acts"><input type="search" id="file-search" placeholder="Filtrar esta carpeta" aria-label="Filtrar esta carpeta">
      <button type="button" class="btn" data-act="mkdir">${icon("plus")}Nueva carpeta</button></div></div>
  <div id="file-list"></div>
  <div class="selection" id="selection" hidden></div>`);

const listEl = document.getElementById("file-list");
const search = document.getElementById("file-search");
const selected = new Set();
let path = "";
let entries = [];
let state = "loading";
const base = (p) => p.split("/").pop();

function crumbs(p, link) {
  const parts = p ? p.split("/") : [];
  return html`${link("", "Descargas")}${parts.map((part, i) => html`<span aria-hidden="true">/</span>${link(parts.slice(0, i + 1).join("/"), part)}`)}`;
}
const visible = () => entries.filter((e) => e.name.toLowerCase().includes(search.value.trim().toLowerCase()));

function row(e) {
  const p = join(path, e.name);
  const inner = html`${icon(e.is_dir ? "folder" : e.kind || "file")}<span>${e.name}</span>`;
  const name = e.is_dir ? html`<a class="file-name" href="${filesHref(p)}">${inner}</a>`
    : e.kind && !e.partial ? html`<button type="button" class="file-name" data-act="preview" data-kind="${e.kind}">${inner}</button>`
    : html`<span class="file-name">${inner}</span>`;
  return html`<li class="file" data-key="${p}" data-path="${p}" ${e.is_dir ? html`data-dir="1"` : ""}>
    <input type="checkbox" data-ctl ${selected.has(p) ? "checked" : ""} aria-label="Seleccionar ${e.name}" ${e.partial ? "disabled" : ""}>
    ${name}
    <span class="muted file-size">${e.partial ? "Incompleto, " : ""}${e.is_dir ? "Carpeta" : bytes(e.size)}</span>
    <span class="muted file-date">${when(e.mtime)}</span>
    <div class="acts">
      ${e.optimizable ? iconBtn("optimize", "bolt", "Optimizar para verlo mientras carga") : ""}
      ${e.partial ? "" : iconBtn("upload", "up", "Subir a un sitio")}
      ${iconBtn("download", "down", e.is_dir ? "Guardar en este equipo (.zip)" : "Guardar en este equipo")}
      ${e.partial ? "" : html`${iconBtn("move", "move", "Mover")}${iconBtn("rename", "edit", "Renombrar")}`}
      ${iconBtn("delete", "trash", "Borrar")}
    </div></li>`;
}

function draw() {
  patch(document.getElementById("crumbs"), crumbs(path, (p, label) => html`<a href="${filesHref(p)}">${label}</a>`));
  const rows = visible();
  patch(listEl, state === "loading" ? html`<p class="muted">Cargando…</p>`
    : state === "missing" ? html`<p class="empty">Esta carpeta ya no existe. <a href="#/archivos">Volver a Descargas</a></p>`
    : !entries.length ? html`<p class="empty">Esta carpeta está vacía.</p>`
    : !rows.length ? html`<p class="empty">Nada coincide con el filtro.</p>`
    : html`<ul class="files">${rows.map(row)}</ul>`);
  const bar = document.getElementById("selection");
  bar.hidden = !selected.size;
  const dirs = entries.some((e) => e.is_dir && selected.has(join(path, e.name)));
  patch(bar, html`<b>${plural(selected.size, "seleccionado", "seleccionados")}</b>
    <button type="button" class="btn small quiet" data-act="select-all">Seleccionar todo</button>
    <span class="grow"></span>
    ${dirs ? "" : html`<button type="button" class="btn small" data-act="upload-many">Subir</button>
      <button type="button" class="btn small" data-act="rename-many">Renombrar</button>`}
    <button type="button" class="btn small" data-act="download-many">Guardar</button>
    <button type="button" class="btn small" data-act="move-many">Mover</button>
    <button type="button" class="btn small danger" data-act="delete-many">Borrar</button>
    ${iconBtn("clear", "x", "Quitar selección")}`);
}

let asked = 0;
async function load() {
  const ticket = ++asked;
  const wanted = path;
  try {
    const data = await api(`/api/files?path=${encodeURIComponent(wanted)}`);
    if (ticket !== asked) return; // the user has already moved on
    entries = data.entries;
    state = "ok";
  } catch (err) {
    if (ticket !== asked) return;
    entries = [];
    state = "missing";
    if (err.offline) toast(err.message, "error");
  }
  const alive = new Set(entries.map((e) => join(path, e.name)));
  for (const p of selected) if (!alive.has(p)) selected.delete(p);
  draw();
}

function save(p) {
  const a = document.createElement("a");
  a.href = `/api/files/download?path=${encodeURIComponent(p)}`;
  a.download = "";
  document.body.append(a);
  a.click();
  a.remove();
}

// Runs fn on every path, reports the failures together and reloads.
async function each(paths, fn, doneText) {
  const errors = [];
  for (const [i, p] of paths.entries()) {
    try { await fn(p, i); } catch (err) { errors.push(`${base(p)}: ${err.message}`); }
  }
  if (errors.length) toast(errors.slice(0, 3).join(". ") + (errors.length > 3 ? ` (y ${errors.length - 3} más)` : ""), "error");
  else if (doneText) toast(doneText);
  selected.clear();
  load();
}

async function removePaths(paths) {
  const what = paths.length === 1 ? `"${base(paths[0])}"` : plural(paths.length, "elemento", "elementos");
  if (await confirmDialog("Borrar del disco", `Se va a borrar ${what} para siempre. No se puede deshacer.`, "Borrar", true)) {
    await each(paths, (p) => del("/api/files", { path: p }), "Borrado");
  }
}

function movePaths(paths) {
  let dest = path;
  const dlg = openDialog(paths.length === 1 ? `Mover "${base(paths[0])}"` : `Mover ${plural(paths.length, "elemento", "elementos")}`,
    html`<nav class="crumbs"></nav><div class="picker"></div>
      <footer><button type="button" class="btn" data-close>Volver</button><button type="submit" value="ok" class="btn primary">Mover aquí</button></footer>`);
  const go = async (to) => {
    await attempt(async () => {
      const data = await api(`/api/files?path=${encodeURIComponent(to)}`);
      dest = to;
      const dirs = data.entries.filter((e) => e.is_dir && !paths.includes(join(dest, e.name)));
      patch(dlg.querySelector(".crumbs"), crumbs(dest, (p, label) => html`<button type="button" class="link" data-act="go" data-to="${p}">${label}</button>`));
      patch(dlg.querySelector(".picker"), dirs.length
        ? html`${dirs.map((d) => html`<button type="button" class="pick" data-act="go" data-to="${join(dest, d.name)}">${icon("folder")}<span>${d.name}</span></button>`)}`
        : html`<p class="muted">No hay subcarpetas aquí.</p>`);
    });
  };
  onAct(dlg, { go: (btn) => go(btn.dataset.to) });
  dlg.addEventListener("close", () => {
    if (dlg.returnValue === "ok") each(paths, (p) => post("/api/files/move", { path: p, dest }), "Movido");
  });
  go(path);
}

export function newName(name, index, o) {
  const dot = name.lastIndexOf(".");
  let stem = dot > 0 ? name.slice(0, dot) : name;
  const ext = dot > 0 ? name.slice(dot) : "";
  if (o.find) stem = stem.split(o.find).join(o.replace);
  const n = o.counter ? String(o.start + index).padStart(o.digits, "0") : "";
  const lead = n && o.position === "start" ? n + o.separator : "";
  const tail = n && o.position === "end" ? o.separator + n : "";
  return `${lead}${o.prefix}${stem}${o.suffix}${tail}${ext}`;
}
function renameMany(paths) {
  const dlg = openDialog(`Renombrar ${plural(paths.length, "archivo", "archivos")}`, html`
    <div class="grid2">
      <label class="field"><span>Buscar</span><input name="find"></label>
      <label class="field"><span>Reemplazar por</span><input name="replace"></label>
      <label class="field"><span>Agregar al inicio</span><input name="prefix"></label>
      <label class="field"><span>Agregar al final</span><input name="suffix"></label></div>
    <label class="check"><input type="checkbox" name="counter"> Numerar</label>
    <div class="grid2" data-counter hidden>
      <label class="field"><span>Posición</span><select name="position"><option value="end">Al final</option><option value="start">Al inicio</option></select></label>
      <label class="field"><span>Empezar en</span><input type="number" name="start" value="1"></label>
      <label class="field"><span>Dígitos</span><input type="number" name="digits" value="2" min="1" max="8"></label>
      <label class="field"><span>Separador</span><input name="separator" value="_"></label></div>
    <h3>Vista previa</h3><ul class="rename-preview"></ul>
    <footer><button type="button" class="btn" data-close>Volver</button><button type="submit" value="ok" class="btn primary">Renombrar</button></footer>`, { wide: true });
  const f = dlg.querySelector("form").elements;
  const names = () => {
    const o = Object.fromEntries(["find", "replace", "prefix", "suffix", "position", "separator"].map((k) => [k, f[k].value]));
    Object.assign(o, { counter: f.counter.checked, start: parseInt(f.start.value, 10) || 0, digits: Math.max(1, parseInt(f.digits.value, 10) || 1) });
    return paths.map((p, i) => newName(base(p), i, o));
  };
  const preview = () => {
    dlg.querySelector("[data-counter]").hidden = !f.counter.checked;
    patch(dlg.querySelector(".rename-preview"), html`${names().map((n, i) => html`<li><span class="muted">${base(paths[i])}</span><span>${n}</span></li>`)}`);
  };
  dlg.addEventListener("input", preview);
  preview();
  dlg.addEventListener("close", () => {
    if (dlg.returnValue !== "ok") return;
    const list = names();
    each(paths, (p, i) => list[i] !== base(p) && post("/api/files/rename", { path: p, new_name: list[i] }), "Renombrado");
  });
}

const pathOf = (btn) => btn.closest("[data-path]").dataset.path;
const isDir = (btn) => !!btn.closest("[data-path]").dataset.dir;
onAct(root, {
  preview: (btn) => previewDialog(pathOf(btn), btn.dataset.kind),
  download: (btn) => save(pathOf(btn)),
  upload: (btn) => uploadThese({ type: isDir(btn) ? "folder" : "files", paths: [pathOf(btn)] }),
  move: (btn) => movePaths([pathOf(btn)]),
  delete: (btn) => removePaths([pathOf(btn)]),
  async rename(btn) {
    const p = pathOf(btn);
    const name = await promptDialog("Renombrar", "Nombre nuevo", base(p), "Renombrar");
    if (name && name !== base(p)) each([p], () => post("/api/files/rename", { path: p, new_name: name }));
  },
  async optimize(btn) {
    btn.disabled = true;
    toast("Optimizando el video…");
    if (await attempt(() => post("/api/files/optimize", { path: pathOf(btn) }))) toast("Video optimizado");
    btn.disabled = false;
    load();
  },
  async mkdir() {
    const name = await promptDialog("Nueva carpeta", "Nombre", "", "Crear");
    if (name && await attempt(() => post("/api/files/mkdir", { path, name }))) load();
  },
  clear() { selected.clear(); draw(); },
  "select-all"() { visible().forEach((e) => !e.partial && selected.add(join(path, e.name))); draw(); },
  "upload-many": () => uploadThese({ type: "files", paths: [...selected] }),
  "download-many": () => selected.forEach(save),
  "move-many": () => movePaths([...selected]),
  "rename-many": () => renameMany([...selected]),
  "delete-many": () => removePaths([...selected]),
});
listEl.addEventListener("change", (e) => {
  if (e.target.type !== "checkbox") return;
  const p = pathOf(e.target);
  if (e.target.checked) selected.add(p); else selected.delete(p);
  draw();
});
search.addEventListener("input", draw);

export default {
  title: "Archivos",
  show(p) {
    if (p !== path) { selected.clear(); search.value = ""; entries = []; state = "loading"; }
    path = p;
    draw();
    load();
  },
};
