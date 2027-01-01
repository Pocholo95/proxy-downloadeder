// Archivos: a file manager for the downloads folder.
import {
  api, attempt, bytes, confirmDialog, crumbs, del, filesHref, html, icon, iconBtn, join, onAct, openDialog, openMenu,
  parentDir, patch, pickFolder, plural, post, previewDialog, promptDialog, toast, when,
} from "./core.js";
import { openDuplicates } from "./duplicates.js";
import { refreshNow, store } from "./tasks.js";
import { uploadThese } from "./uploads.js";

const root = document.getElementById("view-archivos");
root.innerHTML = String(html`
  <div class="fx">
    <nav class="fx-side" id="fx-side" aria-label="Carpetas"></nav>
    <div class="fx-main">
      <div class="fx-bar" id="fx-bar"></div>
      <div class="fx-tools">
        <input type="search" id="file-search" placeholder="Buscar aquí y en subcarpetas" aria-label="Buscar aquí y en subcarpetas">
        <div class="acts" id="fx-tools"></div></div>
      <div id="file-list" class="fx-list"></div>
      <div class="fx-status muted" id="fx-status" role="status"></div>
      <div class="selection" id="selection" hidden></div>
    </div></div>`);

const $ = (id) => document.getElementById(id);
const listEl = $("file-list");
const search = $("file-search");
const PAGE = 400;

const selected = new Set(); // paths
let cut = new Set(); // paths waiting to be pasted
let path = "";
let entries = [];
let found = null; // search results, or null when not searching
let truncated = false;
let free = null;
let state = "loading";
let limit = PAGE;
let cursor = null; // the item the keyboard is on
let anchor = null; // where a Shift selection starts
let view = localStorage.getItem("files-view") || "list";
let sort = { key: "name", desc: false };
try { sort = { ...sort, ...JSON.parse(localStorage.getItem("files-sort")) }; } catch { /* keep the default */ }

const base = (p) => p.split("/").pop();
const pathOf = (e) => e.rel ?? join(path, e.name);
const SORTS = { name: "Nombre", size: "Tamaño", kind: "Tipo", mtime: "Fecha" };
const KIND = { video: "Video", audio: "Audio", image: "Imagen" };
const kindText = (e) => (e.is_dir ? "Carpeta" : e.partial ? "Incompleto" : KIND[e.kind] || (e.name.includes(".") ? e.name.split(".").pop().toUpperCase() : "Archivo"));

function visible() {
  const names = (a, b) => a.name.localeCompare(b.name, "es", { numeric: true, sensitivity: "base" });
  const by = {
    name: names, size: (a, b) => (a.size ?? a.items ?? 0) - (b.size ?? b.items ?? 0),
    kind: (a, b) => kindText(a).localeCompare(kindText(b), "es"), mtime: (a, b) => a.mtime - b.mtime,
  }[sort.key] || names;
  return [...(found || entries)].sort((a, b) => b.is_dir - a.is_dir || (sort.desc ? -1 : 1) * by(a, b) || names(a, b));
}
const entryAt = (p) => (found || entries).find((e) => pathOf(e) === p);
const chosen = () => visible().filter((e) => selected.has(pathOf(e)));

