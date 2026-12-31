// The task list shared by Descargas and Subidas: turns the four job engines
// (sites, yt-dlp, browser extension, uploads) into one shape, polls them and
// draws them grouped by what the user can do about them.
import {
  api, attempt, bytes, confirmDialog, copy, del, eta, filesHref, html, icon, iconBtn, join,
  onAct, openDialog, parentDir, patch, plural, post, relPath, speed,
} from "./core.js";
import { editLimits, goalText, reviewTorrents, torrentDetails } from "./torrents.js";

const GROUP_OF = {
  undecided: "review",
  queued: "queued", held: "held", done: "done", seeding: "seeding",
  error: "review", done_with_errors: "review", cancelled: "review",
}; // anything else is in progress
const STATUS_TEXT = {
  queued: "En cola", resolving: "Buscando archivos", held: "En espera", fetching_proxies: "Buscando proxies",
  running: "Descargando", waiting: "Esperando turno", undecided: "Falta tu respuesta", connecting: "Conectando", optimizing: "Optimizando video", downloading: "Descargando", uploading: "Subiendo", metadata: "Buscando información", verifying: "Verificando lo descargado", stalled: "Esperando a alguien que lo comparta", seeding: "Compartiendo", cancelling: "Cancelando",
  done: "Listo", done_with_errors: "Terminó con fallos", error: "Falló", failed: "Falló",
  cancelled: "Cancelado", skipped: "Ya lo tenías", needs_confirm: "Falta el archivo",
};
const GROUPS = [
  ["active", "En curso"], ["seeding", "Compartiendo"], ["review", "Por revisar"], ["held", "En espera"], ["queued", "En cola"], ["done", "Terminadas"],
];
const PAGE = 25;

const sum = (list, key) => list.reduce((n, it) => n + (it[key] || 0), 0);
const oneLine = (s) => String(s || "").replace(/\s+/g, " ").trim();
const isFailed = (it) => it.status === "failed" || it.status === "cancelled";

// ── Normalizing ──────────────────────────────────────────────────────

const missingText = (n) => (!n ? null : n === 1
  ? "1 archivo de antes ya no está en su carpeta. Abre la lista para bajarlo de nuevo u omitirlo."
  : `${n} archivos de antes ya no están en su carpeta. Abre la lista para bajarlos de nuevo u omitirlos.`);

function fromSite(job) {
  const items = job.items || [];
  const one = items.length === 1 ? items[0] : null;
  const running = items.filter((it) => it.status === "running");
  // What it's really doing: "Descargando" with nothing moving looks stuck.
  const stateOf = (it) => (it.status === "running" && ["resolving", "retry", null].includes(it.phase) ? "connecting"
    : it.status === "done" && it.phase === "optimizing" ? "optimizing" : it.status);
  const states = items.map(stateOf);
  const doing = ["running", "connecting", "optimizing"].find((s) => states.includes(s)) || "waiting";
  const missing = items.length > 1 ? items.filter((it) => it.status === "needs_confirm").length : 0;
  const undecided = missing && job.status === "done_with_errors" && !items.some(isFailed) && !job.error;
  const tries = (it) => (stateOf(it) === "connecting" && it.attempt > 1 ? `Intento ${it.attempt}` : null);
  const lines = job.input.split("\n").map((l) => l.trim()).filter(Boolean);
  const label = lines.find((l) => /^folder\s*:/i.test(l));
  const links = lines.filter((l) => !l.startsWith("#") && !/^folder\s*:/i.test(l));
  const batchName = label?.replace(/^folder\s*:/i, "").trim() || plural(links.length, "enlace", "enlaces");
  const target = one?.path ? parentDir(one.path) : items[0]?.dest_dir || job.output_dir;
  const ended = !!GROUP_OF[job.status] && !["queued", "held"].includes(job.status);
  return {
    uid: `site:${job.id}`, id: job.id, api: "/api/jobs", engine: "site",
    name: one ? one.filename || one.hint_name || one.file_id : links.length > 1 ? batchName : links[0] || oneLine(job.input),
    sites: [...new Set(items.map((it) => it.site))],
    total: sum(items, "total"), done: sum(items, "bytes_done"), speed: sum(running, "speed_kb"),
    status: undecided ? "undecided" : job.status === "running" ? doing : job.status,
    msg: job.error || missingText(missing) || (one && (tries(one) || one.message)), created: job.created_at,
    count: items.length, doneCount: items.filter((it) => it.status === "done" || it.status === "skipped").length,
    canRetry: ended && job.status !== "done" && (items.some(isFailed) || !items.length || job.unresolved?.length > 0),
    canStart: job.status === "held", hasLog: true,
    confirmItem: one?.status === "needs_confirm" ? 0 : null,
    link: links.length === 1 && !items.some((it) => it.replace) ? links[0] : null, folder: relPath(target),
    children: items.length > 1 ? items.map((it, i) => ({
      key: String(i), name: it.filename || it.hint_name || it.file_id, total: it.total, done: it.bytes_done,
      speed: it.status === "running" ? it.speed_kb : 0, status: stateOf(it), msg: tries(it) || it.message,
      item: i, canRetry: isFailed(it) && !["cancelling", "held"].includes(job.status), confirm: it.status === "needs_confirm",
    })) : null,
  };
}

