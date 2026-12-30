// Ajustes: per-site behaviour and proxy sources.
import { api, attempt, confirmDialog, del, html, onAct, patch, post, toast } from "./core.js";
import { limitFields, readLimits, watchLimits } from "./torrents.js";

const root = document.getElementById("view-ajustes");
root.innerHTML = String(html`
  <div class="page-intro"><h1>Sitios</h1><p class="muted">Cada sitio ya usa lo que mejor le funciona. Cámbialo solo si algo te falla.</p></div>
  <form class="panel max-form"><label class="field"><span>Archivos a la vez, entre todos los sitios</span>
      <input type="number" name="max" min="1" max="20" required></label>
    <p class="muted">Además, cada sitio tiene su propio máximo. Los videos y los torrents van aparte.</p>
    <label class="field"><span>Velocidad máxima de bajada, en MB/s</span>
      <input type="number" name="speed" min="0" step="any" placeholder="Sin límite"></label>
    <p class="muted">Se reparte entre todo lo que esté bajando, también torrents y videos. Se aplica al momento.</p></form>
  <div id="site-list"></div>
  <div class="page-intro"><h1>Torrents</h1><p class="muted">Con esto empiezan los torrents nuevos. En cada uno puedes cambiarlo.</p></div>
  <form class="panel" id="torrent-limits"></form>
  <div class="page-intro"><h1>Fuentes de proxies</h1><p class="muted">Se usa una a la vez, para los sitios con proxy activado.</p></div>
  <div id="source-list"></div>
  <form class="panel source-form"><h2>Agregar fuente</h2>
    <div class="grid2">
      <label class="field"><span>Tipo</span><select name="type"><option value="list">Lista pública</option><option value="gateway">Proxy con usuario y contraseña</option></select></label>
      <label class="field"><span>Nombre</span><input type="text" name="label" required></label>
      <label class="field" data-for="list"><span>URL de la lista, un proxy por línea</span><input type="url" name="url" placeholder="https://…/proxies.txt"></label>
      <label class="field" data-for="gateway" hidden><span>Protocolo</span><select name="scheme"><option>http</option><option>https</option><option>socks5</option><option>socks4</option></select></label>
      <label class="field" data-for="gateway" hidden><span>Servidor</span><input type="text" name="host"></label>
      <label class="field" data-for="gateway" hidden><span>Puerto</span><input type="number" name="port" min="1" max="65535"></label>
      <label class="field" data-for="gateway" hidden><span>Usuario</span><input type="text" name="username" autocomplete="off"></label>
      <label class="field" data-for="gateway" hidden><span>Contraseña</span><input type="password" name="password" autocomplete="new-password"></label>
    </div>
    <div class="composer-foot"><span></span><button type="submit" class="btn primary">Agregar fuente</button></div></form>`);
const siteEl = document.getElementById("site-list");
const sourceEl = document.getElementById("source-list");
const form = root.querySelector(".source-form");
const { max: maxInput, speed: speedInput } = root.querySelector(".max-form").elements;
const limitsForm = document.getElementById("torrent-limits");