// ── Thumbnails ───────────────────────────────────────────────────────
// Made on the server on demand, so they're asked for a few at a time and
// only for what is on screen.
const thumbs = new Map(); // url -> "ready" | "bad" | "wait"
const waiting = [];
let loading = 0;
const thumbUrl = (e) => `/api/files/thumb?path=${encodeURIComponent(pathOf(e))}&v=${Math.floor(e.mtime)}`;
const seenThumb = new IntersectionObserver((seen) => {
  for (const { target, isIntersecting } of seen) {
    const url = target.dataset.thumb;
    if (!isIntersecting || !url || thumbs.has(url)) continue;
    thumbs.set(url, "wait");
    waiting.push([url, target]);
  }
  nextThumb();
}, { rootMargin: "200px" });
function nextThumb() {
  while (loading < 3 && waiting.length) {
    const [url, el] = waiting.shift();
    // Scrolled or navigated away meanwhile: ask again if it comes back.
    if (!el.isConnected || el.dataset.thumb !== url) { thumbs.delete(url); continue; }
    loading += 1;
    const attemptLoad = (last) => {
      const img = new Image();
      const end = (result) => { thumbs.set(url, result); loading -= 1; drawSoon(); nextThumb(); };
      img.onload = () => end("ready");
      img.onerror = () => (last ? end("bad") : setTimeout(() => attemptLoad(true), 1500));
      img.src = url;
    };
    attemptLoad(false);
  }
}
let drawQueued = false;
function drawSoon() {
  if (drawQueued) return;
  drawQueued = true;
  setTimeout(() => { drawQueued = false; draw(); }, 60);
}

// ── Drawing ──────────────────────────────────────────────────────────

const iconOf = (e) => icon(e.is_dir ? "folder" : e.kind || "file");
function item(e, tabbable) {
  const p = pathOf(e);
  const on = selected.has(p);
  const attrs = html`data-key="${p}" data-path="${p}" ${e.is_dir ? html`data-drop="${p}"` : ""} role="option" aria-selected="${on ? "true" : "false"}"
    tabindex="${p === tabbable ? "0" : "-1"}" draggable="${e.partial ? "false" : "true"}"`;
  const check = html`<input type="checkbox" class="fx-check" data-ctl tabindex="-1" ${on ? "checked" : ""} ${e.partial ? "disabled" : ""} aria-label="Seleccionar ${e.name}">`;
  const more = html`<button type="button" class="icon-btn fx-more" data-act="menu" tabindex="-1" aria-label="Acciones de ${e.name}">${icon("dots")}</button>`;
  const cls = `${cut.has(p) ? "cut" : ""} ${e.partial ? "partial" : ""}`;
  const size = e.is_dir ? (e.items == null ? "" : plural(e.items, "elemento", "elementos")) : bytes(e.size);
  const where = found ? html`<span class="muted fx-where">${parentDir(p) ? parentDir(p).split("/").join(" / ") : "Descargas"}</span>` : "";
  if (view === "grid") {
    const url = ["video", "image"].includes(e.kind) && !e.partial ? thumbUrl(e) : null;
    return html`<li class="fx-tile ${cls}" ${attrs}>${check}${more}
      <div class="fx-thumb" ${url ? html`data-thumb="${url}"` : ""}>${url && thumbs.get(url) === "ready" ? html`<img src="${url}" alt="" draggable="false">` : iconOf(e)}
        ${e.kind === "video" ? html`<span class="fx-play">${icon("play")}</span>` : ""}</div>
      <span class="fx-name" title="${e.name}">${e.name}</span><span class="muted fx-meta">${e.partial ? "Incompleto, " : ""}${size}</span>${where}</li>`;
  }
  return html`<li class="fx-row ${cls}" ${attrs}>${check}
    <span class="fx-label">${iconOf(e)}<span class="fx-text"><span class="fx-name" title="${e.name}">${e.name}</span>${where}</span></span>
    <span class="muted fx-size">${size}</span><span class="muted fx-kind">${kindText(e)}</span><span class="muted fx-date">${when(e.mtime)}</span>${more}</li>`;
}