function fromVideo(job) {
  return {
    uid: `video:${job.id}`, id: job.id, api: "/api/ytdlp/jobs", engine: "video",
    name: job.title || job.filename || job.url, sites: ["video"],
    total: job.total, done: job.bytes_done, speed: job.status === "running" ? job.speed_kb : 0,
    status: job.status, msg: job.error, created: job.created_at,
    canRetry: ["error", "cancelled"].includes(job.status), hasLog: true,
    link: job.url, folder: relPath(job.output_dir),
  };
}

function fromTorrent(job) {
  const dir = relPath(job.output_dir);
  return {
    uid: `bt:${job.id}`, id: job.id, api: "/api/torrents/jobs", engine: "torrent",
    name: job.name || job.source, sites: ["torrent"],
    total: job.total, done: job.bytes_done, speed: job.speed_kb,
    status: job.verifying ? "verifying" : job.status === "running" && !job.speed_kb && !job.seeds ? "stalled" : job.status, msg: job.error, created: job.created_at,
    notes: [
      job.file_count < job.all_files ? `${job.file_count} de ${job.all_files} archivos` : job.multi ? plural(job.file_count, "archivo", "archivos") : null,
      ["running", "metadata", "seeding"].includes(job.status) && !job.verifying
        ? (job.peers ? `${plural(job.seeds, "seed", "seeds")}, ${plural(Math.max(0, job.peers - job.seeds), "peer", "peers")}` : job.status === "seeding" ? "Nadie conectado" : "Buscando peers") : null,
    ],
    extra: [
      ["running", "seeding"].includes(job.status) && job.up_kb ? `sube ${speed(job.up_kb)}` : null,
      job.uploaded ? `${bytes(job.uploaded)} subidos (ratio ${(job.uploaded / (job.bytes_done || 1)).toFixed(2)})` : null,
      job.status === "seeding" ? goalText(job) : null,
      job.status === "seeding" && job.seeded_secs >= 60 ? `lleva ${eta(job.seeded_secs)}` : null,
    ],
    up: job.up_kb, canLimit: job.status !== "cancelling" && (job.status !== "done" || job.file_count > 0),
    canChoose: job.all_files > 0 && ["held", "error", "cancelled"].includes(job.status)
      || job.status === "done" && job.file_count < job.all_files,
    canRetry: ["error", "cancelled"].includes(job.status), canStart: job.status === "held", hasLog: true,
    link: job.source, folder: dir != null && job.multi ? join(dir, job.name) : dir,
  };
}