function choice(site, kind, value, fallback, on, off) {
  const current = value === null ? "reset" : value ? "enable" : "disable";
  return html`<select data-site="${site}" data-kind="${kind}" data-ctl="${current}" aria-label="${kind === "proxy" ? "Conexión" : "Descarga directa"} de ${site}">
    ${[["reset", `Automático (${(fallback ? on : off).toLowerCase()})`], ["enable", on], ["disable", off]].map(([v, text]) =>
      html`<option value="${v}" ${v === current ? "selected" : ""}>${text}</option>`)}</select>`;
}
async function loadSites() {
  await attempt(async () => {
    const sites = await api("/api/sites");
    patch(siteEl, html`<ul class="tasks">${sites.map((s) => html`<li class="task setting" data-key="${s.name}">
      <div class="task-main"><div class="task-name">${s.name}</div><div class="facts"><span>${s.domains.join(", ")}</span></div></div>
      <label class="field"><span>Conexión</span>${choice(s.name, "proxy", s.override, s.default_use_proxy, "Con proxy", "Directa")}</label>
      <label class="field"><span>Descarga directa</span>${choice(s.name, "aria2", s.aria2_override, s.default_use_aria2, "Varias conexiones (aria2)", "Una conexión")}</label>
      <label class="field"><span>A la vez</span><input type="number" min="1" max="20" data-site="${s.name}" data-kind="max-downloads" data-ctl="${s.max_downloads ?? ""}"
        value="${s.max_downloads ?? ""}" placeholder="Auto (${s.default_max_downloads})" aria-label="Archivos a la vez de ${s.name}"></label></li>`)}</ul>`);
  });
}
async function loadMax() {
  await attempt(async () => {
    const saved = await api("/api/downloads/settings");
    maxInput.value = saved.max;
    speedInput.value = saved.speed_kb ? +(saved.speed_kb / 1024).toFixed(2) : "";
  });
}
maxInput.form.addEventListener("submit", (e) => { e.preventDefault(); document.activeElement.blur(); });
speedInput.addEventListener("change", async () => {
  if (await attempt(() => post("/api/downloads/settings", { speed_kb: Math.round(speedInput.value * 1024) }))) toast("Guardado");
  loadMax();
});
maxInput.addEventListener("change", async () => {
  if (await attempt(() => post("/api/downloads/settings", { max: maxInput.value }))) toast("Guardado");
  loadMax();
});
async function loadLimits() {
  await attempt(async () => {
    limitsForm.innerHTML = String(html`${limitFields(await api("/api/torrents/settings"))}
      <div class="composer-foot"><span></span><button type="submit" class="btn primary">Guardar</button></div>`);
    watchLimits(limitsForm);
  });
}
limitsForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (await attempt(async () => post("/api/torrents/settings", readLimits(limitsForm)))) toast("Guardado");
});
async function loadSources() {
  await attempt(async () => {
    const list = await api("/api/proxy-sources");
    patch(sourceEl, html`<ul class="tasks">${list.map((s) => html`<li class="task" data-key="${s.id}" data-id="${s.id}"><div class="task-row">
      <span class="dot ${s.active ? "ok" : ""}"></span><div class="task-main"><div class="task-name">${s.name}</div>
        <div class="facts"><span>${s.active ? "En uso" : "Sin usar"}</span><span>${s.type === "list" ? s.url : `${s.scheme}://${s.host}:${s.port}, usuario ${s.username}`}</span></div></div>
      <div class="acts">${s.active ? "" : html`<button type="button" class="btn small" data-act="use">Usar esta</button>`}
        ${list.length > 1 ? html`<button type="button" class="btn small quiet" data-act="remove">Quitar</button>` : ""}</div></div></li>`)}</ul>`);
  });
}
siteEl.addEventListener("change", async (e) => {
  const { site, kind } = e.target.dataset;
  const body = kind === "max-downloads" ? { max: e.target.value || null } : { action: e.target.value };
  if (await attempt(() => post(`/api/sites/${site}/${kind}`, body))) toast("Guardado");
  e.target.blur();
  loadSites();
});
const idOf = (btn) => btn.closest("[data-id]").dataset.id;
onAct(sourceEl, {
  async use(btn) { await attempt(() => post(`/api/proxy-sources/${idOf(btn)}/activate`)); loadSources(); },
  async remove(btn) {
    if (!(await confirmDialog("Quitar fuente", "Se borra esta fuente y sus datos de acceso.", "Quitar", true))) return;
    await attempt(() => del(`/api/proxy-sources/${idOf(btn)}`));
    loadSources();
  },
});
const showFields = () => { for (const el of form.querySelectorAll("[data-for]")) el.hidden = el.dataset.for !== form.elements.type.value; };
form.elements.type.addEventListener("change", showFields);
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const v = (k) => form.elements[k].value.trim();
  const body = v("type") === "list" ? { type: "list", name: v("label"), url: v("url") }
    : { type: "gateway", name: v("label"), scheme: v("scheme"), host: v("host"), port: v("port"), username: v("username"), password: form.elements.password.value };
  if (await attempt(() => post("/api/proxy-sources", body))) { form.reset(); showFields(); toast("Fuente agregada"); loadSources(); }
});

export default { title: "Ajustes", show() { loadMax(); loadSites(); loadLimits(); loadSources(); } };
