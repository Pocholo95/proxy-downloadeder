// Descargas: paste box on top, task list below.
import { api, attempt, html, onAct, patch, plural, post, toast } from "./core.js";
import { refreshNow, store, taskList } from "./tasks.js";

const root = document.getElementById("view-descargas");
root.innerHTML = String(html`
  <h1 class="offscreen">Descargas</h1>
  <form class="composer" id="composer">
    <label class="offscreen" for="links">Enlaces para descargar</label>
    <textarea id="links" rows="1" spellcheck="false" autocomplete="off" placeholder="Pega uno o varios enlaces, uno por línea"></textarea>
    <div class="chips" id="chips"></div>
    <div class="composer-foot">
      <button type="button" class="btn quiet" data-act="options" aria-expanded="false" aria-controls="options">Opciones</button>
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
      <label class="field"><span>Guardar en</span><input type="text" name="output" placeholder="${document.body.dataset.outputDir}"></label>
      <label class="field"><span>Proxy</span><select name="proxy">
        <option value="auto">Según el sitio</option><option value="proxy">Usar siempre</option><option value="no-proxy">No usar</option></select></label>
      <label class="field"><span>Velocidad mínima con proxy (KB/s)</span><input type="number" name="speed" min="0" placeholder="1500"></label>
      <label class="field"><span>Motor</span><select name="engine">
        <option value="auto">Automático</option><option value="video">Tratar todo como video (yt-dlp)</option></select></label>
      <p class="muted hint">Para repartir en subcarpetas, escribe una línea <code>folder: nombre</code> antes de los enlaces.</p>
    </div>
  </form>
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
    const kind = (!allVideo && siteOf(l)) || (isUrl(l) ? "video" : "ID");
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
  options(btn) {
    $("options").hidden = !$("options").hidden;
    btn.setAttribute("aria-expanded", String(!$("options").hidden));
  },
});

// Returns the lines that could not be added, as [line, reason].
async function addDownloads() {
  const failed = [];
  const common = { output_dir: form.output.value.trim() || null, proxy_mode: form.proxy.value };
  let videos = linkLines();
  if (form.engine.value !== "video") {
    const body = { ...common, kind: "batch", value: box.value, speed: form.speed.value || null, hold: form.mode.value === "hold" };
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
  for (const url of videos) {
    try { await post("/api/ytdlp/jobs", { ...common, url }); } catch (err) { failed.push([url, err.message]); }
  }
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

$("search").addEventListener("input", (e) => list.search(e.target.value));

export default {
  title: "Descargas",
  show() { list.draw(); },
  update() { $("tools").hidden = store.downloads.length < 8 && !$("search").value; },
};