function draw() {
  const rows = visible();
  const shown = rows.slice(0, limit);
  const tabbable = shown.some((e) => pathOf(e) === cursor) ? cursor : shown[0] && pathOf(shown[0]);
  patch($("fx-bar"), html`
    <button type="button" class="icon-btn" data-act="up" title="Subir una carpeta" aria-label="Subir una carpeta" ${path ? html`data-drop="${parentDir(path)}"` : "disabled"}>${icon("arrowup")}</button>
    <div class="crumbs">${crumbs(path, (p, label) => html`<a href="${filesHref(p)}" data-drop="${p}">${label}</a>`)}</div>`);
  patch($("fx-tools"), html`
    ${cut.size ? html`<button type="button" class="btn small primary" data-act="paste">Pegar ${cut.size}</button>` : ""}
    <button type="button" class="btn small" data-act="mkdir">${icon("plus")}Nueva carpeta</button>
    <button type="button" class="btn small" data-act="duplicates">${icon("copies")}Buscar duplicados</button>
    <button type="button" class="btn small" data-act="partials">${icon("trash")}Eliminar incompletos</button>
    <button type="button" class="btn small" data-act="sort-menu">${icon("sort")}${SORTS[sort.key]}</button>
    <button type="button" class="icon-btn" data-act="view" title="${view === "grid" ? "Ver como lista" : "Ver como cuadrícula"}" aria-label="${view === "grid" ? "Ver como lista" : "Ver como cuadrícula"}">${icon(view === "grid" ? "rows" : "grid")}</button>
    ${iconBtn("refresh", "retry", "Actualizar")}`);

  const head = html`<div class="fx-head"><span></span>${["name", "size", "kind", "mtime"].map((k) => html`<button type="button" class="fx-sort fx-${{ name: "label", size: "size", kind: "kind", mtime: "date" }[k]}" data-act="sort" data-by="${k}">
    ${SORTS[k]}${sort.key === k ? html`<span aria-label="${sort.desc ? "descendente" : "ascendente"}">${sort.desc ? "↓" : "↑"}</span>` : ""}</button>`)}<span></span></div>`;
  patch(listEl, state === "loading" ? html`<p class="muted fx-note">Cargando…</p>`
    : state === "missing" ? html`<p class="empty">Esta carpeta ya no existe. <a href="#/archivos">Volver a Descargas</a></p>`
    : !rows.length ? html`<p class="empty">${found ? `No hay nada llamado "${search.value.trim()}" aquí ni en las subcarpetas.` : "Esta carpeta está vacía."}</p>`
    : html`${view === "list" ? head : ""}<ul class="${view === "grid" ? "fx-grid" : "fx-rows"}" role="listbox" aria-multiselectable="true" aria-label="Archivos">${shown.map((e) => item(e, tabbable))}</ul>
      ${rows.length > limit ? html`<button type="button" class="btn quiet more" data-act="more">Ver ${Math.min(PAGE, rows.length - limit)} más</button>` : ""}`);
  seenThumb.disconnect();
  listEl.querySelectorAll("[data-thumb]").forEach((el) => { if (!thumbs.has(el.dataset.thumb)) seenThumb.observe(el); });

  const pick = chosen();
  const size = (list) => bytes(list.reduce((n, e) => n + (e.size || 0), 0));
  $("fx-status").textContent = state !== "ok" ? "" : [
    found ? `${plural(rows.length, "resultado", "resultados")}${truncated ? " (hay más, sé más específico)" : ""}` : plural(rows.length, "elemento", "elementos"),
    rows.some((e) => !e.is_dir) ? size(rows) : null, free != null ? `${bytes(free)} libres` : null].filter(Boolean).join(", ");
  const bar = $("selection");
  bar.hidden = !pick.length;
  const dirs = pick.some((e) => e.is_dir);
  patch(bar, html`<b>${plural(pick.length, "seleccionado", "seleccionados")}${dirs || !pick.length ? "" : `, ${size(pick)}`}</b>
    <button type="button" class="btn small quiet" data-act="select-all">Seleccionar todo</button>
    <span class="grow"></span>
    ${dirs && pick.length > 1 ? "" : html`<button type="button" class="btn small" data-act="upload">Subir</button>`}
    ${dirs && pick.length > 1 ? "" : html`<button type="button" class="btn small" data-act="rename">Renombrar</button>`}
    <button type="button" class="btn small" data-act="download">Guardar</button>
    ${dirs || pick.some((e) => e.partial) ? "" : html`<button type="button" class="btn small" data-act="redownload">Descargar de nuevo</button>`}
    <button type="button" class="btn small" data-act="move">Mover</button>
    <button type="button" class="btn small danger" data-act="delete">Borrar</button>
    ${iconBtn("clear", "x", "Quitar selección")}`);
}

