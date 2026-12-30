// Descargas: paste box on top, task list below.
import { api, attempt, html, icon, onAct, patch, pickFolder, plural, post, toast } from "./core.js";
import { filesInHand, groupOf, refreshNow, store, taskList } from "./tasks.js";
import { reviewTorrents } from "./torrents.js";

const root = document.getElementById("view-descargas");
root.innerHTML = String(html`
  <h1 class="offscreen">Descargas</h1>
  <form class="composer" id="composer">
    <label class="offscreen" for="links">Enlaces para descargar</label>
    <textarea id="links" rows="1" spellcheck="false" autocomplete="off" placeholder="Pega enlaces o magnets, uno por línea"></textarea>
    <div class="chips" id="chips"></div>
    <div class="composer-foot">
      <button type="button" class="btn quiet" data-act="options" aria-expanded="false" aria-controls="options">Opciones</button>
      <button type="button" class="btn quiet" data-act="pick-torrent">${icon("magnet")}Abrir .torrent</button>
      <input type="file" id="torrent-input" accept=".torrent,application/x-bittorrent" multiple class="offscreen" tabindex="-1" aria-label="Archivos .torrent">
      <span class="form-error" id="composer-error" role="alert"></span>
      <button type="submit" class="btn primary" id="go">Descargar</button>
    </div>
    <div class="options" id="options" hidden>
      <label class="field"><span>Al agregar</span><select name="mode">
        <option value="now">Descargar ahora</option>
        <option value="hold">Dejar en espera para revisar</option>
        <option value="watch">Descargar y vigilar la carpeta</option></select></label>
      <label class="field" data-for="watch" hidden><span>Revisar cada (horas)</span><input type="number" name="hours" min="1" value="24"></label>
      <label class="field" data-for="watch" hidden><span>Nombre de la carpeta (opcional)</span><input type="text" name="name"></label>
      <div class="field"><span id="output-label">Guardar en</span><div class="inline">
        <input type="text" name="output" placeholder="Carpeta de descargas" aria-labelledby="output-label" spellcheck="false" autocomplete="off">
        <button type="button" class="btn" data-act="pick-output">${icon("folder")}Elegir</button></div></div>
      <label class="field"><span>Proxy</span><select name="proxy">
        <option value="auto">Según el sitio</option><option value="proxy">Usar siempre</option><option value="no-proxy">No usar</option></select></label>
      <label class="field"><span>Velocidad mínima con proxy (KB/s)</span><input type="number" name="speed" min="0" placeholder="1500"></label>
      <label class="field"><span>Motor</span><select name="engine">
        <option value="auto">Automático</option><option value="video">Tratar todo como video (yt-dlp)</option></select></label>
      <p class="muted hint">Para repartir en subcarpetas, escribe una línea <code>folder: nombre</code> antes de los enlaces.</p>
    </div>
  </form>
  <div id="queue"></div>
  <div class="list-tools" id="tools" hidden><input type="search" id="search" placeholder="Buscar por nombre o sitio" aria-label="Buscar tareas"></div>
  <div id="download-tasks"></div>`);

const $ = (id) => document.getElementById(id);
const form = $("composer");
const box = $("links");
const list = taskList($("download-tasks"), () => store.downloads, "Aquí aparecen tus descargas. Pega un enlace arriba para empezar.");

let domains = [];
api("/api/sites").then((sites) => {
  domains = sites.flatMap((s) => s.domains.map((d) => [d, s.name]));
  drawChips();
}).catch(() => {});