function fromExtension(job) {
  const items = job.items || [];
  const one = items.length === 1 ? items[0] : null;
  return {
    uid: `ext:${job.id}`, id: job.id, api: "/api/extension/jobs", engine: "ext",
    name: one ? one.filename || one.url : job.page_url, sites: ["extensión"],
    total: sum(items, "total"), done: sum(items, "bytes_done"),
    speed: items.find((it) => ["running", "downloading"].includes(it.status))?.speed_kb || 0,
    status: job.status, msg: job.error || one?.message, created: job.created_at, hasLog: true,
    link: job.page_url, folder: relPath(job.output_dir),
    children: items.length > 1 ? items.map((it, i) => ({
      key: String(i), name: it.filename || it.url, total: it.total, done: it.bytes_done,
      speed: 0, status: it.status, msg: it.message,
    })) : null,
  };
}

// Uploads don't report a rate, so it's derived from two consecutive polls.
const lastSent = new Map();
function uploadRates(jobs) {
  const now = Date.now();
  const rates = new Map();
  for (const j of jobs) {
    if (j.status !== "uploading") { lastSent.delete(j.id); continue; }
    const prev = lastSent.get(j.id);
    if (prev && now > prev.t) rates.set(j.id, Math.max(0, (j.bytes_sent - prev.sent) / 1024 / ((now - prev.t) / 1000)));
    lastSent.set(j.id, { sent: j.bytes_sent, t: now });
  }
  return rates;
}

// One row per batch, or per file when the same one goes to several sites.
function fromUploads(jobs) {
  const rates = uploadRates(jobs);
  const groups = new Map();
  for (const j of jobs) {
    const key = j.batch_id || j.source_name;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(j);
  }
  return [...groups].map(([key, list]) => {
    const all = (s) => list.every((j) => j.status === s);
    const any = (s) => list.some((j) => j.status === s);
    const status = any("uploading") ? "uploading" : any("queued") ? "queued" : all("done") ? "done" : all("error") ? "error" : "done_with_errors";
    const one = list.length === 1 ? list[0] : null;
    return {
      uid: `up:${key}`, id: key, api: "/api/uploads/jobs", engine: "upload",
      name: list[0].batch_label || list[0].source_name, sites: [...new Set(list.map((j) => j.site))],
      total: sum(list, "total_bytes"), done: sum(list, "bytes_sent"), speed: list.reduce((n, j) => n + (rates.get(j.id) || 0), 0),
      status, msg: one?.error, created: Math.max(...list.map((j) => j.created_at)),
      count: list.length, doneCount: list.filter((j) => j.status === "done").length,
      canRetry: any("error") && !any("uploading") && !any("queued"),
      link: one ? one.folder_url || one.url : null,
      links: list.map((j) => j.url).filter(Boolean), jobs: list,
      children: one ? null : list.map((j) => ({
        key: j.id, name: j.source_name, note: j.site + (j.dest_folder_name ? `, en ${j.dest_folder_name}` : ""),
        total: j.total_bytes, done: j.bytes_sent, speed: rates.get(j.id) || 0, status: j.status, msg: j.error,
        jobId: j.id, link: j.url, canRetry: j.status === "error",
      })),
    };
  });
}

// ── Store ────────────────────────────────────────────────────────────

export const store = { downloads: [], uploads: [], paused: false, ready: false };
const listeners = new Set();
export const onTasks = (fn) => listeners.add(fn);
export const groupOf = (t) => GROUP_OF[t.status] || "active";

// Files that turning the server off now would cut short. Torrents don't
// count: they may take days, and go on by themselves.
const CUT = ["connecting", "running", "downloading", "optimizing", "cancelling", "uploading"];
export const filesInHand = () => [...store.downloads, ...store.uploads].filter((t) => t.engine !== "torrent")
  .reduce((n, t) => n + (t.children && t.status !== "cancelling" ? t.children : [t]).filter((c) => CUT.includes(c.status)).length, 0);

