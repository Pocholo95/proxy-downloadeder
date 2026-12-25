// Subidas: send local or already-downloaded files to one or more sites.
import { api, attempt, bytes, confirmDialog, del, html, icon, onAct, patch, plural, post, toast } from "./core.js";
import { refreshNow, store, taskList } from "./tasks.js";

const root = document.getElementById("view-subidas");
root.innerHTML = String(html`
  <h1 class="offscreen">Subidas</h1>
  <form class="panel" id="upload-form">
    <div id="upload-source"></div>
    <input type="file" id="upload-input" multiple class="offscreen" tabindex="-1" aria-label="Archivos de este equipo">
    <fieldset><legend>Subir a</legend><div class="site-picks" id="upload-sites"></div></fieldset>
    <div id="upload-accounts"></div>
    <div class="composer-foot"><span class="form-error" id="upload-error" role="alert"></span>
      <button type="submit" class="btn primary" id="upload-go">Subir</button></div>
  </form>
  <div id="upload-tasks"></div>`);

const $ = (id) => document.getElementById(id);
const form = $("upload-form");
const input = $("upload-input");
const list = taskList($("upload-tasks"), () => store.uploads, "Aquí aparecen tus subidas, con el enlace para compartir cuando terminen.");

// Exactly one source at a time, so a previous pick can never be sent by mistake:
// {type: "device", files} | {type: "files", paths} | {type: "folder", paths: [one]}
let source = null;
let folderName = "";
let sites = [];
let loadError = "";
const chosen = new Set();
const folders = {}; // site -> [{id, name}]
const folderOf = {}; // site -> chosen folder id
const base = (p) => p.split("/").pop();

function setSource(next) {
  source = next;
  const n = source ? (source.files || source.paths).length : 0;
  folderName = source?.type === "folder" ? base(source.paths[0]) : `${n} archivos`;
  $("upload-error").textContent = "";
  const field = form.querySelector("[name=folder]");
  if (field) field.value = folderName;
  draw();
}
export function uploadThese(next) {
  setSource(next);
  location.hash = "#/subidas";
}
const grouped = () => source && (source.type === "folder" || (source.files || source.paths).length > 1);

function sourceBox() {
  if (!source) {
    return html`<button type="button" class="drop" data-key="drop" data-act="pick">${icon("up")}<b>Elegir archivos de este equipo</b>
      <span class="muted">o arrástralos aquí. Lo ya descargado se sube desde Archivos.</span></button>`;
  }
  const names = source.files ? source.files.map((f) => f.name) : source.paths.map(base);
  const size = source.files ? `, ${bytes(source.files.reduce((n, f) => n + f.size, 0))}` : "";
  const title = source.type === "folder" ? `Carpeta "${names[0]}"` : names.length === 1 ? names[0] : `${names.length} archivos`;
  return html`<div class="picked" data-key="picked"><div><b>${title}</b>${size}
      ${names.length > 1 ? html`<div class="muted wrap">${names.slice(0, 4).join(", ")}${names.length > 4 ? ` y ${names.length - 4} más` : ""}</div>` : ""}</div>
      <button type="button" class="btn small quiet" data-act="unpick">Cambiar</button></div>
    ${grouped() ? html`<label class="field" data-key="folder"><span>Nombre de la carpeta de destino, si se crea una nueva</span>
      <input type="text" name="folder" value="${folderName}"></label>` : ""}`;
}

function account(s) {
  const mine = folders[s.site];
  return html`<div class="account" data-key="${s.site}" data-site="${s.site}"><h3>${s.label}</h3>
    ${s.configured ? html`<div class="account-line"><span class="muted">Cuenta: ${s.account_label || "guardada"}</span>
        <button type="button" class="btn small quiet" data-act="forget">Quitar cuenta</button></div>
      ${s.has_folders ? html`<div class="grid2">
        <label class="field"><span>Carpeta de destino</span><select data-folder data-ctl="${folderOf[s.site] || ""}">
          ${!mine ? html`<option value="">Cargando…</option>` : html`<option value="">${grouped() ? "Crear una nueva" : "Raíz de la cuenta"}</option>
          ${mine.map((f) => html`<option value="${f.id}">${f.name}</option>`)}`}</select></label>
        <div class="field"><span>Crear carpeta</span><div class="inline"><input type="text" data-new aria-label="Nombre de la carpeta nueva">
          <button type="button" class="btn" data-act="new-folder">Crear</button></div></div></div>` : ""}`
    : html`<div class="field"><span>Token de la cuenta${s.account_optional ? " (opcional)" : ""}</span><div class="inline">
        <input type="password" data-token autocomplete="off" aria-label="Token de ${s.label}"><button type="button" class="btn" data-act="save-token">Guardar</button></div>
        <small class="muted">${s.account_optional ? "Sin token se sube como invitado y el enlace caduca si nadie lo usa. " : ""}Se guarda en tu servidor y no se vuelve a mostrar.</small></div>`}
  </div>`;
}