const isLabel = (l) => /^folder\s*:/i.test(l);
const isTorrent = (l) => /^magnet:\?/i.test(l) || /^https?:\/\/[^?#]+\.torrent([?#]|$)/i.test(l);
const isUrl = (l) => /^https?:\/\//i.test(l);
function siteOf(line) {
  const hit = domains.find(([d]) => line.toLowerCase().includes(d));
  // Bunkr rotates through many TLDs; the server accepts any of them.
  return hit ? hit[1] : /bunkr+\.\w+/i.test(line) ? "bunkr" : null;
}
const linkLines = () => box.value.split("\n").map((l) => l.trim()).filter((l) => l && !l.startsWith("#") && !isLabel(l));

function drawChips() {
  const counts = new Map();
  for (const l of linkLines()) {
    const allVideo = form.engine.value === "video";
    const kind = isTorrent(l) ? "torrent" : (!allVideo && siteOf(l)) || (isUrl(l) ? "video" : "ID");
    counts.set(kind, (counts.get(kind) || 0) + 1);
  }
  patch($("chips"), html`${[...counts].map(([k, n]) => html`<span class="chip">${k}${n > 1 ? html` <b>${n}</b>` : ""}</span>`)}`);
}
function grow() {
  box.style.height = "auto";
  box.style.height = `${Math.min(box.scrollHeight + 2, 280)}px`;
}
box.addEventListener("input", () => { grow(); drawChips(); $("composer-error").textContent = ""; });
// Enter sends a single link; with several lines it's a normal line break.
box.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.isComposing && (e.ctrlKey || e.metaKey || (!e.shiftKey && !box.value.includes("\n")))) {
    e.preventDefault();
    form.requestSubmit();
  }
});
form.engine.addEventListener("change", drawChips);
form.mode.addEventListener("change", () => {
  for (const el of form.querySelectorAll("[data-for]")) el.hidden = el.dataset.for !== form.mode.value;
  $("go").textContent = { now: "Descargar", hold: "Agregar", watch: "Vigilar" }[form.mode.value];
});
onAct(form, {
  async "pick-output"() {
    const rel = await pickFolder("Guardar en", form.output.value.trim(), "Guardar aquí");
    if (rel != null) form.output.value = rel;
  },
  "pick-torrent": () => $("torrent-input").click(),
  options(btn) {
    $("options").hidden = !$("options").hidden;
    btn.setAttribute("aria-expanded", String(!$("options").hidden));
  },
});

const common = () => ({ output_dir: form.output.value.trim() || null, proxy_mode: form.proxy.value });

// Torrents always wait on the server until their files and folder are chosen.
// With "Al agregar" set to hold, they just stay there.
function review(ids) {
  if (!ids.length) return;
  if (form.mode.value === "hold") toast(plural(ids.length, "torrent en espera", "torrents en espera"));
  else reviewTorrents(ids);
}

async function addTorrentFiles(files) {
  const torrents = [...files].filter((f) => /\.torrent$/i.test(f.name));
  if (!torrents.length) return toast("Solo se pueden abrir archivos .torrent", "error");
  if (form.mode.value === "watch") return toast("Un torrent no se puede vigilar. Cambia la opción Al agregar", "error");
  const added = [];
  for (const file of torrents) {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("hold", "true");
    for (const [k, v] of Object.entries(common())) if (v) fd.append(k, v);
    await attempt(async () => added.push((await post("/api/torrents/jobs", fd)).id));
  }
  review(added);
  refreshNow();
}
$("torrent-input").addEventListener("change", async (e) => {
  await addTorrentFiles(e.target.files);
  e.target.value = "";
});
form.addEventListener("dragover", (e) => { if (e.dataTransfer.types.includes("Files")) e.preventDefault(); });
form.addEventListener("drop", (e) => {
  if (!e.dataTransfer.files.length) return; // dragged text goes into the box as usual
  e.preventDefault();
  addTorrentFiles(e.dataTransfer.files);
});

// link -> the "folder: name" label above it. Site downloads apply the label
// on the server; the other engines get it with each link.
function labels() {
  const out = new Map();
  let folder = null;
  for (const line of box.value.split("\n").map((l) => l.trim())) {
    if (isLabel(line)) folder = line.replace(/^folder\s*:/i, "").split("#")[0].trim() || null;
    else out.set(line, folder);
  }
  return out;
}