// ── Loading ──────────────────────────────────────────────────────────

let asked = 0;
async function load() {
  const ticket = ++asked;
  const query = search.value.trim();
  try {
    const data = await api(`/api/files?path=${encodeURIComponent(path)}${query ? `&q=${encodeURIComponent(query)}` : ""}`);
    if (ticket !== asked) return; // the user has already moved on
    if (query) { found = data.entries; truncated = data.truncated; } else { entries = data.entries; found = null; free = data.free; }
    state = "ok";
  } catch (err) {
    if (ticket !== asked) return;
    if (err.offline) { toast(err.message, "error"); return; }
    entries = [];
    found = null;
    state = "missing";
  }
  const alive = new Set((found || entries).map(pathOf));
  for (const p of selected) if (!alive.has(p)) selected.delete(p);
  draw();
}

// ── Folder tree ──────────────────────────────────────────────────────

const treeOpen = new Set([""]);
const treeKids = new Map(); // path -> [{name, more}]
async function loadTree() {
  for (let p = path; p; p = parentDir(p)) treeOpen.add(parentDir(p));
  await Promise.all([...treeOpen].map(async (p) => {
    try { treeKids.set(p, await api(`/api/files?folders=1&path=${encodeURIComponent(p)}`)); } catch { treeKids.delete(p); if (p) treeOpen.delete(p); }
  }));
  drawTree();
}
function drawTree() {
  const branch = (p, name, more, depth) => html`<li data-key="t:${p}"><div class="fx-branch ${p === path ? "here" : ""}" data-drop="${p}" style="padding-left:${depth * 14}px">
      ${more && p ? html`<button type="button" class="icon-btn expand" data-act="branch" data-to="${p}" aria-expanded="${treeOpen.has(p) ? "true" : "false"}" aria-label="Abrir ${name}">${icon("chevron")}</button>` : html`<span class="tree-gap"></span>`}
      <a href="${filesHref(p)}" ${p === path ? html`aria-current="true"` : ""} title="${name}" draggable="false">${icon("folder")}<span>${name}</span></a></div>
    ${treeOpen.has(p) && treeKids.get(p)?.length ? html`<ul>${treeKids.get(p).map((k) => branch(join(p, k.name), k.name, k.more, depth + 1))}</ul>` : ""}</li>`;
  patch($("fx-side"), html`<ul>${branch("", "Descargas", true, 0)}</ul>`);
}

// ── File operations ──────────────────────────────────────────────────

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
  await load();
  loadTree();
}

async function removePaths(paths) {
  const what = paths.length === 1 ? `"${base(paths[0])}"` : plural(paths.length, "elemento", "elementos");
  if (await confirmDialog("Borrar del disco", `Se va a borrar ${what} para siempre. No se puede deshacer.`, "Borrar", true)) {
    await each(paths, (p) => del("/api/files", { path: p }), "Borrado");
  }
}

// Leftovers of downloads that failed or were cancelled, here and below.
async function removePartials() {
  const where = path;
  await attempt(async () => {
    const { files, in_use: inUse } = await api(`/api/files/partials?path=${encodeURIComponent(where)}`);
    const kept = inUse ? ` ${inUse === 1 ? "Hay 1 que sigue" : `Hay ${inUse} que siguen`} en uso por tus descargas: no se ${inUse === 1 ? "toca" : "tocan"}.` : "";
    if (!files.length) return toast(`No hay incompletos para eliminar aquí ni en las subcarpetas.${kept}`);
    const total = files.reduce((n, f) => n + f.size, 0);
    const dlg = openDialog("Eliminar incompletos", html`
      <p>${files.length === 1 ? "Se va a borrar 1 archivo" : `Se van a borrar ${files.length} archivos`} (${bytes(total)}) de descargas que no terminaron, en ${where ? `"${base(where)}"` : "Descargas"} y sus subcarpetas. Si después reintentas alguna, empieza de cero.${kept}</p>
      <ul class="partials">${files.slice(0, 200).map((f) => html`<li><span>${where ? f.path.slice(where.length + 1) : f.path}</span><span class="muted">${bytes(f.size)}</span></li>`)}</ul>
      ${files.length > 200 ? html`<p class="muted">Y ${files.length - 200} más.</p>` : ""}
      <footer><button type="button" class="btn" data-close>Volver</button><button type="submit" value="ok" class="btn danger">Eliminar</button></footer>`);
    dlg.addEventListener("close", () => {
      if (dlg.returnValue !== "ok") return;
      attempt(async () => {
        const { deleted } = await del("/api/files/partials", { path: where, files: files.map((f) => f.path) });
        toast(`${plural(deleted, "incompleto eliminado", "incompletos eliminados")}`);
        load();
      });
    });
  });
}

