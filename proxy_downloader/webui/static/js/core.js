// Shared helpers: safe templating, DOM patching, API calls, dialogs, formats.
import { ownFullscreen, setupPlayer } from "./player.js";

// ── Templating ───────────────────────────────────────────────────────
// Everything interpolated into html`` is escaped. File names, video titles
// and error messages come from third-party sites, so nothing should reach
// innerHTML by any other path.

class Safe {
  constructor(s) { this.s = s; }
  toString() { return this.s; }
}
const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const render = (v) => {
  if (v == null || v === false || v === true) return "";
  if (v instanceof Safe) return v.s;
  if (Array.isArray(v)) return v.map(render).join("");
  return String(v).replace(/[&<>"']/g, (c) => ESC[c]);
};
export function html(parts, ...values) {
  return new Safe(parts.reduce((out, p, i) => out + p + (i < values.length ? render(values[i]) : ""), ""));
}

// Updates `el` to match `markup` touching only what changed, so polling
// never steals focus, hover, scroll or half-typed text. Siblings carrying
// data-key are matched by key; the rest by position.
export function patch(el, markup) {
  const tpl = document.createElement("template");
  tpl.innerHTML = String(markup);
  patchChildren(el, tpl.content);
}
const keyOf = (n) => (n.nodeType === 1 ? n.getAttribute("data-key") : null);
const sameNode = (a, b) => a.nodeType === b.nodeType && a.nodeName === b.nodeName && keyOf(a) === keyOf(b);
function patchChildren(from, to) {
  const keyed = new Map();
  for (const c of from.childNodes) if (keyOf(c)) keyed.set(keyOf(c), c);
  let cur = from.firstChild;
  for (const next of [...to.childNodes]) {
    let match = keyOf(next) ? keyed.get(keyOf(next)) : cur;
    if (match && !sameNode(match, next)) match = null;
    if (!match) {
      from.insertBefore(next, cur);
      continue;
    }
    if (match === cur) cur = cur.nextSibling;
    else from.insertBefore(match, cur);
    patchNode(match, next);
  }
  while (cur) {
    const gone = cur;
    cur = cur.nextSibling;
    gone.remove();
  }
}
function patchNode(a, b) {
  if (a.nodeType !== 1) {
    if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue;
    return;
  }
  for (const { name } of [...a.attributes]) if (!b.hasAttribute(name)) a.removeAttribute(name);
  for (const { name, value } of [...b.attributes]) if (a.getAttribute(name) !== value) a.setAttribute(name, value);
  patchChildren(a, b);
  // Controls whose value is driven by state; any other input keeps whatever
  // the user typed.
  if (b.hasAttribute("data-ctl") && a !== document.activeElement) {
    if (a.type === "checkbox") a.checked = b.hasAttribute("checked");
    else a.value = b.getAttribute("data-ctl");
  }
}

// ── API ──────────────────────────────────────────────────────────────

export async function api(url, { method = "GET", body } = {}) {
  const isForm = body instanceof FormData;
  let res;
  try {
    res = await fetch(url, {
      method,
      headers: body && !isForm ? { "Content-Type": "application/json" } : undefined,
      body: body && !isForm ? JSON.stringify(body) : body,
    });
  } catch {
    const err = new Error("No hay conexión con el servidor");
    err.offline = true;
    throw err;
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.error || `Error ${res.status}`);
    err.data = data;
    throw err;
  }
  return data;
}
export const post = (url, body = {}) => api(url, { method: "POST", body });
export const patchApi = (url, body) => api(url, { method: "PATCH", body });
export const del = (url, body) => api(url, { method: "DELETE", body });

// ── Formats ──────────────────────────────────────────────────────────

export function bytes(n) {
  if (!n) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const i = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
  const v = n / 1024 ** i;
  return `${v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}
export const speed = (kb) => `${bytes((kb || 0) * 1024)}/s`;
export function eta(secs) {
  if (!isFinite(secs) || secs <= 0) return "";
  if (secs < 60) return `${Math.ceil(secs)} s`;
  if (secs < 3600) return `${Math.round(secs / 60)} min`;
  const h = Math.floor(secs / 3600);
  const min = Math.floor((secs % 3600) / 60);
  return h > 48 ? `${Math.round(h / 24)} días` : min ? `${h} h ${min} min` : `${h} h`;
}
export const when = (ts) =>
  ts ? new Date(ts * 1000).toLocaleString("es", { dateStyle: "medium", timeStyle: "short" }) : "";
export function ago(ts) {
  const secs = Date.now() / 1000 - ts;
  if (secs < 60) return "hace un momento";
  return secs < 172800 ? `hace ${eta(secs)}` : `hace ${Math.floor(secs / 86400)} días`;
}
export const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
export const join = (dir, name) => (dir ? `${dir}/${name}` : name);

// Path of something on the server relative to the downloads folder, or null
// when it was saved elsewhere (Archivos can't show it).
const ROOT = document.body.dataset.outputDir.replaceAll("\\", "/").replace(/\/+$/, "");
export function relPath(abs) {
  const p = String(abs || "").replaceAll("\\", "/").replace(/\/+$/, "");
  if (p === ROOT) return "";
  return p.startsWith(`${ROOT}/`) ? p.slice(ROOT.length + 1) : null;
}
export const rootPath = (rel) => join(ROOT, rel).replace(/\/$/, "");
export const parentDir = (p) => String(p || "").replaceAll("\\", "/").split("/").slice(0, -1).join("/");
export const filesHref = (rel) => `#/archivos${rel ? `/${rel.split("/").map(encodeURIComponent).join("/")}` : ""}`;

// ── Icons ────────────────────────────────────────────────────────────

const PATHS = {
  down: "M12 4v12M7 11l5 5 5-5M5 20h14", up: "M12 20V8M7 13l5-5 5 5M5 4h14",
  folder: "M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z",
  eye: "M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12zM12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6",
  clock: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18M12 7v5l3 2",
  sliders: "M4 7h10M18 7h2M4 17h2M10 17h10M16 5v4M8 15v4",
  magnet: "M5 4v7a7 7 0 0 0 14 0V4h-5v7a2 2 0 0 1-4 0V4zM5 8h5M14 8h5",
  open: "M14 4h6v6M20 4l-9 9M18 14v6H4V6h6",
  dots: "M12 5h.01M12 12h.01M12 19h.01", grid: "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z", rows: "M4 6h16M4 12h16M4 18h16",
  sort: "M7 4v16M3 16l4 4 4-4M13 6h8M13 12h6M13 18h3", arrowup: "M12 20V5M6 11l6-6 6 6",
  info: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18M12 11v5M12 8h.01",
  x: "M6 6l12 12M18 6 6 18", retry: "M4 4v5h5M20 20v-5h-5M5.5 9a7 7 0 0 1 12.3-2.5M18.5 15a7 7 0 0 1-12.3 2.5",
  play: "M8 5v14l11-7z", trash: "M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13", log: "M14 3v5h5M6 3h8l5 5v13H6zM9 13h6M9 17h6",
  link: "M10 14a4 4 0 0 0 6 0l3-3a4 4 0 0 0-6-6l-1 1M14 10a4 4 0 0 0-6 0l-3 3a4 4 0 0 0 6 6l1-1",
  edit: "M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z", move: "M5 12h14M13 6l6 6-6 6",
  chevron: "M9 6l6 6-6 6", plus: "M12 5v14M5 12h14", bolt: "M13 2 4 14h7l-1 8 9-12h-7z",
  expand: "M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5", shrink: "M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5",
  copies: "M9 9h11v11H9zM5 15H4V4h11v1",
  file: "M14 3v5h5M6 3h8l5 5v13H6z", video: "M3 6h12v12H3zM15 10l6-3v10l-6-3",
  audio: "M9 18V5l11-2v13M9 18a3 3 0 1 1-6 0 3 3 0 0 1 6 0M20 16a3 3 0 1 1-6 0 3 3 0 0 1 6 0",
  image: "M3 5h18v14H3zM3 16l5-5 5 5 3-3 5 5M15.5 9.5h.01", check: "M5 12l5 5L20 7", pause: "M8 5v14M16 5v14",
};
export const icon = (name) =>
  html`<svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="${PATHS[name] || PATHS.file}"/></svg>`;
export const iconBtn = (act, name, label, extra = "") =>
  html`<button type="button" class="icon-btn" data-act="${act}" title="${label}" aria-label="${label}" ${extra}>${icon(name)}</button>`;

// ── Toasts and dialogs ───────────────────────────────────────────────

const toasts = document.getElementById("toasts");
export function toast(message, kind = "ok") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  toasts.append(el);
  setTimeout(() => el.remove(), kind === "error" ? 7000 : 3000);
}
// Runs an action and reports a failure; resolves to false if it failed.
export async function attempt(fn) {
  try {
    await fn();
    return true;
  } catch (err) {
    toast(err.message, "error");
    return false;
  }
}

export function openDialog(title, body, { wide = false } = {}) {
  const dlg = document.createElement("dialog");
  dlg.className = `dialog${wide ? " wide" : ""}`;
  dlg.setAttribute("aria-label", title);
  dlg.innerHTML = String(html`<form method="dialog">
    <header><h2>${title}</h2><button type="button" class="icon-btn" data-close aria-label="Cerrar">${icon("x")}</button></header>
    <div class="dialog-body">${body}</div></form>`);
  dlg.addEventListener("click", (e) => { if (e.target === dlg || e.target.closest("[data-close]")) dlg.close(); });
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  dlg.showModal();
  return dlg;
}
const foot = (ok, danger) => html`<footer>
  <button type="button" class="btn" data-close>Volver</button>
  <button type="submit" value="ok" class="btn ${danger ? "danger" : "primary"}">${ok}</button></footer>`;

export function confirmDialog(title, text, ok, danger = false) {
  return new Promise((resolve) => {
    const dlg = openDialog(title, html`<p>${text}</p>${foot(ok, danger)}`);
    dlg.querySelector("[type=submit]").focus();
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok"));
  });
}
export function promptDialog(title, label, value, ok) {
  return new Promise((resolve) => {
    const dlg = openDialog(title, html`<label class="field"><span>${label}</span>
      <input type="text" name="v" value="${value}" required></label>${foot(ok)}`);
    const input = dlg.querySelector("input");
    input.focus();
    // Select the name but not the extension, like a file manager does.
    const dot = value.lastIndexOf(".");
    input.setSelectionRange(0, dot > 0 && !value.includes("/") ? dot : value.length);
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok" ? input.value.trim() : null));
  });
}

// `list` ([{path, kind}]) lets the arrows walk through the other files.
export function previewDialog(path, kind, list = []) {
  let at = list.findIndex((f) => f.path === path);
  const dlg = openDialog(path.split("/").pop(), html`<div class="preview"></div>
    ${list.length > 1 ? html`<footer class="preview-nav"><button type="button" class="btn small" data-act="prev">Anterior</button>
      <span class="muted"></span><button type="button" class="btn small" data-act="next">Siguiente</button></footer>` : ""}`, { wide: true });
  const show = (f) => {
    const src = `/api/files/preview?path=${encodeURIComponent(f.path)}`;
    dlg.querySelector("h2").textContent = f.path.split("/").pop();
    // Replaced, not patched: a player has to start over with the new file.
    dlg.querySelector(".preview").innerHTML = String(f.kind === "video" ? html`<video src="${src}" controls autoplay ${ownFullscreen ? "controlslist=nofullscreen" : ""}></video>
      ${ownFullscreen ? iconBtn("full", "expand", "Pantalla completa") : ""}`
      : f.kind === "audio" ? html`<audio src="${src}" controls autoplay></audio>` : html`<img src="${src}" alt="">`);
    if (list.length > 1) dlg.querySelector(".preview-nav span").textContent = `${at + 1} de ${list.length}`;
  };
  const step = (n) => { at = (at + n + list.length) % list.length; show(list[at]); };
  if (list.length > 1) {
    onAct(dlg, { prev: () => step(-1), next: () => step(1) });
    dlg.addEventListener("keydown", (e) => {
      if (e.target.matches("video, audio")) return; // there the arrows seek
      if (e.key === "ArrowRight") step(1);
      if (e.key === "ArrowLeft") step(-1);
    });
  }
  setupPlayer(dlg, dlg.querySelector(".preview"));
  show({ path, kind });
}

// A context menu at (x, y). `items`: [label, hint, fn, tone], null for a
// separator; anything falsy is skipped.
let closeMenu = null;
export function openMenu(x, y, items) {
  closeMenu?.();
  const back = document.activeElement;
  const list = items.filter((it) => it || it === null);
  const el = document.createElement("div");
  el.className = "menu";
  el.setAttribute("role", "menu");
  el.innerHTML = String(html`${list.map((it, i) => (it === null
    ? (i && i < list.length - 1 && list[i - 1] !== null ? html`<hr>` : "")
    : html`<button type="button" role="menuitem" class="${it[3] || ""}" data-i="${i}"><span>${it[0]}</span><span class="muted">${it[1]}</span></button>`))}`);
  document.body.append(el);
  el.style.left = `${Math.max(8, Math.min(x, innerWidth - el.offsetWidth - 8))}px`;
  el.style.top = `${Math.max(8, Math.min(y, innerHeight - el.offsetHeight - 8))}px`;
  const outside = (e) => { if (!el.contains(e.target)) closeMenu(); };
  const quit = () => closeMenu();
  closeMenu = () => {
    closeMenu = null;
    el.remove();
    document.removeEventListener("pointerdown", outside, true);
    for (const ev of ["scroll", "resize", "hashchange"]) removeEventListener(ev, quit, true);
    if (back?.isConnected) back.focus({ preventScroll: true });
  };
  document.addEventListener("pointerdown", outside, true);
  for (const ev of ["scroll", "resize", "hashchange"]) addEventListener(ev, quit, true);
  el.addEventListener("contextmenu", (e) => e.preventDefault());
  el.addEventListener("click", (e) => {
    const btn = e.target.closest("button");
    if (!btn) return;
    closeMenu();
    list[btn.dataset.i][2]();
  });
  el.addEventListener("keydown", (e) => {
    const all = [...el.querySelectorAll("button")];
    const n = all.indexOf(document.activeElement);
    const to = { ArrowDown: (n + 1) % all.length, ArrowUp: (n - 1 + all.length) % all.length, Home: 0, End: all.length - 1 }[e.key];
    if (to !== undefined) { e.preventDefault(); all[to].focus(); }
    if (e.key === "Escape" || e.key === "Tab") { e.preventDefault(); e.stopPropagation(); closeMenu(); }
  });
  el.querySelector("button")?.focus({ preventScroll: true });
}

export function crumbs(p, link) {
  const parts = p ? p.split("/") : [];
  return html`${link("", "Descargas")}${parts.map((part, i) => html`<span aria-hidden="true">/</span>${link(parts.slice(0, i + 1).join("/"), part)}`)}`;
}
// Browses the downloads folder. Resolves to the chosen relative path, or null.
export function pickFolder(title, start, ok, hide = []) {
  return new Promise((resolve) => {
    let at = "";
    const dlg = openDialog(title, html`<nav class="crumbs" aria-label="Ruta"></nav><div class="picker"></div>
      <footer><button type="button" class="btn quiet" data-act="mkdir">${icon("plus")}Nueva carpeta</button><span class="grow"></span>
        <button type="button" class="btn" data-close>Volver</button><button type="submit" value="ok" class="btn primary">${ok}</button></footer>`);
    const go = (to) => attempt(async () => {
      const data = await api(`/api/files?folders=1&path=${encodeURIComponent(to)}`);
      at = to;
      const dirs = data.filter((d) => !hide.includes(join(at, d.name)));
      patch(dlg.querySelector(".crumbs"), crumbs(at, (p, label) => html`<button type="button" class="link" data-act="go" data-to="${p}">${label}</button>`));
      patch(dlg.querySelector(".picker"), dirs.length
        ? html`${dirs.map((d) => html`<button type="button" class="pick" data-act="go" data-to="${join(at, d.name)}">${icon("folder")}<span>${d.name}</span></button>`)}`
        : html`<p class="muted">No hay subcarpetas aquí.</p>`);
    });
    onAct(dlg, {
      go: (btn) => go(btn.dataset.to),
      async mkdir() {
        const name = await promptDialog("Nueva carpeta", "Nombre", "", "Crear");
        if (name) await attempt(async () => go((await post("/api/files/mkdir", { path: at, name })).path));
      },
    });
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok" ? at : null));
    // The folder may not exist yet: it's created when something is saved in it.
    go(start).then((found) => { if (!found && start) go(""); });
  });
}

export async function copy(text, done = "Enlace copiado") {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // Plain http over the LAN has no clipboard API.
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.className = "offscreen";
    document.body.append(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    if (!ok) return toast("No se pudo copiar el enlace", "error");
  }
  toast(done);
}

// Opens a page of a site in another tab.
export const siteLink = (url, label, cls = "") => (/^https?:\/\//i.test(url || "")
  ? html`<a class="${cls}" href="${url}" target="_blank" rel="noopener noreferrer" title="${url}" ${cls ? html`aria-label="Abrir en el sitio"` : ""}>${label}</a>` : label && !cls ? html`<span>${label}</span>` : "");

// One click listener per view: data-act names the handler to run.
export function onAct(root, handlers) {
  root.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-act]");
    const fn = btn && root.contains(btn) && handlers[btn.dataset.act];
    if (fn) fn(btn, e);
  });
}