function draw() {
  patch($("upload-source"), sourceBox());
  patch($("upload-sites"), loadError ? html`<p class="bad-text">${loadError}</p>` : html`${sites.map((s) => html`
    <label class="pick-site" data-key="${s.site}"><input type="checkbox" value="${s.site}" data-ctl ${chosen.has(s.site) ? "checked" : ""}>
      <span>${s.label}</span>${s.needs_account && !s.configured ? html`<small class="muted">pide cuenta</small>` : ""}</label>`)}`);
  patch($("upload-accounts"), html`${sites.filter((s) => chosen.has(s.site) && (s.needs_account || s.account_optional)).map(account)}`);
}

async function loadSites() {
  try { sites = await api("/api/uploads/sites"); loadError = ""; } catch (err) { loadError = err.message; }
  draw();
  chosen.forEach(loadFolders);
}
async function loadFolders(site) {
  const s = sites.find((x) => x.site === site);
  if (!s?.configured || !s.has_folders || folders[site]) return;
  try { folders[site] = await api(`/api/uploads/folders/${site}`); } catch (err) {
    folders[site] = [];
    toast(`${s.label}: ${err.message}`, "error");
  }
  draw();
}

const siteOf = (btn) => btn.closest("[data-site]").dataset.site;
onAct(form, {
  pick: () => input.click(),
  unpick() { input.value = ""; setSource(null); },
  async "save-token"(btn) {
    const token = btn.closest(".account").querySelector("[data-token]").value.trim();
    if (!token) return;
    btn.disabled = true;
    if (await attempt(() => post(`/api/uploads/account/${siteOf(btn)}`, { token }))) await loadSites();
    btn.disabled = false;
  },
  async forget(btn) {
    const site = siteOf(btn);
    if (!(await confirmDialog("Quitar cuenta", "Se borra el token guardado en tu servidor. Lo que ya subiste no cambia.", "Quitar", true))) return;
    await attempt(() => del(`/api/uploads/account/${site}`));
    delete folders[site];
    delete folderOf[site];
    loadSites();
  },
  async "new-folder"(btn) {
    const site = siteOf(btn);
    const field = btn.closest(".account").querySelector("[data-new]");
    const name = field.value.trim();
    if (!name) return field.focus();
    await attempt(async () => {
      const made = await post(`/api/uploads/folders/${site}`, { name });
      folderOf[site] = made.id;
      delete folders[site];
      field.value = "";
      await loadFolders(site);
    });
  },
});
form.addEventListener("change", (e) => {
  const t = e.target;
  if (t === input) { if (input.files.length) setSource({ type: "device", files: [...input.files] }); return; }
  if (t.name === "folder") { folderName = t.value; return; }
  if (t.matches("[data-folder]")) { folderOf[siteOf(t)] = t.value; return; }
  if (t.type === "checkbox") {
    if (t.checked) chosen.add(t.value); else chosen.delete(t.value);
    draw();
    loadFolders(t.value);
  }
});
form.addEventListener("dragover", (e) => { e.preventDefault(); form.classList.add("dragging"); });
form.addEventListener("dragleave", (e) => { if (!form.contains(e.relatedTarget)) form.classList.remove("dragging"); });
form.addEventListener("drop", (e) => {
  e.preventDefault();
  form.classList.remove("dragging");
  if (e.dataTransfer.files.length) setSource({ type: "device", files: [...e.dataTransfer.files] });
});

function formData(fields) {
  const fd = new FormData();
  for (const [k, v] of fields) if (v != null) fd.append(k, v);
  return fd;
}
async function send(targets) {
  if (grouped()) {
    // One request makes one folder per site and groups every file in it.
    const name = form.querySelector("[name=folder]").value.trim() || folderName;
    const body = source.files
      ? formData([["sites", JSON.stringify(targets)], ["folder_name", name], ...source.files.map((f) => ["files", f])])
      : { sites: targets, folder_name: name, ...(source.type === "folder" ? { path: source.paths[0] } : { paths: source.paths }) };
    return (await post("/api/uploads/folder-jobs", body)).errors;
  }
  for (const t of targets) {
    await post("/api/uploads/jobs", source.files
      ? formData([["site", t.site], ["folder_id", t.folder_id], ["folder_name", t.folder_name], ["file", source.files[0]]])
      : { ...t, path: source.paths[0] });
  }
  return [];
}
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const error = $("upload-error");
  const picked = sites.filter((s) => chosen.has(s.site));
  const missing = picked.filter((s) => s.needs_account && !s.configured);
  error.textContent = !source ? "Elige qué quieres subir." : !picked.length ? "Marca al menos un sitio."
    : missing.length ? `Falta guardar la cuenta de ${missing.map((s) => s.label).join(", ")}.` : "";
  if (error.textContent) return;
  const targets = picked.map((s) => {
    const id = (s.has_folders && folderOf[s.site]) || null;
    return { site: s.site, folder_id: id, folder_name: id ? folders[s.site]?.find((f) => f.id === id)?.name ?? null : null };
  });
  const go = $("upload-go");
  go.disabled = true;
  go.textContent = source.files ? "Enviando al servidor…" : "Subir";
  try {
    const errors = await send(targets);
    input.value = "";
    setSource(null);
    if (errors?.length) error.textContent = errors.join(". ");
    else toast("Subida agregada");
  } catch (err) {
    error.textContent = err.message;
  }
  go.disabled = false;
  go.textContent = "Subir";
  refreshNow();
});

export default { title: "Subidas", show() { draw(); list.draw(); loadSites(); } };