async function movePaths(paths) {
  const title = paths.length === 1 ? `Mover "${base(paths[0])}"` : `Mover ${plural(paths.length, "elemento", "elementos")}`;
  const dest = await pickFolder(title, path, "Mover aquí", paths);
  if (dest != null) each(paths, (p) => post("/api/files/move", { path: p, dest }), "Movido");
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


async function moveInto(paths, dest) {
  const list = paths.filter((p) => p !== dest && parentDir(p) !== dest && !dest.startsWith(`${p}/`));
  if (list.length) await each(list, (p) => post("/api/files/move", { path: p, dest }), `${plural(list.length, "elemento movido", "elementos movidos")} a ${dest ? base(dest) : "Descargas"}`);
}
async function renameOne(p) {
  const name = await promptDialog("Renombrar", "Nombre nuevo", base(p), "Renombrar");
  if (!name || name === base(p)) return;
  cursor = join(parentDir(p), name);
  each([p], () => post("/api/files/rename", { path: p, new_name: name }));
}
async function optimize(p) {
  toast("Optimizando el video…");
  if (await attempt(() => post("/api/files/optimize", { path: p }))) toast("Video optimizado");
  load();
}
async function redownload(paths) {
  const what = paths.length === 1 ? `"${base(paths[0])}"` : plural(paths.length, "archivo", "archivos");
  if (!(await confirmDialog("Descargar de nuevo", `Vas a bajar ${what} otra vez de su enlace o, si ya no sirve, del archivo con el mismo nombre en su carpeta del sitio. Solo se reemplaza cuando la descarga termina bien.`, "Descargar"))) return;
  await attempt(async () => {
    const { unknown } = await post("/api/files/redownload", { paths });
    if (unknown.length) toast(`Agregado a Descargas, menos ${plural(unknown.length, "archivo", "archivos")} sin enlace conocido: ${unknown.slice(0, 3).join(", ")}${unknown.length > 3 ? "…" : ""}`, "error");
    else toast("Agregado a Descargas");
    selected.clear();
    draw();
    refreshNow();
  });
}
function open(e) {
  const p = pathOf(e);
  if (e.is_dir) location.hash = filesHref(p);
  else if (e.kind && !e.partial) {
    const media = visible().filter((x) => x.kind && !x.partial);
    previewDialog(p, e.kind, media.map((x) => ({ path: pathOf(x), kind: x.kind })));
  } else toast("Este tipo de archivo no se puede ver aquí. Guárdalo en tu equipo para abrirlo.");
}
const run = {
  open: (list) => open(list[0]),
  reveal: (list) => { location.hash = filesHref(parentDir(pathOf(list[0]))); },
  download: (list) => list.forEach((e) => save(pathOf(e))),
  upload: (list) => uploadThese({ type: list[0].is_dir ? "folder" : "files", paths: list.map(pathOf) }),
  redownload: (list) => redownload(list.map(pathOf)),
  optimize: (list) => optimize(pathOf(list[0])),
  cut: (list) => { cut = new Set(list.map(pathOf)); draw(); toast("Abre la carpeta de destino y pega"); },
  move: (list) => movePaths(list.map(pathOf)),
  rename: (list) => (list.length === 1 ? renameOne(pathOf(list[0])) : renameMany(list.map(pathOf))),
  delete: (list) => removePaths(list.map(pathOf)),
};
async function paste(dest = path) {
  const paths = [...cut];
  cut = new Set();
  await moveInto(paths, dest);
  draw();
}
async function mkdir() {
  const name = await promptDialog("Nueva carpeta", "Nombre", "", "Crear");
  if (!name || !(await attempt(async () => { cursor = (await post("/api/files/mkdir", { path, name })).path; }))) return;
  if (search.value) search.value = "";
  await load();
  loadTree();
}

// ── Menus ────────────────────────────────────────────────────────────

function itemMenu(x, y) {
  const list = chosen();
  if (!list.length) return;
  const one = list.length === 1 ? list[0] : null;
  const partial = list.some((e) => e.partial);
  const dirs = list.some((e) => e.is_dir);
  openMenu(x, y, [
    one && (one.is_dir || one.kind) && !partial && ["Abrir", "Enter", () => run.open(list)],
    one && found && ["Ver en su carpeta", "", () => run.reveal(list)],
    [one?.is_dir ? "Guardar en este equipo (.zip)" : "Guardar en este equipo", "", () => run.download(list)],
    !partial && (one || !dirs) && ["Subir a un sitio", "", () => run.upload(list)],
    !partial && !dirs && ["Descargar de nuevo", "", () => run.redownload(list)],
    one?.optimizable && ["Optimizar para verlo mientras carga", "", () => run.optimize(list)],
    null,
    !partial && ["Cortar", "Ctrl+X", () => run.cut(list)],
    one?.is_dir && cut.size && ["Pegar aquí dentro", "", () => paste(pathOf(one))],
    !partial && ["Mover a…", "", () => run.move(list)],
    !partial && (one || !dirs) && ["Renombrar", "F2", () => run.rename(list)],
    null,
    ["Borrar", "Supr", () => run.delete(list), "danger"],
  ]);
}
const folderMenu = (x, y) => openMenu(x, y, [
  ["Nueva carpeta", "", mkdir],
  cut.size && [`Pegar ${plural(cut.size, "elemento", "elementos")}`, "Ctrl+V", () => paste()],
  ["Seleccionar todo", "Ctrl+A", selectAll], null, ["Actualizar", "", () => { load(); loadTree(); }],
]);

// ── Selection, mouse and touch ───────────────────────────────────────

const itemEl = (target) => target.closest?.("#file-list [data-path]");
function selectAll() { visible().forEach((e) => !e.partial && selected.add(pathOf(e))); draw(); }
function selectOnly(p) { selected.clear(); selected.add(p); cursor = anchor = p; draw(); }
function toggle(p) { if (!selected.delete(p)) selected.add(p); cursor = anchor = p; draw(); }
function selectRange(to, keep) {
  const order = visible().map(pathOf);
  const [a, b] = [Math.max(0, order.indexOf(anchor)), order.indexOf(to)];
  if (!keep) selected.clear();
  order.slice(Math.min(a, b), Math.max(a, b) + 1).forEach((p) => selected.add(p));
  cursor = to;
  draw();
}
let touch = false;
root.addEventListener("pointerdown", (e) => { touch = e.pointerType !== "mouse"; }, true);

listEl.addEventListener("click", (e) => {
  if (e.target.closest("[data-act]")) return;
  const el = itemEl(e.target);
  if (!el) { if (selected.size && !touch) { selected.clear(); draw(); } return; }
  const p = el.dataset.path;
  if (e.target.classList.contains("fx-check")) toggle(p);
  else if (e.shiftKey) selectRange(p, e.ctrlKey || e.metaKey);
  else if (e.ctrlKey || e.metaKey) toggle(p);
  // A finger opens; once something is ticked, it keeps ticking.
  else if (touch) { if (selected.size) toggle(p); else open(entryAt(p)); }
  else selectOnly(p);
  if (!touch) el.focus({ preventScroll: true });
});
listEl.addEventListener("dblclick", (e) => {
  const el = itemEl(e.target);
  if (el && !touch && !e.target.closest("[data-act], .fx-check")) open(entryAt(el.dataset.path));
});
listEl.addEventListener("contextmenu", (e) => {
  if (state !== "ok") return;
  e.preventDefault();
  const el = itemEl(e.target);
  if (!el) return folderMenu(e.clientX, e.clientY);
  if (!selected.has(el.dataset.path)) selectOnly(el.dataset.path);
  itemMenu(e.clientX, e.clientY);
});

// ── Dragging ─────────────────────────────────────────────────────────

let dragged = null;
let over = null;
const mark = (el) => { over?.classList.remove("drop-here"); over = el; over?.classList.add("drop-here"); };
root.addEventListener("dragstart", (e) => {
  const el = itemEl(e.target);
  if (!el) return;
  if (!selected.has(el.dataset.path)) selectOnly(el.dataset.path);
  dragged = [...selected];
  e.dataTransfer.effectAllowed = "move";
  e.dataTransfer.setData("text/plain", dragged.map(base).join("\n"));
});
root.addEventListener("dragover", (e) => {
  if (!dragged) return;
  const el = e.target.closest("[data-drop]");
  const ok = el && !dragged.some((p) => p === el.dataset.drop || el.dataset.drop.startsWith(`${p}/`));
  if (ok) e.preventDefault();
  mark(ok ? el : null);
});
root.addEventListener("drop", (e) => {
  if (!dragged || !over) return;
  e.preventDefault();
  moveInto(dragged, over.dataset.drop);
});
root.addEventListener("dragend", () => { dragged = null; mark(null); });

// ── Keyboard ─────────────────────────────────────────────────────────

let typed = "";
let typedAt = 0;
function go(p, extend) {
  if (!p) return;
  if (extend) { anchor ??= cursor ?? p; selectRange(p); } else selectOnly(p);
  const el = listEl.querySelector(`[data-path="${CSS.escape(p)}"]`);
  el?.focus();
  el?.scrollIntoView({ block: "nearest" });
}
document.addEventListener("keydown", (e) => {
  if (root.hidden || state !== "ok" || document.querySelector("dialog[open], .menu") || e.altKey) return;
  if (e.target.closest("input:not([type=checkbox]), textarea, select")) {
    if (e.target === search && e.key === "Escape" && search.value) { search.value = ""; load(); }
    return;
  }
  const inList = listEl.contains(e.target) || e.target === document.body;
  const key = e.key;
  const list = chosen();
  const mod = e.ctrlKey || e.metaKey;
  const stop = () => e.preventDefault();
  if (mod) {
    const act = { a: selectAll, x: () => list.length && !list.some((x) => x.partial) && run.cut(list), v: () => cut.size && paste(), f: () => search.focus() }[key.toLowerCase()];
    if (act && !(key.toLowerCase() === "x" && !list.length)) { stop(); act(); }
    return;
  }
  if (key === "Escape") { typed = ""; if (selected.size || cut.size) { selected.clear(); cut = new Set(); draw(); } return; }
  if (key === "Backspace") { stop(); if (path) location.hash = filesHref(parentDir(path)); return; }
  if (!inList || e.target.closest("[data-act]")) return;
  if (key === "Enter") { if (list.length === 1) { stop(); open(list[0]); } return; }
  if (key === "F2") { stop(); if (list.length && !list.some((x) => x.partial || (x.is_dir && list.length > 1))) run.rename(list); return; }
  if (key === "Delete") { if (list.length) { stop(); run.delete(list); } return; }
  const order = visible().slice(0, limit).map(pathOf);
  const at = order.indexOf(cursor);
  const els = [...listEl.querySelectorAll("[data-path]")];
  const cols = view === "grid" ? Math.max(1, els.filter((x) => x.offsetTop === els[0].offsetTop).length) : 1;
  const step = { ArrowDown: cols, ArrowUp: -cols, ...(view === "grid" ? { ArrowRight: 1, ArrowLeft: -1 } : {}), PageDown: cols * 10, PageUp: -cols * 10 }[key];
  if (step) { stop(); go(order[at < 0 ? 0 : Math.max(0, Math.min(order.length - 1, at + step))], e.shiftKey); return; }
  if (key === "Home" || key === "End") { stop(); go(key === "Home" ? order[0] : order.at(-1), e.shiftKey); return; }
  if (key === " ") { if (cursor) { stop(); toggle(cursor); } return; }
  // Typing jumps to the first name that starts that way.
  if (key.length === 1) {
    typed = Date.now() - typedAt > 900 ? key : typed + key;
    typedAt = Date.now();
    go(order.find((p) => base(p).toLowerCase().startsWith(typed.toLowerCase())));
  }
});

// ── Buttons ──────────────────────────────────────────────────────────

const onSelection = (name) => () => { const list = chosen(); if (list.length) run[name](list); };
function sortBy(key, desc) {
  sort = { key, desc };
  localStorage.setItem("files-sort", JSON.stringify(sort));
  draw();
}
onAct(root, {
  up: () => { location.hash = filesHref(parentDir(path)); },
  branch(btn) { const p = btn.dataset.to; if (!treeOpen.delete(p)) { treeOpen.add(p); loadTree(); } drawTree(); },
  mkdir, paste: () => paste(),
  partials: removePartials,
  duplicates: () => openDuplicates(path, () => { load(); loadTree(); }),
  refresh: () => { load(); loadTree(); },
  view() { view = view === "grid" ? "list" : "grid"; localStorage.setItem("files-view", view); draw(); },
  sort: (btn) => sortBy(btn.dataset.by, sort.key === btn.dataset.by && !sort.desc),
  "sort-menu"(btn) {
    const r = btn.getBoundingClientRect();
    openMenu(r.left, r.bottom + 4, [
      ...Object.entries(SORTS).map(([k, label]) => [label, sort.key === k ? "✓" : "", () => sortBy(k, k === "mtime" || k === "size")]), null,
      ["Ascendente", sort.desc ? "" : "✓", () => sortBy(sort.key, false)], ["Descendente", sort.desc ? "✓" : "", () => sortBy(sort.key, true)]]);
  },
  menu(btn) {
    const p = itemEl(btn).dataset.path;
    if (!selected.has(p)) selectOnly(p);
    const r = btn.getBoundingClientRect();
    itemMenu(r.left, r.bottom + 2);
  },
  more: () => { limit += PAGE; draw(); },
  clear: () => { selected.clear(); draw(); },
  "select-all": selectAll,
  upload: onSelection("upload"), redownload: onSelection("redownload"), rename: onSelection("rename"), download: onSelection("download"), move: onSelection("move"), delete: onSelection("delete"),
});
let typing;
search.addEventListener("input", () => { clearTimeout(typing); typing = setTimeout(() => { limit = PAGE; load(); }, 250); });

let lastDone = null;
export default {
  title: "Archivos",
  show(p) {
    if (p !== path) {
      // Coming back up, the folder you were in is where the keyboard is.
      cursor = path.startsWith(p ? `${p}/` : "") && path ? join(p, path.slice(p ? p.length + 1 : 0).split("/")[0]) : null;
      anchor = cursor;
      selected.clear();
      search.value = "";
      found = null;
      entries = [];
      limit = PAGE;
      state = "loading";
    }
    path = p;
    draw();
    drawTree();
    load();
    loadTree();
  },
  // Something finished downloading: it may be in this folder.
  update() {
    const done = store.downloads.reduce((n, t) => n + (t.doneCount ?? (t.status === "done" ? 1 : 0)), 0);
    if (lastDone !== null && done !== lastDone && !dragged) { load(); loadTree(); }
    lastDone = done;
  },
};