let timer = null;
let inFlight = null;
export function refresh() {
  inFlight ??= poll().finally(() => {
    inFlight = null;
    clearTimeout(timer);
    // Nothing moving: check less often. Hidden tab: stop until it's back.
    const busy = [...store.downloads, ...store.uploads].some((t) => ["active", "queued"].includes(groupOf(t)));
    if (!document.hidden) timer = setTimeout(refresh, busy ? 1500 : 4000);
  });
  return inFlight;
}
// After an action the list must include its effect, so a poll that was
// already on its way doesn't count.
export async function refreshNow() {
  if (inFlight) await inFlight;
  return refresh();
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

async function poll() {
  const offline = document.getElementById("offline");
  try {
    const [site, video, ext, bt, up, queue] = await Promise.all(
      ["/api/jobs", "/api/ytdlp/jobs", "/api/extension/jobs", "/api/torrents/jobs", "/api/uploads/jobs", "/api/downloads/settings"].map((u) => api(u)));
    const newest = (a, b) => b.created - a.created;
    store.downloads = [...site.map(fromSite), ...video.map(fromVideo), ...ext.map(fromExtension), ...bt.map(fromTorrent)].sort(newest);
    store.uploads = fromUploads(up).sort(newest);
    store.paused = queue.paused;
    store.ready = true;
    offline.hidden = true;
  } catch {
    offline.hidden = false;
    return;
  }
  listeners.forEach((fn) => fn());
}

// ── Drawing ──────────────────────────────────────────────────────────

const tone = (s) => ({ done: "ok", optimizing: "ok", skipped: "ok", failed: "bad", error: "bad", done_with_errors: "bad", needs_confirm: "warn", held: "warn" }[s] || "");
// A folder only learns each file's size when its turn comes. Until all are
// known, progress counts files instead of bytes (and there is no ETA).
const UNFINISHED = ["queued", "connecting", "running", "downloading"];
const sizesPending = (t) => !!t.children?.some((c) => !c.total && UNFINISHED.includes(c.status));
const byFiles = (t) => t.children.reduce((n, c) => n + (UNFINISHED.includes(c.status) ? (c.total ? Math.min(1, c.done / c.total) : 0) : 1), 0) / t.children.length;
const pct = (t) => (t.status === "done" || t.status === "skipped" ? 100 : sizesPending(t) ? Math.floor(byFiles(t) * 100) : t.total ? Math.min(100, Math.floor((t.done / t.total) * 100)) : 0);

function bar(t, live) {
  const unknown = live && !t.total;
  return html`<div class="bar ${tone(t.status)} ${unknown ? "unknown" : ""}" role="progressbar" aria-valuemin="0" aria-valuemax="100"
    ${unknown ? "" : html`aria-valuenow="${pct(t)}"`} aria-label="Progreso"><i style="width:${unknown ? 100 : pct(t)}%"></i></div>`;
}

const confirmBtns = (i) => html`
  <button type="button" class="btn small" data-act="redownload" data-item="${i}">Descargar de nuevo</button>
  <button type="button" class="btn small quiet" data-act="skip" data-item="${i}">Omitir</button>`;

function childRow(c) {
  const live = ["connecting", "running", "downloading", "uploading"].includes(c.status);
  const size = live ? `${pct(c)} % de ${bytes(c.total)}${c.speed ? `, ${speed(c.speed)}` : ""}` : c.total ? bytes(c.total) : "";
  return html`<li class="child" data-key="c${c.key}">
    <span class="dot ${tone(c.status)} ${live ? "live" : ""}"></span>
    <div class="child-main"><span class="child-name" title="${c.name}">${c.name}</span>
      ${c.note ? html`<span class="muted">${c.note}</span>` : ""}
      ${c.msg && c.status !== "done" ? html`<span class="${tone(c.status) === "bad" ? "bad-text" : "muted"}">${c.msg}</span>` : ""}
      ${live ? bar(c, true) : ""}</div>
    <span class="child-status muted">${STATUS_TEXT[c.status] || c.status}${size ? html`<br>${size}` : ""}</span>
    <div class="acts">
      ${c.confirm ? confirmBtns(c.item) : ""}
      ${c.link ? iconBtn("copy-child", "link", "Copiar enlace", html`data-link="${c.link}"`) : ""}
      ${c.canRetry ? iconBtn("retry-child", "retry", "Reintentar este archivo", c.jobId ? html`data-job="${c.jobId}"` : html`data-item="${c.item}"`) : ""}
    </div></li>`;
}

function card(t, open) {
  const group = groupOf(t);
  const live = group === "active";
  const pending = sizesPending(t);
  const left = t.speed && !pending ? eta((t.total - t.done) / 1024 / t.speed) : "";
  const facts = [
    group === "done" ? null : STATUS_TEXT[t.status] || t.status,
    t.sites.join(", "),
    t.children ? (group === "done" ? plural(t.count ?? t.children.length, "archivo", "archivos") : `${t.doneCount ?? 0} de ${t.children.length} archivos`) : null,
    ...(t.notes || []),
    t.total && pending && live ? `${bytes(t.done)} descargados` : t.total ? (live || (t.done && t.done < t.total) ? `${bytes(t.done)} de ${bytes(t.total)}` : bytes(t.total)) : null,
    live && t.speed ? speed(t.speed) : null,
    live && left ? `faltan ${left}` : null,
    ...(t.extra || []),
  ].filter(Boolean);
  const sharing = group === "seeding";
  const cancellable = t.engine !== "upload" && ["active", "queued"].includes(group) && t.status !== "cancelling";
  return html`<li class="task ${group}" data-key="${t.uid}" data-uid="${t.uid}">
    <div class="task-row">
      ${t.children
        ? html`<button type="button" class="icon-btn expand" data-act="toggle" aria-expanded="${open ? "true" : "false"}" aria-label="Ver archivos">${icon("chevron")}</button>`
        : html`<span class="task-ico">${icon({ video: "video", ext: "video", upload: "up", torrent: "magnet" }[t.engine] || "file")}</span>`}
      <div class="task-main">
        <div class="task-name" title="${t.name}">${t.name}</div>
        <div class="facts">${facts.map((f) => html`<span>${f}</span>`)}</div>
        ${t.msg && group !== "done" ? html`<div class="msg ${group === "review" && !["cancelled", "undecided"].includes(t.status) ? "bad-text" : ""}">${t.msg}</div>` : ""}
      </div>
      ${live ? html`<b class="pct">${t.total ? `${pct(t)} %` : ""}</b>` : ""}
      <div class="acts">
        ${t.confirmItem != null ? confirmBtns(t.confirmItem) : ""}
        ${t.canStart ? html`<button type="button" class="btn small primary" data-act="start">Iniciar</button>` : ""}
        ${t.canChoose ? html`<button type="button" class="btn small ${group === "done" ? "quiet" : ""}" data-act="choose">Elegir archivos</button>` : ""}
        ${t.canRetry ? html`<button type="button" class="btn small" data-act="retry">${icon("retry")}Reintentar</button>` : ""}
        ${sharing ? html`<button type="button" class="btn small" data-act="cancel">Dejar de compartir</button>` : ""}
        ${t.canLimit ? (group === "done" ? iconBtn("limits", "up", "Compartir de nuevo") : iconBtn("limits", "sliders", "Límites y compartir")) : ""}
        ${["done", "seeding"].includes(group) && t.folder != null && t.engine !== "upload" ? html`<a class="btn small quiet" href="${filesHref(t.folder)}">Ver en Archivos</a>` : ""}
        ${t.link ? iconBtn("copy", "link", "Copiar enlace") : t.links?.length ? html`<button type="button" class="btn small quiet" data-act="copy">Copiar enlaces</button>` : ""}
        ${t.engine === "torrent" ? iconBtn("details", "info", "Detalles: archivos, peers y trackers") : ""}
        ${t.hasLog ? iconBtn("log", "log", "Ver registro") : ""}
        ${cancellable ? iconBtn("cancel", "x", "Cancelar") : ""}
        ${["review", "held", "done"].includes(group) ? iconBtn("remove", "trash", "Quitar de la lista") : ""}
      </div>
    </div>
    ${live ? bar(t, true) : ""}
    ${t.children && open ? html`<ul class="children">${t.children.map(childRow)}</ul>` : ""}
  </li>`;
}

const BULK = {
  active: [["cancel-all", "Cancelar todo"]], queued: [["cancel-all", "Cancelar todo"]], held: [["start-all", "Iniciar todo"]],
  seeding: [["cancel-all", "Dejar de compartir todo"]],
  review: [["retry-all", "Reintentar todo"], ["remove-all", "Quitar todo"]], done: [["remove-all", "Limpiar"]],
};
const BULK_NEEDS = {
  "retry-all": (t) => t.canRetry, "start-all": (t) => t.canStart, "remove-all": () => true,
  "cancel-all": (t) => t.engine !== "upload" && t.status !== "cancelling",
};

// ── Actions ──────────────────────────────────────────────────────────

async function remove(t) {
  if (t.engine !== "upload") return del(`${t.api}/${t.id}`);
  for (const j of t.jobs) await del(`${t.api}/${j.id}`);
}
async function retry(t) {
  if (t.engine !== "upload") return post(`${t.api}/${t.id}/retry`);
  for (const j of t.jobs) if (j.status === "error") await post(`${t.api}/${j.id}/retry`);
}
const start = (t) => post(`${t.api}/${t.id}/start`);
const cancel = (t) => post(`${t.api}/${t.id}/cancel`);

async function showLog(t) {
  const dlg = openDialog("Registro", html`<p class="muted wrap">${t.name}</p><pre class="log">Cargando…</pre>`, { wide: true });
  const pre = dlg.querySelector("pre");
  try {
    const res = await fetch(`${t.api}/${t.id}/log`);
    pre.textContent = (res.ok && (await res.text())) || "Todavía no hay actividad registrada.";
    pre.scrollTop = pre.scrollHeight;
  } catch {
    pre.textContent = "No se pudo cargar el registro.";
  }
}

// ── List component ───────────────────────────────────────────────────

export function taskList(root, source, emptyText) {
  const open = new Set();
  const shown = {};
  let query = "";
  const matches = (t) => !query || [t.name, ...t.sites, ...(t.children || []).map((c) => c.name)].join(" ").toLowerCase().includes(query);
  const find = (btn) => source().find((t) => t.uid === btn.closest("[data-uid]")?.dataset.uid);
  const inGroup = (g) => source().filter((t) => groupOf(t) === g && matches(t));

  function draw() {
    if (!store.ready) return patch(root, html`<p class="muted">Cargando…</p>`);
    const groups = GROUPS.map(([id, title]) => [id, title, inGroup(id)]).filter(([, , list]) => list.length);
    if (!groups.length) return patch(root, html`<p class="empty">${query ? "Ninguna tarea coincide con la búsqueda." : emptyText}</p>`);
    patch(root, html`${groups.map(([id, title, list]) => {
      const limit = shown[id] || PAGE;
      return html`<section class="group" data-key="${id}" data-group="${id}">
        <header><h2>${title}</h2><span class="count">${list.length}</span>
          <div class="group-acts">${BULK[id].filter(([act]) => list.some(BULK_NEEDS[act])).map(([act, text]) =>
            html`<button type="button" class="btn small quiet" data-act="${act}">${text}</button>`)}</div></header>
        <ul class="tasks">${list.slice(0, limit).map((t) => card(t, open.has(t.uid)))}</ul>
        ${list.length > limit ? html`<button type="button" class="btn quiet more" data-act="more">Ver ${Math.min(PAGE, list.length - limit)} más</button>` : ""}
      </section>`;
    })}`);
  }

  const act = (fn) => async (btn) => {
    const t = find(btn);
    if (!t) return;
    btn.disabled = true;
    await attempt(() => fn(t, btn));
    btn.disabled = false;
    refreshNow();
  };
  const all = (name, fn, ask) => async (btn) => {
    const group = btn.closest("[data-group]").dataset.group;
    const list = inGroup(group).filter(BULK_NEEDS[name]);
    if (ask && !(await confirmDialog(...ask(list.length, group)))) return;
    btn.disabled = true;
    await attempt(() => fn(list, group));
    btn.disabled = false;
    refreshNow();
  };
  const each = (fn) => async (list) => { for (const t of list) await fn(t); };
  // Finished downloads go in one request per engine. Uploads don't: a batch
  // that partly failed is still listed, and its finished links must stay.
  const CLEAR = { "/api/jobs": "/api/jobs/clear-finished", "/api/ytdlp/jobs": "/api/ytdlp/clear-finished", "/api/extension/jobs": "/api/extension/clear-finished", "/api/torrents/jobs": "/api/torrents/clear-finished" };
  const removeMany = async (list, group) => {
    if (group !== "done" || query || !list.every((t) => CLEAR[t.api])) return each(remove)(list);
    for (const url of new Set(list.map((t) => CLEAR[t.api]))) await post(url, { only_done: true });
  };
  const resolve = (action) => act((t, btn) => post(`${t.api}/${t.id}/items/${btn.dataset.item}/resolve`, { action }));

  onAct(root, {
    toggle(btn) {
      const { uid } = btn.closest("[data-uid]").dataset;
      if (!open.delete(uid)) open.add(uid);
      draw();
    },
    more(btn) {
      const { group } = btn.closest("[data-group]").dataset;
      shown[group] = (shown[group] || PAGE) + PAGE;
      draw();
    },
    copy: (btn) => { const t = find(btn); if (t) copy(t.link || t.links.join("\n")); },
    "copy-child": (btn) => copy(btn.dataset.link),
    log: (btn) => { const t = find(btn); if (t) showLog(t); },
    details: (btn) => { const t = find(btn); if (t) torrentDetails(t.id); },
    limits: (btn) => { const t = find(btn); if (t) editLimits(t.id); },
    choose: (btn) => { const t = find(btn); if (t) reviewTorrents([t.id]); },
    start: act(start), retry: act(retry), cancel: act(cancel), remove: act(remove),
    redownload: resolve("redownload"), skip: resolve("skip"),
    "retry-child": act((t, btn) => (btn.dataset.job
      ? post(`${t.api}/${btn.dataset.job}/retry`)
      : post(`${t.api}/${t.id}/retry`, { item: Number(btn.dataset.item) }))),
    "start-all": all("start-all", each(start)),
    "retry-all": all("retry-all", each(retry)),
    "cancel-all": all("cancel-all", each(cancel), (n, group) => (group === "seeding"
      ? ["Dejar de compartir", `Se va a dejar de compartir ${plural(n, "torrent", "torrents")}. Los archivos se quedan.`, "Dejar de compartir"] :
      ["Cancelar tareas", `Se van a cancelar ${plural(n, "tarea", "tareas")}. Lo descargado hasta ahora se conserva y puedes reintentarlas después.`, "Cancelar todo", true])),
    "remove-all": all("remove-all", removeMany, (n) =>
      ["Quitar de la lista", `Se van a quitar ${plural(n, "tarea", "tareas")} de la lista. Los archivos no se borran.`, "Quitar"]),
  });

  onTasks(draw);
  return { draw, search(q) { query = q.trim().toLowerCase(); draw(); } };
}