// Returns the lines that could not be added, as [line, reason].
async function addDownloads() {
  const failed = [];
  const folderOf = labels();
  const links = linkLines();
  let videos = links.filter((l) => !isTorrent(l));
  if (videos.length && form.engine.value !== "video") {
    const value = box.value.split("\n").filter((l) => !isTorrent(l.trim())).join("\n");
    const body = { ...common(), kind: "batch", value, speed: form.speed.value || null, hold: form.mode.value === "hold" };
    let result;
    try {
      result = await post("/api/downloads", body);
    } catch (err) {
      if (!err.data?.unsupported?.length) throw err;
      result = err.data;
    }
    // What no site plugin recognizes goes to yt-dlp, which knows hundreds more.
    videos = result.unsupported.filter(isUrl);
    failed.push(...result.unsupported.filter((l) => !isUrl(l)).map((l) => [l, "no es un enlace válido"]));
  }
  const send = async (api, url, extra) => {
    try { return await post(api, { ...common(), folder: folderOf.get(url), url, ...extra }); } catch (err) { failed.push([url, err.message]); return null; }
  };
  const torrents = [];
  for (const url of links.filter(isTorrent)) torrents.push(await send("/api/torrents/jobs", url, { hold: true }));
  review(torrents.filter(Boolean).map((j) => j.id));
  for (const url of videos) await send("/api/ytdlp/jobs", url);
  return failed;
}
async function addWatchers() {
  const failed = [];
  const lines = linkLines();
  for (const url of lines) {
    try {
      await post("/api/watchers", {
        url, interval_hours: form.hours.value || 24, output_dir: form.output.value.trim() || null,
        name: lines.length === 1 ? form.elements.name.value.trim() || null : null,
      });
    } catch (err) { failed.push([url, err.message]); }
  }
  return failed;
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const total = linkLines().length;
  if (!total) { box.focus(); return; }
  const mode = form.mode.value;
  $("go").disabled = true;
  await attempt(async () => {
    const failed = await (mode === "watch" ? addWatchers() : addDownloads());
    // Keep only what failed in the box, ready to be fixed.
    box.value = failed.map(([l]) => l).join("\n");
    $("composer-error").textContent = failed.length ? `No se pudo agregar: ${failed[0][1]}${failed.length > 1 ? ` (y ${failed.length - 1} más)` : ""}` : "";
    const added = total - failed.length;
    if (added) toast(mode === "watch" ? `${plural(added, "carpeta vigilada", "carpetas vigiladas")}` : `${plural(added, "enlace agregado", "enlaces agregados")}`);
    if (!failed.length) form.elements.name.value = "";
    grow();
    drawChips();
  });
  $("go").disabled = false;
  refreshNow();
});

function drawQueue() {
  const left = filesInHand();
  const busy = store.downloads.some((t) => ["active", "queued"].includes(groupOf(t)));
  patch($("queue"), store.paused ? html`<div class="queue-note" role="status">${icon("pause")}
      <p><b>Cola en pausa.</b> ${left ? `${left === 1 ? "Falta 1 archivo" : `Faltan ${left} archivos`} por terminar; no empieza ninguno más.` : "No queda nada a medias: ya puedes apagar el servidor."}</p>
      <button type="button" class="btn small" data-act="resume">${icon("play")}Continuar</button></div>`
    : busy ? html`<div class="queue-acts"><button type="button" class="btn small quiet" data-act="pause" title="Termina lo que está bajando y no empieza nada más">${icon("pause")}Pausar cola</button></div>` : html``);
}
const setPaused = (paused) => async (btn) => {
  btn.disabled = true;
  await attempt(() => post("/api/downloads/settings", { paused }));
  btn.disabled = false;
  refreshNow();
};
onAct($("queue"), { pause: setPaused(true), resume: setPaused(false) });

$("search").addEventListener("input", (e) => list.search(e.target.value));

export default {
  title: "Descargas",
  show() { list.draw(); drawQueue(); },
  update() { drawQueue(); $("tools").hidden = store.downloads.length < 8 && !$("search").value; },
};
