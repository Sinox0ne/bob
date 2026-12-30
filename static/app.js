"use strict";
// bob (früher Node Master Admin) – Oberfläche

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const state = { tab: "overview", stats: null, docker: [], filter: "all", search: "", logName: null, timers: [], busy: new Set() };

// Ausgeschaltete Bereiche (System → Bereiche): der Server setzt <body class="no-docker …">
const areaOff = (k) => document.body.classList.contains("no-" + k);

// ------------------------------------------------------------ Formatierung
function bytes(n, dec = 1) {
  if (n == null) return "—";
  const u = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(n >= 100 || i === 0 ? 0 : dec).replace(".", ",")} ${u[i]}`;
}
const rate = (n) => bytes(n).replace("i", "") + "/s";
const pct = (a, b) => (b ? (100 * a) / b : 0);
const de = (n, d = 0) => (n == null ? "—" : Number(n).toFixed(d).replace(".", ","));
function uptime(s) {
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  return d ? `${d}d ${h}h ${m}m` : `${h}h ${m}m`;
}
const level = (p) => (p >= 90 ? "bad" : p >= 75 ? "warn" : "");

// ------------------------------------------------------------ API
async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || "GET",
    headers: { "X-NMA": "1", ...(opts.body ? { "Content-Type": "application/json" } : {}) },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
    credentials: "same-origin",
  });
  let data = {};
  try { data = await res.json(); } catch { /* leer */ }
  if (res.status === 401 && path !== "/api/login") showLogin();
  if (res.status === 403 && data.need_elev && !opts.retried) {
    if (await elevate()) return api(path, { ...opts, retried: true });
    throw Object.assign(new Error("Abgebrochen"), { cancelled: true });
  }
  if (!res.ok) throw Object.assign(new Error(data.error || `Fehler ${res.status}`), { data, status: res.status });
  return data;
}

function toast(msg, bad = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (bad ? " bad" : "");
  t.hidden = false;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (t.hidden = true), 3500);
}

// Admin-Modus: ein 2FA-Code schaltet sensible Aktionen für einige Minuten frei.
async function elevate() {
  const code = await ask({
    title: "Admin-Modus", code: true, ok: "freischalten",
    text: "Für diese Aktion brauchst du einen frischen 2FA-Code. Danach ist der Admin-Modus 10 Minuten aktiv.",
  });
  if (code === null) return false;
  try {
    const r = await api("/api/elevate", { method: "POST", body: { code }, retried: true });
    setElev(r.elev);
    return true;
  } catch (err) {
    toast(err.message, true);
    return false;
  }
}
function setElev(seconds) { state.elevUntil = Date.now() + (seconds || 0) * 1000; }
setInterval(() => {
  const left = Math.round(((state.elevUntil || 0) - Date.now()) / 1000);
  const b = $("#elevBadge");
  b.hidden = left <= 0 || $("#app").hidden;
  if (left > 0) $("span", b).textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
}, 1000);

// ------------------------------------------------------------ Anmeldung
function showLogin() {
  state.timers.forEach(clearInterval);
  state.timers = [];
  $("#app").hidden = true;
  $("#login").hidden = false;
  $("#loginForm [name=user]").focus();
}

// Höhe der Kopfzeile merken – der Explorer füllt genau den Rest des Fensters
function setTopH() {
  const h = $(".top")?.offsetHeight;
  if (h) document.documentElement.style.setProperty("--top-h", h + "px");
}
addEventListener("resize", setTopH);

function showApp() {
  $("#login").hidden = true;
  $("#app").hidden = false;
  requestAnimationFrame(setTopH);
  loadStats();
  loadDocker();
  state.timers.forEach(clearInterval);
  state.timers = [
    setInterval(() => document.visibilityState === "visible" && loadStats(), 2000),
    setInterval(() => document.visibilityState === "visible" && loadDocker(), 5000),
    setInterval(() => document.visibilityState === "visible" && loadBackup(), 60000),
  ];
  loadBackup();
}

$("#loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  const btn = $("button", e.target);
  btn.classList.add("busy");
  $("#loginError").textContent = "";
  try {
    const r = await api("/api/login", { method: "POST", body: { user: f.get("user"), password: f.get("password"), code: f.get("code") } });
    e.target.reset();
    setElev(600);
    if (r.recovery) {
      setTimeout(() => ask({ title: "Wiederherstellungscode benutzt", ok: "verstanden",
        text: `Du hast dich mit einem Wiederherstellungscode angemeldet – noch ${r.recovery_left} übrig.\n\nRichte jetzt dein neues Handy ein: System → Sicherheit → „Neues Handy einrichten“ (der Admin-Modus ist die nächsten 10 Minuten aktiv).` })
        .then(() => setTab("system")), 300);
    }
    showApp();
  } catch (err) {
    $("#loginError").textContent = err.message;
    e.target.code.value = "";
  } finally {
    btn.classList.remove("busy");
  }
});

$("#btnLogout").addEventListener("click", async () => {
  await api("/api/logout", { method: "POST" }).catch(() => {});
  showLogin();
});

// ------------------------------------------------------------ Tabs
function setTab(tab) {
  if (areaOff(tab) || !$(`#tabs [data-tab="${CSS.escape(tab)}"]`)) tab = "overview";
  state.tab = tab;
  $$("#tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  $$(".view").forEach((v) => (v.hidden = v.dataset.view !== tab));
  if (tab === "system") { loadAudit(); loadJobs(); loadHistory(); loadNotify(); loadDisks(); loadBackup(); load2fa(); loadRC(); loadAreas(); }
  if (tab === "storage") { loadDisks(); loadShrink(); }
  clearInterval(state.shrinkTimer);
  if (tab === "storage") state.shrinkTimer = setInterval(() => { if (!document.hidden) loadShrink(); }, 3000);
  if (tab === "docker") { loadDocker(); loadMaint(); }
  clearInterval(state.dlTimer);
  if (tab === "downloads") { loadDownloads(); loadFinished(); state.dlTimer = setInterval(() => { if (!document.hidden) loadDownloads(); }, 2500); }
  if (tab === "downloads" && !state.dlPaneSet) {
    state.dlPaneSet = true;
    try { if (!areaOff("find") && localStorage.getItem("nma_dlpane") === "find") $("#dlSwitch [data-p=find]").click(); } catch { /* egal */ }
  }
  if (tab === "files") requestAnimationFrame(setTopH);
  if (tab === "files" && (!state.files || state.fPending)) { loadFiles(state.fPending); state.fPending = null; }
  else if (tab === "files") refreshDrives();
  window.scrollTo({ top: 0 });
  try { localStorage.setItem("nma_tab", tab); } catch { /* egal */ }
}
$("#tabs").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) setTab(b.dataset.tab); });
document.addEventListener("click", (e) => { const g = e.target.closest("[data-goto]"); if (g) setTab(g.dataset.goto); });

// ------------------------------------------------------------ Uhr
function tick() {
  const d = new Date();
  $("#clock").textContent = d.toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" });
  $("#date").textContent = d.toLocaleDateString("de-DE", { weekday: "short", day: "2-digit", month: "2-digit", year: "numeric" });
}
setInterval(tick, 1000);
tick();

// ------------------------------------------------------------ Ringe
function ring(el, value, name, sub, color) {
  const v = Math.max(0, Math.min(100, value || 0));
  if (!el.firstChild) {
    el.innerHTML = `<svg viewBox="0 0 120 120">
      <circle class="track" cx="60" cy="60" r="50" fill="none" stroke-width="9" stroke-dasharray="78 22" pathLength="100" transform="rotate(126 60 60)" stroke-linecap="round"/>
      <circle class="val" cx="60" cy="60" r="50" fill="none" stroke-width="9" pathLength="100" stroke-dasharray="78 100" transform="rotate(126 60 60)" stroke-linecap="round" stroke="currentColor"/>
      <text class="pct" x="60" y="64" text-anchor="middle"></text>
      <text class="name" x="60" y="82" text-anchor="middle"></text>
    </svg><div class="sub"></div>`;
    el.style.color = color;
  }
  $(".val", el).setAttribute("stroke-dashoffset", String(78 - (78 * v) / 100));
  $(".pct", el).textContent = `${Math.round(v)}%`;
  $(".name", el).textContent = name;
  $(".sub", el).textContent = sub;
}

// ------------------------------------------------------------ Netzwerk-Kurve
function netChart(down, up) {
  const svg = $("#netChart");
  const max = Math.max(1, ...down, ...up);
  const path = (arr) => {
    if (!arr.length) return "";
    const step = 300 / Math.max(1, arr.length - 1);
    return arr.map((v, i) => `${i ? "L" : "M"}${(i * step).toFixed(1)},${(78 - (v / max) * 72).toFixed(1)}`).join("");
  };
  const pd = path(down), pu = path(up);
  svg.innerHTML = `
    <defs><linearGradient id="gd" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#22d3ee" stop-opacity=".35"/><stop offset="1" stop-color="#22d3ee" stop-opacity="0"/></linearGradient></defs>
    ${pd ? `<path d="${pd}L300,80L0,80Z" fill="url(#gd)"/>` : ""}
    <path d="${pd}" fill="none" stroke="#22d3ee" stroke-width="1.6" vector-effect="non-scaling-stroke"/>
    <path d="${pu}" fill="none" stroke="#f472b6" stroke-width="1.4" vector-effect="non-scaling-stroke"/>`;
}

// ------------------------------------------------------------ Statistik
async function loadStats() {
  let s;
  try { s = await api("/api/stats"); } catch { return; }
  if (!s.hostname) return;
  state.stats = s;
  const mounts = (s.drives || []).map((d) => d.mount).join("|");
  if (state.mounts !== undefined && state.mounts !== mounts && state.tab === "files") refreshDrives();
  state.mounts = mounts;
  $("#hostname").textContent = s.display_name || s.hostname;
  $("#hostname").title = s.hostname;
  $("#hostMeta").textContent = `${s.display_name || s.hostname} · ${s.battery ? `Akku ${s.battery.pct} %${s.battery.status === "Charging" ? " (lädt)" : ""} · ` : ""}up ${uptime(s.uptime)} · load ${s.load.map((l) => de(l, 2)).join(" ")} · ${s.kernel}`;
  $("#cpuModel").textContent = s.cpu_model;
  document.title = `bob – ${s.display_name || s.hostname}`;
  renderBattery(s.battery);

  const m = s.mem, g = s.gpu;
  ring($("#ringCpu"), s.cpu, "CPU", s.cpu_temp != null ? `${de(s.cpu_temp)} °C` : "—", "#22d3ee");
  ring($("#ringRam"), pct(m.used, m.total), "RAM", `${bytes(m.used)} / ${bytes(m.total, 0)}`.replace(/iB/g, ""), "#60a5fa");
  if (g) {
    ring($("#ringGpu"), g ? g.util : 0, "GPU", g ? `${de(g.temp)} °C · ${de(g.power)} W` : "keine GPU", "#34d399");
    ring($("#ringVram"), g ? pct(g.mem_used, g.mem_total) : 0, "VRAM", g ? `${de(g.mem_used / 1024, 1)} / ${de(g.mem_total / 1024, 0)} G` : "—", "#f472b6");
  } else {   // ohne auslesbare Grafikkarte: Systemplatte + Auslagerungsspeicher
    const root = (s.drives || []).find((x) => x.mount === "/");
    ring($("#ringGpu"), root ? pct(root.total - root.free, root.total) : 0, "SSD", root ? `${bytes(root.free, 0)} frei` : "—", "#34d399");
    ring($("#ringVram"), pct(m.swap_used, m.swap_total), "SWAP", m.swap_total ? `${bytes(m.swap_used)} / ${bytes(m.swap_total, 0)}`.replace(/iB/g, "") : "kein Swap", "#f472b6");
  }

  // Netzwerk
  $("#iface").textContent = s.net.iface;
  $("#netDown").textContent = rate(s.net.down);
  $("#netUp").textContent = rate(s.net.up);
  $("#netRx").textContent = `gesamt ${bytes(s.net.rx)}`;
  $("#netTx").textContent = `gesamt ${bytes(s.net.tx)}`;
  netChart(s.hist.down, s.hist.up);

  // Dienste: nur laufende Container, mit Stabilität (Jellyfin hat eine eigene Karte)
  state.services = s.services || [];
  const svcs = state.services;
  const nOk = svcs.filter((g) => g.state === "ok").length;
  $("#svcSum").textContent = svcs.length ? `${svcs.length} laufen · ${nOk === svcs.length ? "alle stabil" : `${nOk} stabil`}` : "";
  setHtml("#svcGrid", capList("svc", svcs.map((g) => `<button class="svc-tile ${g.state}" data-svc="${esc(g.container)}"
      title="${esc([g.container, ...g.parts.map((p) => `${p.name}: ${p.state === "ok" ? "ok" : p.why}`)].join(" · "))}">
      <span class="dot ${g.state === "ok" ? "ok" : g.state === "warn" ? "warn" : "bad"}"></span>
      <span class="svc-t"><b>${esc(g.title)}</b><small>${esc(g.why || `stabil · seit ${sinceTxt(g.since)}`)}</small></span></button>`),
    "weitere Dienste", matchMedia("(min-width: 760px)").matches ? 10 : 6, 0)
    || `<p class="dim small">Keine laufenden Dienste.</p>`);


  // Jellyfin
  const jf = s.jellyfin || {};
  $("#jfDot").className = "dot " + (jf.online ? "ok" : "bad");
  $("#jfState").textContent = jf.online ? "Online" : "Offline";
  const jg = state.services.find((g) => g.container === "jellyfin");
  $("#jfMeta").textContent = [jg ? (jg.state === "ok" ? `stabil · seit ${sinceTxt(jg.since)}` : jg.why) : "", jf.version ? `v${jf.version}` : ""].filter(Boolean).join(" · ");
  const n = (jf.sessions || []).length;
  $("#jfInfo").textContent = !jf.online ? "offline" : jf.configured === false ? "online · kein API-Key" : n ? `${n} Stream${n > 1 ? "s" : ""} aktiv` : "online · keine Streams";
  $("#streams").innerHTML = capList("jf", (jf.sessions || []).map((x) => `
    <div class="stream" data-sid="${esc(x.id)}" data-user="${esc(x.user)}" data-title="${esc(x.title)}"><div class="t">
      <span>${ic(x.paused ? "pause" : "play")}</span><span class="u">${esc(x.user)}</span>
      <span class="ti">${esc(x.title)}</span>
      <span class="m ${x.method === "Transcode" ? "tr" : ""}">${esc(x.method === "DirectPlay" ? "Direct" : x.method === "DirectStream" ? "Stream" : x.method)}</span>
    </div><div class="dim small">${esc(x.device)}${x.client ? " · " + esc(x.client) : ""}</div>
    ${x.progress != null ? `<div class="pg" style="width:${Number(x.progress)}%"></div>` : ""}</div>`), "weitere", WATCH_MAX, 0);

  // Speicher
  const d = s.drives || [];
  const tot = d.reduce((a, x) => a + x.total, 0), free = d.reduce((a, x) => a + x.free, 0);
  const used = pct(tot - free, tot);
  for (const sfx of ["", "2"]) {
    $("#drvCount" + sfx).textContent = d.length === 1 ? "1 Laufwerk" : `${d.length} Laufwerke`;
    $("#drvFree" + sfx).textContent = `${bytes(free)} frei von ${bytes(tot)}`;
    $("#drvBar" + sfx).style.width = used + "%";
    $("#drvBar" + sfx).parentElement.className = "bar big-bar " + level(used);
  }
  const io = `IO ↓${rate(s.io.read)} ↑${rate(s.io.write)}`;
  $("#ioSum").textContent = io;
  $("#ioDetail").textContent = io;
  const fill = d.map((x) => ({ ...x, p: pct(x.total - x.free, x.total) }));
  const crit = fill.filter((x) => x.p >= 90), warn = fill.filter((x) => x.p >= 75 && x.p < 90);
  $("#drvWarn").innerHTML = [
    ...crit.map((x) => `<span class="chip bad">${esc(x.name)} ${Math.round(x.p)}%</span>`),
    warn.length ? `<span class="chip warn">${warn.length}× über 75 %</span>` : "",
    !crit.length && !warn.length ? `<span class="chip">alle Laufwerke unter 75 %</span>` : "",
  ].join("");
  $("#drvList").innerHTML = d.map((x) => {
    const p = pct(x.total - x.free, x.total);
    return `<div class="drive ${level(p)}" data-mount="${esc(x.mount)}" title="${esc(x.mount)} (${esc(x.dev)}, ${esc(x.fs)})">
      <span class="n">${x.health ? `<span class="dot ${x.health === "ok" ? "ok" : x.health}" title="SMART: ${x.health}"></span> ` : ""}${esc(x.name)}</span><span class="f">${bytes(x.free)}</span>
      <div class="bar ${level(p)}"><i style="width:${p.toFixed(1)}%"></i></div></div>`;
  }).join("");

  renderNewDrives(s.unmounted);
  state.updatesAvailable = s.updates_available;

  // System
  $("#cpuTemp").textContent = s.cpu_temp != null ? `${de(s.cpu_temp, 1)} °C` : "";
  $("#cores").innerHTML = s.cores.map((c, i) => `<div class="core"><div class="cb"><i style="height:${c}%"></i></div>${i}</div>`).join("");
  $("#sysInfo").innerHTML = kv([
    ["Modell", s.cpu_model], ["Auslastung", `${de(s.cpu, 1)} %`], ["Load", s.load.map((l) => de(l, 2)).join(" / ")],
    ["RAM", `${bytes(m.used)} / ${bytes(m.total)}`], ["Swap", `${bytes(m.swap_used)} / ${bytes(m.swap_total)}`],
    ["Kernel", s.kernel], ["Laufzeit", uptime(s.uptime)],
  ]);
  $("#gpuCard").hidden = !g;
  $("#cpuCard").classList.toggle("span2", !g);
  $("#gpuInfo").innerHTML = g ? kv([
    ["Modell", g.name], ["Auslastung", `${de(g.util)} %`], ["VRAM", `${de(g.mem_used)} / ${de(g.mem_total)} MiB`],
    ["Temperatur", `${de(g.temp)} °C`], ["Leistung", `${de(g.power, 1)} W`], ["Lüfter", g.fan != null ? `${de(g.fan)} %` : "—"],
  ]) : `<span>Status</span><span>nicht gefunden</span>`;
}
const kv = (rows) => rows.map(([k, v]) => `<span>${esc(k)}</span><span title="${esc(v)}">${esc(v)}</span>`).join("");

// ------------------------------------------------------------ Docker
async function loadDocker() {
  if (areaOff("docker")) return;
  let r;
  try { r = await api("/api/docker"); } catch { return; }
  state.docker = r.containers || [];
  const run = state.docker.filter((c) => c.state === "running");
  const stopped = state.docker.filter((c) => c.state !== "running");
  const unhealthy = run.filter((c) => c.health === "unhealthy");
  const ups = state.docker.filter((c) => c.update).length;
  $("#dkCount").textContent = `${run.length}/${state.docker.length} laufen`;
  renderDocker();
}

function renderDocker() {
  const q = state.search.toLowerCase();
  const list = state.docker.filter((c) =>
    (state.filter === "all" || (state.filter === "running") === (c.state === "running")) &&
    (!q || c.name.toLowerCase().includes(q) || c.image.toLowerCase().includes(q)));
  $("#dkList").innerHTML = list.length ? list.map((c) => {
    const on = c.state === "running";
    const dot = !on ? "bad" : c.health === "unhealthy" ? "bad" : c.health === "starting" ? "warn" : "ok";
    const b = state.busy.has(c.name) ? "busy" : "";
    return `<div class="ct" data-name="${esc(c.name)}">
      <div class="ct-head"><span class="dot ${dot}"></span><span class="ct-name">${esc(c.name)}</span>
        ${c.protected ? `<span class="lock" title="Geschützt: Stoppen nur mit 2FA-Code">${ic("lock")}</span>` : ""}
        ${c.update ? `<span class="badge" title="Neues Image verfügbar">Update</span>` : ""}
        <span class="ct-res">${on && c.cpu ? `${esc(c.cpu)} · ${esc(c.mem)}` : ""}</span></div>
      <div class="ct-img">${esc(c.image)}</div>
      <div class="ct-status">${esc(c.status)}</div>
      <div class="ct-btns">
        <button class="btn go ${b}" data-act="start" ${on ? "disabled" : ""}>${ic("play")} Start</button>
        <button class="btn stop ${b}" data-act="stop" ${on ? "" : "disabled"}>${ic("stop")} Stop</button>
        <button class="btn re ${b}" data-act="restart" ${on ? "" : "disabled"}>${ic("rotate")} Neu</button>
        <button class="btn" data-act="more">⋯ Mehr</button>
      </div></div>`;
  }).join("") : `<p class="dim">Keine Container gefunden.</p>`;
}

$("#dkSearch").addEventListener("input", (e) => { state.search = e.target.value; renderDocker(); });
$("#dkFilter").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  state.filter = b.dataset.f;
  $$("#dkFilter button").forEach((x) => x.classList.toggle("active", x === b));
  renderDocker();
});

const ACT = { start: "starten", stop: "stoppen", restart: "neu starten" };
$("#dkList").addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-act]");
  if (!b) return;
  const card = b.closest(".ct"), name = card.dataset.name, act = b.dataset.act;
  const c = state.docker.find((x) => x.name === name);
  if (act === "more") return containerMenu(c);
  let code;
  if (c?.protected && act !== "start") {
    code = await ask({
      title: `${name} ${ACT[act]}?`, danger: true, code: true, ok: ACT[act],
      text: "Achtung: Dieser Container ist geschützt (z. B. der Cloudflare-Tunnel). Wenn er stoppt, kommst du von außen nicht mehr aufs Dashboard!",
    });
    if (code === null) return;
  } else if (act !== "start") {
    const ok = await ask({ title: `${name} ${ACT[act]}?`, text: `Container „${name}“ wirklich ${ACT[act]}?`, ok: ACT[act], danger: act === "stop" });
    if (ok === null) return;
  }
  state.busy.add(name);
  renderDocker();
  try {
    await api(`/api/docker/${encodeURIComponent(name)}/${act}`, { method: "POST", body: code ? { code } : {} });
    toast(`✓ ${name}: ${ACT[act]} erledigt`);
  } catch (err) {
    toast(`${name}: ${err.message}`, true);
  }
  state.busy.delete(name);
  loadDocker();
});

// Logs
async function openLogs(name) {
  state.logName = name;
  $("#logTitle").textContent = `Logs · ${name}`;
  $("#logText").textContent = "Lade …";
  $("#logs").hidden = false;
  try {
    const r = await api(`/api/docker/${encodeURIComponent(name)}/logs?tail=500`);
    const pre = $("#logText");
    pre.textContent = r.logs || "(keine Ausgabe)";
    pre.scrollTop = pre.scrollHeight;
  } catch (err) {
    $("#logText").textContent = err.message;
  }
}
$("#logClose").addEventListener("click", () => ($("#logs").hidden = true));
$("#logReload").addEventListener("click", () => openLogs(state.logName));

// ------------------------------------------------------------ Dialog
function ask({ title, text, ok = "OK", danger = false, code = false, input = null, checks = null }) {
  return new Promise((resolve) => {
    $("#mTitle").textContent = title;
    $("#mText").textContent = text;
    $("#mOk").textContent = ok.charAt(0).toUpperCase() + ok.slice(1);
    $("#mOk").className = "btn " + (danger ? "danger" : "primary");
    $("#mCode").hidden = !code;
    $("#mCode").value = "";
    $("#mInput").hidden = input === null;
    $("#mInput").value = input ?? "";
    $("#mChecks").innerHTML = (checks || []).map((c, i) =>
      `<label class="check"><input type="checkbox" data-i="${i}" ${c.checked ? "checked" : ""}> ${esc(c.label)}</label>`).join("");
    if (input !== null) setTimeout(() => { const el = $("#mInput"); el.focus(); el.setSelectionRange(0, el.value.lastIndexOf(".") > 0 ? el.value.lastIndexOf(".") : el.value.length); }, 50);
    $("#mError").textContent = "";
    $("#modal").hidden = false;
    if (code) setTimeout(() => $("#mCode").focus(), 50);
    const done = (v) => { $("#modal").hidden = true; form.onsubmit = null; $("#mCancel").onclick = null; resolve(v); };
    const form = $("#modalForm");
    form.onsubmit = (e) => {
      e.preventDefault();
      if (input !== null) { const v = $("#mInput").value.trim(); if (!v) return; return done(v); }
      if (checks) return done($$("#mChecks input").map((x) => x.checked));
      if (!code) return done(true);
      const v = $("#mCode").value.replace(/\D/g, "");
      if (v.length !== 6) { $("#mError").textContent = "Bitte den 6-stelligen Code eingeben."; return; }
      done(v);
    };
    $("#mCancel").onclick = () => done(null);
  });
}

// ------------------------------------------------------------ Server
async function power(action) {
  const label = action === "reboot" ? "neu starten" : "herunterfahren";
  const code = await ask({
    title: `Server ${label}?`, danger: true, code: true, ok: label,
    text: action === "reboot"
      ? "Der Server startet neu. Alle Container und Streams werden kurz unterbrochen (ca. 1–3 Minuten)."
      : "Der Server wird AUSGESCHALTET. Danach kannst du ihn von hier aus NICHT wieder einschalten – nur direkt am Gerät!",
  });
  if (code === null) return;
  try {
    await api(`/api/power/${action}`, { method: "POST", body: { code } });
  } catch (err) {
    return toast(err.message, true);
  }
  state.timers.forEach(clearInterval);
  $("#overlay").hidden = false;
  if (action === "poweroff") {
    $("#overlayText").textContent = "Server wird heruntergefahren … Du kannst dieses Fenster schließen.";
    return;
  }
  $("#overlayText").textContent = "Server startet neu … Diese Seite verbindet sich automatisch wieder.";
  await new Promise((r) => setTimeout(r, 20000));
  const wait = setInterval(async () => {
    try {
      const r = await fetch("/api/me", { credentials: "same-origin" });
      if (r.status === 200 || r.status === 401) { clearInterval(wait); $("#overlay").hidden = true; init(); }
    } catch { /* noch nicht da */ }
  }, 4000);
}
$("#btnReboot").addEventListener("click", () => power("reboot"));
$("#btnShutdown").addEventListener("click", () => power("poweroff"));

// ------------------------------------------------------------ Bereiche ein-/ausschalten + Akku
function renderBattery(b) {
  $("#batCard").hidden = !b;
  if (!b) return;
  const st = { Charging: "lädt", Discharging: "entlädt", Full: "voll", "Not charging": "am Netz, lädt nicht" }[b.status] || b.status || "–";
  $("#batBar").style.width = b.pct + "%";
  $("#batBar").parentElement.className = "bar big-bar " + (b.pct <= 10 ? "bad" : b.pct <= 25 ? "warn" : "");
  $("#batInfo").innerHTML = kv([["Stand", `${b.pct} %`], ["Zustand", st], ["Leistung", b.watt != null ? `${de(b.watt, 1)} W` : "–"],
    ["Akku-Gesundheit", b.health != null ? `${b.health} %` : "–"], ["Ladezyklen", b.cycles || "–"]]);
}
async function loadAreas() {
  try { renderAreas((await api("/api/areas")).areas); } catch { /* egal */ }
}
function renderAreas(list) {
  state.areas = list;
  $("#areaSum").textContent = `${list.filter((a) => a.on).length} von ${list.length} an`;
  setHtml("#areaList", list.map((a) => `<button class="area ${a.on ? "on" : ""}" role="switch" aria-checked="${a.on}" data-area-key="${esc(a.key)}" ${a.missing && !a.on ? "disabled" : ""}>
    ${ic(a.icon)}<span class="area-t"><b>${esc(a.name)}</b><small>${esc(a.missing && !a.on ? a.missing : a.text)}</small></span><i class="sw"></i></button>`).join(""));
}
$("#areaList").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-area-key]");
  const a = b && (state.areas || []).find((x) => x.key === b.dataset.areaKey);
  if (!a || b.classList.contains("busy")) return;
  b.classList.add("busy");
  try {
    const r = await api("/api/areas", { method: "POST", body: { areas: { [a.key]: !a.on } } });
    for (const x of r.areas) document.body.classList.toggle("no-" + x.key, !x.on);
    if (areaOff("find")) $("#dlSwitch [data-p=dl]").click();      // sonst bliebe „Entdecken“ offen und leer
    renderAreas(r.areas);
    toast(`✓ ${a.name} ${a.on ? "ausgeschaltet" : "eingeschaltet"}`);
    loadStats(); loadDocker(); loadBackup(); loadRC();
  } catch (err) { if (!err.cancelled) toast(err.message, true); }
  b.classList.remove("busy");
});

async function loadAudit() {
  try {
    const r = await api("/api/audit");
    $("#audit").innerHTML = r.lines.length
      ? r.lines.map((l) => `<div class="${/FEHLER|falsch|gesperrt/.test(l) ? "bad" : ""}">${esc(l)}</div>`).join("")
      : "<div>Noch keine Einträge.</div>";
  } catch { /* egal */ }
}

// ------------------------------------------------------------ Auswahlmenü
function sheet(title, actions) {
  return new Promise((resolve) => {
    $("#sTitle").textContent = title;
    $("#sBtns").innerHTML = actions.map((a, i) => `<button class="btn ${a.cls || ""}" data-i="${i}">${a.icon ? ic(a.icon) + " " : ""}${esc(a.label)}</button>`).join("");
    $("#sheet").hidden = false;
    const done = (v) => { $("#sheet").hidden = true; resolve(v); };
    $("#sBtns").onclick = (e) => { const b = e.target.closest("button"); if (b) done(actions[b.dataset.i].key); };
    $("#sCancel").onclick = () => done(null);
    $("#sheet").onclick = (e) => { if (e.target.id === "sheet") done(null); };
  });
}

// ------------------------------------------------------------ Docker: Menü, Löschen, Aktualisieren
async function containerMenu(c) {
  const key = await sheet(c.name, [
    { key: "logs", icon: "filetext", label: "Logs ansehen" },
    ...(c.compose ? [{ key: "update", icon: "download", label: c.update ? "Jetzt aktualisieren (neue Version da!)" : "Aktualisieren (neues Image laden)" }] : []),
    { key: "remove", icon: "trash", label: "Container löschen", cls: "danger" },
  ]);
  if (key === "logs") return openLogs(c.name);
  if (key === "update") {
    if (await ask({ title: `${c.name} aktualisieren?`, ok: "aktualisieren", text: "Lädt das neueste Image und startet den Container damit neu. Einstellungen und Daten bleiben erhalten." }) === null) return;
    return startJob(`/api/docker/${encodeURIComponent(c.name)}/update`, {});
  }
  if (key === "remove") {
    const opts = await ask({
      title: `${c.name} löschen?`, danger: true, ok: "löschen",
      text: "Der Container wird gestoppt und entfernt. Deine Ordner auf den Festplatten (z. B. /DATA/AppData) bleiben erhalten.",
      checks: [{ label: "Image ebenfalls löschen (spart Platz)", checked: true }, { label: "Anonyme Docker-Volumes mitlöschen", checked: false }],
    });
    if (opts === null) return;
    let code;
    if (c.protected) {
      code = await ask({ title: "Geschützter Container", danger: true, code: true, ok: "löschen", text: `„${c.name}“ ist geschützt. Ohne ihn ist das Dashboard von außen nicht mehr erreichbar! Zum Bestätigen einen frischen 2FA-Code eingeben.` });
      if (code === null) return;
    }
    return startJob(`/api/docker/${encodeURIComponent(c.name)}/remove`, { image: opts[0], volumes: opts[1], code });
  }
}

// ------------------------------------------------------------ Neuer Container
$("#dkNew").addEventListener("click", () => { $("#cError").textContent = ""; $("#create").hidden = false; });
$("#cClose").addEventListener("click", () => ($("#create").hidden = true));
$("#cMode").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  $$("#cMode button").forEach((x) => x.classList.toggle("active", x === b));
  $("#cSimple").hidden = b.dataset.m !== "simple";
  $("#cCompose").hidden = b.dataset.m !== "compose";
});
// Name aus dem Image vorschlagen
$("#cSimple [name=image]").addEventListener("change", (e) => {
  const n = $("#cSimple [name=name]");
  if (!n.value) n.value = e.target.value.split("/").pop().split(/[:@]/)[0].replace(/[^A-Za-z0-9_.-]/g, "");
});
for (const id of ["#cSimple", "#cCompose"]) {
  $(id).addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = new FormData(e.target), body = Object.fromEntries(f);
    body.lsio = f.has("lsio");
    body.gpu = f.has("gpu");
    $("#cError").textContent = "";
    const ok = await startJob(id === "#cSimple" ? "/api/docker/create" : "/api/docker/compose", body, (err) => ($("#cError").textContent = err));
    if (ok) { $("#create").hidden = true; e.target.reset(); }
  });
}

// ------------------------------------------------------------ Aufgaben (Hintergrund-Jobs)
async function startJob(path, body, onError) {
  try {
    const r = await api(path, { method: "POST", body });
    openJob(r.job);
    return true;
  } catch (err) {
    if (!err.cancelled) (onError || ((m) => toast(m, true)))(err.message);
    return false;
  }
}

function openJob(id) {
  clearInterval(state.jobTimer);
  $("#jobTitle").textContent = "Aufgabe";
  $("#jobLog").textContent = "";
  $("#jobStatus").textContent = "";
  sortJobMode(false);
  $("#job").hidden = false;
  let since = 0;
  const poll = async () => {
    let j;
    try { j = await api(`/api/jobs/${id}?since=${since}`); } catch { return; }
    $("#jobTitle").textContent = j.title;
    const pre = $("#jobLog"), atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
    if (j.log.length) pre.textContent += j.log.join("\n") + "\n";
    since = j.lines;
    if (atEnd) pre.scrollTop = pre.scrollHeight;
    if (j.progress) renderSortJob(j);
    $("#jobStatus").innerHTML = j.status === "running" ? `<span class="dot warn"></span> läuft …`
      : j.status === "ok" ? `<span class="c-green">✓ erfolgreich</span>` : `<span class="c-red">✗ fehlgeschlagen – siehe Ausgabe</span>`;
    if (j.status !== "running") {
      clearInterval(state.jobTimer);
      toast(`${j.title}: ${j.status === "ok" ? "erledigt ✓" : "fehlgeschlagen"}`, j.status !== "ok");
      loadDocker();
      if (state.files && !state.files.search) loadFiles(state.files.path, false);
      if (state.fbReload) { state.fbReload = false; loadFinished(); }
      loadJobs();
    }
  };
  poll();
  state.jobTimer = setInterval(poll, 1000);
}
$("#jobClose").addEventListener("click", () => { clearInterval(state.jobTimer); $("#job").hidden = true; });

// --- Einsortieren: eigene Ansicht mit Cover, Prozent-Ring, Schritten und Dateiliste statt Terminal-Ausgabe
const SJ_PHASES = { shrink: ["zap", "Verkleinern (H.265)"], move: ["folder", "Umbenennen & verschieben"], cleanup: ["broom", "Download-Ordner aufräumen"] };
function sortJobMode(on) {
  $("#jobCard").classList.toggle("sort-card", on);
  $("#jobHead").hidden = $("#jobStatus").hidden = on;
  $("#jobNice").hidden = !on;
  $("#jobLog").hidden = on;
  if (!on) {
    $("#jobNice").innerHTML = "";
    $("#jobCard").classList.remove("with-log");
    state.sortJob = null;
  }
}
function renderSortJob(j) {
  const p = j.progress, nice = $("#jobNice");
  if (state.sortJob !== j.id) {
    // Gerüst nur einmal bauen (sonst lädt das Cover bei jedem Abfragen neu)
    sortJobMode(true);
    state.sortJob = j.id;
    const name = prettyName(j.title.replace(/^Einsortieren: /, ""));
    // Cover direkt über die TMDB-ID aus der Vorschau – der Download-Ordner verschwindet ja gerade
    const poster = p.tmdb ? `<div class="fb-poster">${ic(p.kind === "tv" ? "tv" : "film")}<img alt="" src="/api/dl/poster?${new URLSearchParams({ id: p.tmdb, kind: p.kind })}"></div>`
      : posterHtml({ path: p.src }, p.kind);
    nice.innerHTML = `<div class="sj-head">${poster}
        <div class="sj-ttl"><span class="sj-pill" id="sjPill"><i></i><span></span></span><h3>${esc(name)}</h3>
          <div class="small dim">${ic("arrow")} ${esc(baseName(p.target))} <span class="sj-drive">${esc(p.dest.split("/")[3] || "")}</span></div></div>
        <button class="btn ghost sm" type="button" data-sj="close" title="Schließen – läuft im Hintergrund weiter">${ic("x")}</button></div>
      <div class="sj-main">
        <div class="sj-ring"><svg viewBox="0 0 120 120"><defs><linearGradient id="sjGrad" x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stop-color="var(--cyan)"/><stop offset="1" stop-color="var(--green)"/></linearGradient></defs>
          <circle class="track" cx="60" cy="60" r="52"/><circle class="val" id="sjArc" cx="60" cy="60" r="52" stroke-dasharray="326.7" stroke-dashoffset="326.7"/></svg>
          <div class="sj-pct" id="sjPct"></div></div>
        <div class="sj-now"><div class="sj-label" id="sjLabel"></div><div class="sj-file" id="sjFile"></div><div class="sj-stats" id="sjStats"></div>
          <div class="bar sj-bar"><i id="sjBar"></i></div></div></div>
      <div class="sj-steps" id="sjSteps"></div>
      <div class="sj-files" id="sjFiles"></div>
      <div id="sjEnd"></div>
      <button class="sj-more" type="button" data-sj="log">${ic("file")} <span>Details anzeigen</span></button>`;
    wirePosters(nice);
  }
  state.sortTarget = p.target;
  const running = j.status === "running", ok = j.status === "ok";
  const files = p.files || [], cur = files.find((f) => f.state === "run");
  const pct = p.total ? Math.min(100, (100 * p.done) / p.total) : 0;
  const phaseIdx = p.phases.indexOf(p.phase);
  // Kopf-Pille
  const pill = $("#sjPill");
  pill.className = `sj-pill ${running ? "run" : ok ? "ok" : "bad"}`;
  pill.lastElementChild.textContent = running ? "Wird einsortiert …" : ok ? "Fertig einsortiert" : "Fehlgeschlagen";
  // Ring + aktuelle Datei
  const shown = p.phase === "shrink" && running ? (p.spct || 0) : p.phase === "move" && running ? pct : ok || p.phase !== "move" ? 100 : pct;
  $("#sjArc").style.strokeDashoffset = 326.7 * (1 - shown / 100);
  $("#sjArc").classList.toggle("bad", !running && !ok);
  $("#sjPct").innerHTML = !running && ok ? ic("check") : !running ? ic("alert") : `${Math.floor(shown)}<small>%</small>`;
  const left = p.speed > 0 ? (p.total - p.done) / p.speed : 0;
  let label, file = "", stats = "", bar = pct;
  if (p.phase === "shrink" && running) {
    label = "Verkleinern über die Grafikkarte …";
    file = p.sname || "";
    stats = `${Math.floor(p.spct || 0)} %${p.sspeed ? ` · ${p.sspeed}` : ""}${p.seta ? ` · noch ca. ${dur(p.seta)}` : ""} · erst danach sieht Jellyfin die Datei`;
    bar = p.spct || 0;
  } else if (p.phase === "move" && running) {
    label = cur ? `Datei ${files.indexOf(cur) + 1} von ${files.length}` : "Vorbereiten …";
    file = cur ? cur.name : "";
    stats = cur && !cur.done ? `${bytes(cur.size)} · wird verschoben …`
      : cur ? `${bytes(cur.done)} von ${bytes(cur.size)} · ${Math.floor((100 * cur.done) / Math.max(1, cur.size))} %` : "";
    if (p.speed > 0) stats += ` · ${bytes(p.speed)}/s · noch ca. ${dur(left)}`;
  } else if (running) {
    label = SJ_PHASES[p.phase][1] + " …";
    file = "Reste vom Download werden entfernt";
    stats = lastLine() || "";
    bar = null;
  } else {
    const n = files.filter((f) => f.state === "ok").length, skip = files.filter((f) => f.state === "skip").length;
    label = ok ? "Alles erledigt" : "Da ist etwas schiefgegangen";
    file = ok ? `${n} Datei${n === 1 ? "" : "en"} einsortiert${skip ? `, ${skip} übersprungen (gab es schon)` : ""}` : lastLine() || "Fehler";
    stats = `${bytes(p.total)} · Dauer ${dur((j.ended || Date.now() / 1000) - j.started)}`;
  }
  $("#sjLabel").textContent = label;
  $("#sjFile").textContent = file;
  $("#sjFile").title = file;
  $("#sjStats").textContent = stats;
  $("#sjBar").parentElement.classList.toggle("indet", bar === null);
  $("#sjBar").style.width = bar === null ? "" : `${ok ? 100 : bar}%`;
  // Schritte
  setHtml("#sjSteps", p.phases.map((ph, i) => {
    const st = ok || i < phaseIdx ? "ok" : i > phaseIdx ? "wait" : running ? "run" : "bad";
    return `<div class="sj-step ${st}"><span class="sj-ico">${st === "ok" ? ic("check") : st === "bad" ? ic("x") : st === "run" ? "<b></b>" : ic(SJ_PHASES[ph][0])}</span>${esc(SJ_PHASES[ph][1])}</div>`;
  }).join(""));
  // Dateien
  setHtml("#sjFiles", files.map((f) => {
    const fp = f.size ? Math.floor((100 * f.done) / f.size) : 0;
    const right = f.state === "ok" ? (f.fast ? "sofort" : bytes(f.size)) : f.state === "skip" ? "gibt es schon" : f.state === "run" ? (f.done ? `${fp} %` : "läuft …") : bytes(f.size);
    return `<div class="sj-f ${f.state}"><span class="sj-ico">${f.state === "ok" ? ic("check") : f.state === "skip" ? ic("copy") : f.state === "run" ? "<b></b>" : ic(/\.(srt|ass|sub|idx|ssa|vtt)$/i.test(f.name) ? "file" : p.kind === "tv" ? "tv" : "film")}</span>
      <span class="sj-fn" title="${esc(f.name)}">${esc(f.name)}<small>${esc(f.dir.replace(p.dest + "/", ""))}</small></span><span class="sj-fr">${right}</span>
      ${f.state === "run" && f.done ? `<span class="sj-fbar" style="width:${fp}%"></span>` : ""}</div>`;
  }).join(""));
  setHtml("#sjEnd", running ? "" : ok
    ? `<div class="sj-done">${ic("sparkle")} Liegt jetzt in <b>${esc(baseName(p.target))}</b> auf ${esc(p.dest.split("/")[3] || "")}.${p.jellyfin ? `<small>${ic("library")} Jellyfin wird im Hintergrund informiert – in 1–3 Minuten ist es dort zu sehen.</small>` : ""}</div>
       <div class="sj-btns"><button class="btn" type="button" data-sj="open">${ic("folder")} Ordner öffnen</button><button class="btn primary" type="button" data-sj="close">${ic("check")} Schließen</button></div>`
    : `<div class="fb-unsure"><b>${ic("alert")} Das Einsortieren hat nicht geklappt.</b><span class="small">Bereits verschobene Dateien bleiben am neuen Ort, der Rest liegt noch im Download-Ordner. Unter „Details“ steht, was passiert ist.</span></div>`);
  if (!running && !ok && $("#jobLog").hidden) toggleSortLog(true);
}
function lastLine() {
  const l = $("#jobLog").textContent.trim().split("\n").filter((x) => !/^[✓✗] /.test(x));
  return l[l.length - 1];
}
function toggleSortLog(show) {
  $("#jobLog").hidden = !show;
  $("#jobCard").classList.toggle("with-log", show);
  $('[data-sj="log"] span').textContent = show ? "Details ausblenden" : "Details anzeigen";
  if (show) $("#jobLog").scrollTop = $("#jobLog").scrollHeight;
}
function dur(s) {
  s = Math.max(0, Math.round(s));
  return s < 60 ? `${s} s` : s < 3600 ? `${Math.floor(s / 60)} min ${s % 60 ? `${s % 60} s` : ""}`.trim() : `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
}
$("#jobNice").addEventListener("click", (e) => {
  const b = e.target.closest("[data-sj]");
  if (!b) return;
  if (b.dataset.sj === "close") $("#jobClose").click();
  if (b.dataset.sj === "log") toggleSortLog($("#jobLog").hidden);
  if (b.dataset.sj === "open") {
    $("#jobClose").click();
    setTab("files");
    loadFiles(state.sortTarget);
  }
});

async function loadJobs() {
  try {
    const r = await api("/api/jobs");
    $("#jobList").innerHTML = r.jobs.length ? r.jobs.map((j) => `<div class="j" data-job="${esc(j.id)}">
      <span class="dot ${j.status === "ok" ? "ok" : j.status === "error" ? "bad" : "warn"}"></span>
      <span>${esc(j.title)}</span><span class="dim mono">${new Date(j.started * 1000).toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" })}</span></div>`).join("")
      : `<div class="dim">Noch keine Aufgaben.</div>`;
  } catch { /* egal */ }
}
$("#jobList").addEventListener("click", (e) => { const j = e.target.closest("[data-job]"); if (j) openJob(j.dataset.job); });

// ------------------------------------------------------------ Dateien (Explorer wie unter Windows)
const PREVIEW = /\.(jpe?g|png|gif|webp|bmp|svg|mp4|webm|m4v|mov|mkv|mp3|m4a|flac|ogg|wav|opus|pdf|txt|log|nfo|srt|md|conf|ini|ya?ml|json)$/i;
const IMG = /\.(jpe?g|png|gif|webp|bmp|svg)$/i;
const TOUCH = matchMedia("(hover: none)").matches;
function fileIcon(it) {
  const n = it.name.toLowerCase();
  const k = it.dir ? (it.mount ? "drive" : "dir")
    : /\.(mkv|mp4|avi|mov|m4v|webm|ts|wmv)$/.test(n) ? "film"
    : /\.(mp3|flac|m4a|ogg|wav|opus|aac)$/.test(n) ? "music"
    : /\.(jpe?g|png|gif|webp|bmp|svg|heic)$/.test(n) ? "image"
    : /\.(zip|rar|7z|tar|gz|xz|bz2)$/.test(n) ? "archive"
    : /\.(pdf|srt|ass|sub|nfo|txt|log|md)$/.test(n) ? "filetext" : "file";
  return `<span class="fk fk-${k}">${ic(k)}</span>`;
}
function fileType(it) {
  if (it.mount) return "Laufwerk";
  if (it.dir) return "Dateiordner";
  const m = it.name.match(/\.([^.]{1,8})$/);
  return m ? m[1].toUpperCase() + "-Datei" : "Datei";
}
const joinPath = (dir, name) => (dir.endsWith("/") ? dir : dir + "/") + name;
const baseName = (p) => p.split("/").pop();
const dirName = (p) => p.slice(0, p.lastIndexOf("/")) || "/";
const dlUrl = (path, inline = false) => `/api/files/download?path=${encodeURIComponent(path)}${inline ? "&inline=1" : ""}`;
const fmtDate = (t) => (t ? new Date(t * 1000).toLocaleString("de-DE", { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "");

Object.assign(state, {
  fhist: [], fpos: -1, fsel: new Set(), fanchor: null, clip: null, drives: [],
  fsort: { key: "name", dir: 1 }, fview: "details",
});
try { state.fview = localStorage.getItem("nma_fview") || "details"; } catch { /* egal */ }

// Laufwerk (oder Freigabe), auf dem ein Pfad liegt – für Adressleiste, Seitenleiste und Verschieben/Kopieren
function driveOf(path) {
  return state.drives.filter((d) => path === d.path || path.startsWith(d.path + "/")).sort((a, b) => b.path.length - a.path.length)[0];
}
async function loadDrives() {
  if (areaOff("files")) return;
  try { state.drives = (await api("/api/files/drives")).drives; } catch { /* egal */ }
}

// Platte dazugekommen oder weg → Laufwerke neu holen, ohne den geöffneten Ordner anzufassen
async function refreshDrives() {
  const key = () => state.drives.map((d) => d.path).join("|"), before = key();
  await loadDrives();
  if (!state.files || key() === before) return;
  if (state.files.pc) renderFiles(); else { renderSide(); renderCrumbs(); }
}

// path leer/null = „Dieser PC“
async function loadFiles(path, push = true) {
  if (areaOff("files")) return;
  try {
    if (!state.drives.length) await loadDrives();
    let r;
    if (!path) { await loadDrives(); r = { pc: true, path: "", items: [] }; }
    else r = { ...(await api(`/api/files?path=${encodeURIComponent(path)}`)) };
    if (!r.pc) r.items = r.items.map((it) => ({ ...it, path: joinPath(r.path, it.name) }));
    const same = state.files && state.files.path === r.path;
    state.files = r;
    if (!same) { state.fsel = new Set(); state.fanchor = null; $("#fSearch").value = ""; }
    else state.fsel = new Set([...state.fsel].filter((p) => r.items.some((i) => i.path === p)));
    if (push && !same) {
      state.fhist = state.fhist.slice(0, state.fpos + 1);
      state.fhist.push(r.path);
      state.fpos = state.fhist.length - 1;
    }
    renderFiles();
  } catch (err) {
    toast(err.message, true);
  }
}
const goBack = () => {
  if (state.files?.search) return loadFiles(state.fhist[state.fpos] ?? "", false);   // aus der Suche zurück zum Ordner
  if (state.fpos > 0) loadFiles(state.fhist[--state.fpos], false);
};
const goFwd = () => { if (state.fpos < state.fhist.length - 1) loadFiles(state.fhist[++state.fpos], false); };
const goUp = () => { const f = state.files; if (f && !f.pc) loadFiles(f.parent || ""); };

function visibleItems() {
  const f = state.files;
  if (!f || f.pc) return [];
  const q = ($("#fSearch").value || "").toLowerCase();
  const { key, dir } = state.fsort;
  const val = (it) => (key === "size" ? it.size : key === "mtime" ? it.mtime || 0 : key === "type" ? fileType(it) : it.name.toLowerCase());
  return f.items.filter((it) => !q || it.name.toLowerCase().includes(q)).sort((a, b) => {
    if (a.dir !== b.dir) return a.dir ? -1 : 1;                  // Ordner immer zuerst, wie im Explorer
    const x = val(a), y = val(b);
    return (x < y ? -1 : x > y ? 1 : a.name.localeCompare(b.name, "de")) * dir;
  });
}

function driveBar(d) {
  const p = pct(d.total - d.free, d.total);
  return `<div class="bar ${level(p)}"><i style="width:${p.toFixed(1)}%"></i></div>`;
}

function renderSide() {
  const f = state.files, cur = f?.path || "";
  const act = (p) => (p === "" ? cur === "" : driveOf(cur)?.path === p) ? "active" : "";
  $("#fSide").innerHTML = `<button class="ex-sitem ${act("")}" data-path="">${ic("monitor")} <span>Dieser PC</span></button>` +
    state.drives.map((d) => `<button class="ex-sitem ${act(d.path)}" data-path="${esc(d.path)}" data-drop="${esc(d.path)}" title="${esc(d.path)}">
      ${fileIcon({ name: "", dir: true, mount: !d.folder })} <span>${esc(d.name)}</span>${driveBar(d)}</button>`).join("");
}

function renderCrumbs() {
  const f = state.files;
  let html = `<button data-path="">${ic("monitor")} Dieser PC</button>`;
  if (!f.pc && !f.search) {
    const d = driveOf(f.path);
    const base = d ? d.path : "";
    let acc = base;
    if (d) html += `<span>›</span><button data-path="${esc(d.path)}" data-drop="${esc(d.path)}">${esc(d.name)}</button>`;
    for (const part of f.path.slice(base.length).split("/").filter(Boolean)) {
      acc = joinPath(acc || "/", part);
      html += `<span>›</span><button data-path="${esc(acc)}" data-drop="${esc(acc)}">${esc(part)}</button>`;
    }
  }
  if (f.search) html += `<span>›</span><span class="c-cyan">${ic("search")} ${f.items.length}${f.items.length >= 300 ? "+" : ""} Treffer für „${esc(f.search)}“</span>`;
  $("#fCrumbs").innerHTML = html;
}

function renderFiles() {
  const f = state.files;
  if (!f) return;
  renderSide();
  renderCrumbs();
  $("#fBack").disabled = state.fpos <= 0 && !f.search;
  $("#fFwd").disabled = state.fpos >= state.fhist.length - 1;
  $("#fUp").disabled = f.pc;
  $$("#fView button").forEach((b) => b.classList.toggle("active", b.dataset.v === state.fview));
  $("#fFree").textContent = f.pc || f.search ? "" : `${bytes(f.free)} frei von ${bytes(f.total)}`;
  const list = $("#fList");
  list.className = "files " + (f.pc ? "pc" : state.fview);

  if (f.pc) {
    list.innerHTML = `<h3 class="pc-h">Geräte und Laufwerke (${state.drives.length})</h3><div class="pc-grid">` + state.drives.map((d) => `
      <div class="pc-drive" data-path="${esc(d.path)}" data-dir="1" data-drop="${esc(d.path)}" title="${esc(d.path)}">
        <span class="pc-ico">${fileIcon({ name: "", dir: true, mount: !d.folder })}</span>
        <div><b>${esc(d.name)}</b>${driveBar(d)}<span class="dim small">${bytes(d.free)} frei von ${bytes(d.total)}</span></div>
      </div>`).join("") + `</div>`;
    $("#fStatus").textContent = `${state.drives.length} Laufwerke`;
    renderClip();
    return;
  }

  const items = visibleItems();
  const { key, dir } = state.fsort;
  const arrow = (k) => (k === key ? (dir > 0 ? " ▲" : " ▼") : "");
  const head = state.fview === "details" ? `<div class="file fhead">
      <span></span><button data-sort="name">Name${arrow("name")}</button><button data-sort="mtime" class="c-date">Geändert am${arrow("mtime")}</button>
      <button data-sort="type" class="c-type">Typ${arrow("type")}</button><button data-sort="size" class="c-size">Größe${arrow("size")}</button><span></span></div>` : "";
  list.innerHTML = head + (items.length ? items.map((it) => {
    const sel = state.fsel.has(it.path) ? "sel" : "";
    const cut = state.clip?.mode === "move" && state.clip.paths.includes(it.path) ? "cut" : "";
    const attrs = `class="file ${sel} ${cut}" data-path="${esc(it.path)}" data-dir="${it.dir ? 1 : 0}" ${it.dir ? `data-drop="${esc(it.path)}"` : ""} draggable="${!TOUCH}"`;
    if (state.fview === "icons") {
      const thumb = !it.dir && IMG.test(it.name) && it.size < 15e6
        ? `<img loading="lazy" alt="" src="${esc(dlUrl(it.path, true))}">` : `<span class="fi">${fileIcon(it)}</span>`;
      return `<div ${attrs} title="${esc(it.name)}">${thumb}<span class="fn">${esc(it.name)}</span>
        ${TOUCH ? `<input type="checkbox" ${sel ? "checked" : ""} aria-label="auswählen">` : ""}</div>`;
    }
    return `<div ${attrs}>
      <span class="fi">${TOUCH ? `<input type="checkbox" ${sel ? "checked" : ""} aria-label="auswählen">` : ""}${fileIcon(it)}</span>
      <span class="fn">${esc(it.name)}${f.search ? `<span class="fp">${esc(dirName(it.path))}</span>` : ""}</span>
      <span class="c-date">${fmtDate(it.mtime)}</span><span class="c-type">${fileType(it)}</span>
      <span class="c-size">${it.dir ? "" : bytes(it.size)}</span>
      <button class="fmore" aria-label="Aktionen">⋯</button></div>`;
  }).join("") : `<p class="dim empty">${f.search ? (f.building ? "Der Suchindex wird gerade aufgebaut – gleich nochmal versuchen." : "Nichts gefunden.") : "Dieser Ordner ist leer."}</p>`);
  if (f.search) list.insertAdjacentHTML("beforeend", `<p class="dim small">${esc(f.age || "")} <button class="btn sm ghost" id="reindex">↻ Index neu aufbauen</button></p>`);
  renderStatus();
}

function renderStatus() {
  const f = state.files;
  if (!f || f.pc) return renderClip();
  const sel = f.items.filter((i) => state.fsel.has(i.path));
  const size = sel.filter((i) => !i.dir).reduce((a, i) => a + i.size, 0);
  $("#fStatus").textContent = `${visibleItems().length} Elemente` +
    (sel.length ? ` · ${sel.length} ausgewählt${size ? ` (${bytes(size)})` : ""}` : "");
  const one = sel.length === 1, any = sel.length > 0;
  $$(".ex-cmd [data-cmd]").forEach((b) => {
    const c = b.dataset.cmd;
    b.disabled = c === "paste" ? !state.clip : c === "rename" ? !one : c === "props" ? false : !any;
  });
  renderClip();
}
function renderClip() {
  const c = state.clip;
  $("#fClip").textContent = c ? `${c.paths.length} ${c.paths.length === 1 ? "Element" : "Elemente"} zum ${c.mode === "move" ? "Verschieben" : "Kopieren"} – im Ziel „Einfügen“` : "";
  if (state.files?.pc) $$(".ex-cmd [data-cmd]").forEach((b) => (b.disabled = true));
}

// Auswahl: Klick, Strg+Klick, Umschalt+Klick – wie im Explorer
// e: Maus-/Tastaturereignis, "toggle" (Kästchen) oder "none" (alles abwählen)
function selectRow(path, e) {
  const items = visibleItems().map((i) => i.path);
  state.fcursor = path;
  if (e === "none") {
    state.fsel.clear();
    state.fanchor = null;
  } else if (e?.shiftKey && state.fanchor && items.includes(state.fanchor)) {
    const [a, b] = [items.indexOf(state.fanchor), items.indexOf(path)].sort((x, y) => x - y);
    if (!(e.ctrlKey || e.metaKey)) state.fsel.clear();
    items.slice(a, b + 1).forEach((p) => state.fsel.add(p));
  } else if (e?.ctrlKey || e?.metaKey || e === "toggle") {
    state.fsel.has(path) ? state.fsel.delete(path) : state.fsel.add(path);
    state.fanchor = path;
  } else {
    state.fsel = new Set([path]);
    state.fanchor = path;
  }
  $$("#fList .file[data-path]").forEach((r) => {
    const on = state.fsel.has(r.dataset.path);
    r.classList.toggle("sel", on);
    const cb = $("input[type=checkbox]", r);
    if (cb) cb.checked = on;
  });
  renderStatus();
}
const selected = () => [...state.fsel];
const itemOf = (path) => state.files?.items?.find((i) => i.path === path);

function openItem(path, isDir) {
  if (isDir) return loadFiles(path);
  if (PREVIEW.test(path)) return preview(path);
  download(path);
}

const flist = $("#fList");
flist.addEventListener("click", (e) => {
  const sortBtn = e.target.closest("[data-sort]");
  if (sortBtn) {
    const k = sortBtn.dataset.sort;
    state.fsort = { key: k, dir: state.fsort.key === k ? -state.fsort.dir : 1 };
    return renderFiles();
  }
  if (state.longpress) { state.longpress = false; return; }
  const row = e.target.closest("[data-path]");
  if (!row) {
    if (!e.target.closest("button")) selectRow(null, "none");
    return;
  }
  const path = row.dataset.path, isDir = row.dataset.dir === "1";
  if (state.files.pc) return loadFiles(path);
  if (e.target.matches("input[type=checkbox]")) return selectRow(path, "toggle");
  if (e.target.closest(".fmore")) { if (!state.fsel.has(path)) selectRow(path); return showCtx(e, path); }
  // Am Handy/Tablet: antippen öffnet (wie in Datei-Apps), auswählen über das Kästchen
  if (TOUCH && !state.fsel.size) return openItem(path, isDir);
  if (TOUCH) return selectRow(path, "toggle");
  selectRow(path, e);
});
flist.addEventListener("dblclick", (e) => {
  const row = e.target.closest("[data-path]");
  if (row && !TOUCH && !state.files.pc) openItem(row.dataset.path, row.dataset.dir === "1");
});
$("#fSide").addEventListener("click", (e) => { const b = e.target.closest("[data-path]"); if (b) loadFiles(b.dataset.path); });
$("#fCrumbs").addEventListener("click", (e) => {
  const b = e.target.closest("[data-path]");
  if (b) { e.stopPropagation(); loadFiles(b.dataset.path); }
});
$("#fBack").addEventListener("click", goBack);
$("#fFwd").addEventListener("click", goFwd);
$("#fUp").addEventListener("click", goUp);
$("#fReload").addEventListener("click", () => { loadDrives(); loadFiles(state.files?.search ? "" : state.files?.path, false); });
$("#fSearch").addEventListener("input", renderFiles);
$("#fView").addEventListener("click", (e) => {
  const b = e.target.closest("[data-v]");
  if (!b) return;
  state.fview = b.dataset.v;
  try { localStorage.setItem("nma_fview", state.fview); } catch { /* egal */ }
  renderFiles();
});

// Adressleiste: Klick auf freie Fläche → Pfad eintippen
$("#fAddr").addEventListener("click", (e) => {
  if (e.target.closest("button") || e.target.id === "fAddrInput") return;
  const inp = $("#fAddrInput");
  $("#fCrumbs").hidden = true;
  inp.hidden = false;
  inp.value = state.files?.path || "";
  inp.focus();
  inp.select();
});
$("#fAddrInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); const v = e.target.value.trim().replace(/\/+$/, ""); e.target.blur(); loadFiles(v); }
  if (e.key === "Escape") e.target.blur();
});
$("#fAddrInput").addEventListener("blur", () => { $("#fAddrInput").hidden = true; $("#fCrumbs").hidden = false; });

// ------------------------------------------------------------ Befehle (Leiste, Rechtsklick, Tastatur)
async function fileCmd(cmd, target) {
  const sel = selected();
  const f = state.files;
  switch (cmd) {
    case "open": return target && openItem(target.path, target.dir);
    case "cut": case "copy":
      if (!sel.length) return;
      state.clip = { mode: cmd === "cut" ? "move" : "copy", paths: sel };
      toast(`${sel.length} ${sel.length === 1 ? "Element" : "Elemente"} ${cmd === "cut" ? "ausgeschnitten" : "kopiert"} – im Zielordner „Einfügen“ wählen`);
      return renderFiles();
    case "paste":
      if (state.clip && f && !f.pc && !f.search) return transfer(state.clip.paths, target?.dir ? target.path : f.path, state.clip.mode);
      return;
    case "rename": {
      if (sel.length !== 1) return;
      const path = sel[0], name = baseName(path);
      const n = await ask({ title: "Umbenennen", input: name, ok: "umbenennen" });
      if (n === null || n === name) return;
      try { await api("/api/files/rename", { method: "POST", body: { path, name: n } }); loadFiles(f.path, false); } catch (err) { toast(err.message, true); }
      return;
    }
    case "download": {
      if (!sel.length) return;
      const dirs = sel.filter((p) => itemOf(p)?.dir);
      if (dirs.length || sel.length > 5) return downloadZip(sel);
      sel.forEach((p, i) => setTimeout(() => download(p), i * 700));
      return;
    }
    case "zip": return sel.length && downloadZip(sel);
    case "view": return sel[0] && preview(sel[0]);
    case "delete": return sel.length && deleteFiles(sel);
    case "claude": return sel.length === 1 && rcAdd(sel[0]);
    case "shrink": return sel.length && shrinkAdd(sel);
    case "props": return showProps(sel.length === 1 ? sel[0] : sel.length ? null : f.path);
    case "mkdir": return newFolder();
    case "upload": return $("#fInput").click();
    case "uploaddir": return $("#fDirInput").click();
    case "refresh": return loadFiles(f.path, false);
    case "selall": state.fsel = new Set(visibleItems().map((i) => i.path)); return renderFiles();
    case "openloc": return target && loadFiles(dirName(target.path)).then(() => selectRow(target.path));
  }
}
$(".ex-cmd").addEventListener("click", (e) => { const b = e.target.closest("[data-cmd]"); if (b) fileCmd(b.dataset.cmd); });

// Kopieren/Verschieben mit Rückfrage bei gleichen Namen (wie Windows)
async function transfer(paths, dest, mode) {
  paths = paths.filter((p) => p !== dest && !(dest + "/").startsWith(p + "/"));
  if (!paths.length) return toast("Ein Ordner kann nicht in sich selbst kopiert/verschoben werden", true);
  if (mode === "move" && paths.every((p) => dirName(p) === dest)) return;
  let names;
  try {
    const listing = dest === state.files?.path ? state.files : await api(`/api/files?path=${encodeURIComponent(dest)}`);
    names = new Set(listing.items.map((i) => i.name));
  } catch (err) { return toast(err.message, true); }
  const clash = paths.filter((p) => dirName(p) !== dest && names.has(baseName(p)));
  let conflict = "rename";
  if (clash.length) {
    conflict = await sheet(clash.length === 1 ? `„${baseName(clash[0])}“ gibt es im Ziel schon` : `${clash.length} Elemente gibt es im Ziel schon`, [
      { key: "overwrite", icon: "refresh", label: "Im Ziel ersetzen", cls: "danger" },
      { key: "rename", icon: "copy", label: "Beide behalten („… - Kopie“)" },
      { key: "skip", icon: "skip", label: "Diese überspringen" },
    ]);
    if (!conflict) return;
  }
  const ok = await startJob("/api/files/paste", { paths, dest, mode, conflict });
  // Ausgeschnittenes ist nach dem Einfügen weg aus der Zwischenablage, Kopiertes bleibt (wie Windows)
  if (ok && mode === "move" && state.clip?.paths.every((p) => paths.includes(p))) state.clip = null;
  renderClip();
}

async function newFolder() {
  const f = state.files;
  if (!f || f.pc || f.search) return toast("Bitte zuerst ein Laufwerk/einen Ordner öffnen", true);
  const name = await ask({ title: "Neuer Ordner", input: "Neuer Ordner", ok: "anlegen" });
  if (name === null) return;
  try {
    await api("/api/files/mkdir", { method: "POST", body: { dir: f.path, name } });
    await loadFiles(f.path, false);
    selectRow(joinPath(f.path, name));
  } catch (err) { toast(err.message, true); }
}
$("#fMkdir").addEventListener("click", newFolder);

async function showProps(path) {
  if (!path) {
    const sel = selected().map(itemOf).filter(Boolean);
    const size = sel.filter((i) => !i.dir).reduce((a, i) => a + i.size, 0);
    return ask({ title: "Eigenschaften", ok: "OK", text: `${sel.length} Elemente ausgewählt\nDateien zusammen: ${bytes(size)}\nOrdnergrößen: einzeln über Eigenschaften` });
  }
  toast("Größe wird berechnet …");
  try {
    const p = await api(`/api/files/props?path=${encodeURIComponent(path)}`);
    const it = itemOf(path) || { name: baseName(path), dir: p.dir, mount: p.mount };
    const rows = [
      `Name: ${baseName(p.path) || p.path}`,
      `Typ: ${fileType(it)}`,
      `Ort: ${dirName(p.path)}`,
      `Größe: ${bytes(p.size)}${p.partial ? " (mindestens – Ordner zu groß zum Durchzählen)" : ""}`,
      ...(p.dir ? [`Inhalt: ${p.files.toLocaleString("de-DE")} Dateien, ${p.dirs.toLocaleString("de-DE")} Ordner`] : []),
      `Geändert: ${fmtDate(p.mtime)}`,
      ...(p.dir ? [`Laufwerk: ${bytes(p.free)} frei von ${bytes(p.total)}`] : []),
    ];
    ask({ title: "Eigenschaften", ok: "OK", text: rows.join("\n") });
  } catch (err) { toast(err.message, true); }
}

// Rechtsklick-Menü
function ctxItems(path) {
  const f = state.files;
  const sel = selected(), it = path && itemOf(path);
  const clip = !!state.clip && !f.search;
  if (!path || !it) return [
    { cmd: "paste", icon: "clipboard", label: "Einfügen", off: !clip }, "-",
    { cmd: "mkdir", icon: "folder-plus", label: "Neuer Ordner", off: f.search }, { cmd: "upload", icon: "upload", label: "Hochladen", off: f.search }, ...(TOUCH ? [] : [{ cmd: "uploaddir", icon: "folder", label: "Ordner hochladen", off: f.search }]),
    { cmd: "selall", icon: "checksq", label: "Alles auswählen" }, { cmd: "refresh", icon: "refresh", label: "Aktualisieren" }, "-",
    { cmd: "props", icon: "info", label: "Eigenschaften" },
  ];
  const multi = sel.length > 1;
  return [
    { cmd: "open", icon: it.dir ? "folder" : PREVIEW.test(it.name) ? "eye" : "download", label: it.dir ? "Öffnen" : PREVIEW.test(it.name) ? "Öffnen / Abspielen" : "Öffnen (Herunterladen)", off: multi },
    ...(f.search ? [{ cmd: "openloc", icon: "pin", label: "Speicherort öffnen", off: multi }] : []),
    { cmd: "download", icon: multi || it.dir ? "archive" : "download", label: multi || it.dir ? "Als ZIP herunterladen" : "Herunterladen" }, "-",
    { cmd: "cut", icon: "scissors", label: "Ausschneiden", key: "Strg+X" }, { cmd: "copy", icon: "copy", label: "Kopieren", key: "Strg+C" },
    ...(it.dir ? [{ cmd: "paste", icon: "clipboard", label: "In diesen Ordner einfügen", off: !clip, target: true }] : []), "-",
    { cmd: "rename", icon: "pencil", label: "Umbenennen", key: "F2", off: multi },
    { cmd: "delete", icon: "trash", label: "Löschen", key: "Entf", cls: "danger" }, "-",
    ...(!areaOff("shrink") && (it.dir || SHRINK_VID.test(it.name)) ? [{ cmd: "shrink", icon: "zap", label: "Verkleinern (H.265, nur Deutsch)" }] : []),
    ...(it.dir && !areaOff("claude") ? [{ cmd: "claude", icon: "message", label: "Für Claude freigeben (Fernsteuerung)", off: multi }] : []),
    { cmd: "props", icon: "info", label: "Eigenschaften", key: "Alt+Enter" },
  ];
}
function showCtx(e, path) {
  e.preventDefault();
  const items = ctxItems(path), target = path && itemOf(path);
  const ctx = $("#ctx");
  ctx.innerHTML = items.map((it, i) => it === "-" ? `<hr>` :
    `<button data-i="${i}" class="${it.cls || ""}" ${it.off ? "disabled" : ""}><span>${it.icon ? ic(it.icon) : ""}${esc(it.label)}</span><kbd>${esc(it.key || "")}</kbd></button>`).join("");
  ctx.hidden = false;
  const x = e.clientX ?? e.touches?.[0]?.clientX ?? 100, y = e.clientY ?? e.touches?.[0]?.clientY ?? 100;
  const r = ctx.getBoundingClientRect();
  ctx.style.left = Math.max(8, Math.min(x, innerWidth - r.width - 8)) + "px";
  ctx.style.top = Math.max(8, Math.min(y, innerHeight - r.height - 8)) + "px";
  ctx.onclick = (ev) => {
    const b = ev.target.closest("button[data-i]");
    if (!b) return;
    const it = items[b.dataset.i];
    hideCtx();
    fileCmd(it.cmd, it.target || it.cmd === "open" || it.cmd === "openloc" ? target : null);
  };
}
const hideCtx = () => ($("#ctx").hidden = true);
document.addEventListener("click", (e) => { if (!e.target.closest("#ctx")) hideCtx(); });
document.addEventListener("scroll", hideCtx, true);
flist.addEventListener("contextmenu", (e) => {
  if (state.files?.pc) return;
  const row = e.target.closest(".file[data-path]");
  if (row && !state.fsel.has(row.dataset.path)) selectRow(row.dataset.path);
  if (!row) selectRow(null, "none");
  showCtx(e, row?.dataset.path);
});
// Lange drücken am Handy = Rechtsklick
let pressT;
flist.addEventListener("touchstart", (e) => {
  const row = e.target.closest(".file[data-path]");
  if (!row || state.files?.pc) return;
  const { clientX, clientY } = e.touches[0];
  pressT = setTimeout(() => {
    state.longpress = true;           // das folgende „click“ nicht als Antippen werten
    if (!state.fsel.has(row.dataset.path)) selectRow(row.dataset.path, "toggle");
    showCtx({ preventDefault() {}, clientX, clientY }, row.dataset.path);
  }, 550);
}, { passive: true });
flist.addEventListener("touchend", () => clearTimeout(pressT));
flist.addEventListener("touchmove", () => clearTimeout(pressT), { passive: true });

// Tastatur wie im Explorer
document.addEventListener("keydown", (e) => {
  if (state.tab !== "files" || !state.files || $$(".modal").some((m) => !m.hidden)) return;
  if (e.target.closest("input, textarea, select")) return;
  const k = e.key, ctrl = e.ctrlKey || e.metaKey;
  if (!$("#ctx").hidden && k === "Escape") return hideCtx();
  const items = visibleItems();
  const map = {
    Delete: "delete", F2: "rename", F5: "refresh",
  };
  if (map[k] && !state.files.pc) { e.preventDefault(); return fileCmd(map[k]); }
  if (ctrl && !state.files.pc && ["a", "c", "x", "v"].includes(k.toLowerCase())) {
    e.preventDefault();
    return fileCmd({ a: "selall", c: "copy", x: "cut", v: "paste" }[k.toLowerCase()]);
  }
  if (ctrl && e.shiftKey && k.toLowerCase() === "n") { e.preventDefault(); return newFolder(); }
  if (e.altKey && k === "ArrowLeft") { e.preventDefault(); return goBack(); }
  if (e.altKey && k === "ArrowRight") { e.preventDefault(); return goFwd(); }
  if ((e.altKey && k === "ArrowUp") || k === "Backspace") { e.preventDefault(); return goUp(); }
  if (e.altKey && k === "Enter") { e.preventDefault(); return fileCmd("props"); }
  if (k === "Escape") { state.clip = null; return selectRow(null, "none"); }
  if (k === "Enter" && state.fsel.size === 1) { const it = itemOf(selected()[0]); return it && openItem(it.path, it.dir); }
  if ((k === "ArrowDown" || k === "ArrowUp") && items.length) {
    e.preventDefault();
    const i = items.findIndex((x) => x.path === state.fcursor);
    const n = Math.max(0, Math.min(items.length - 1, i < 0 ? 0 : i + (k === "ArrowDown" ? 1 : -1)));
    selectRow(items[n].path, e.shiftKey ? { shiftKey: true } : null);
    $(`#fList .file[data-path="${CSS.escape(items[n].path)}"]`)?.scrollIntoView({ block: "nearest" });
  }
});

// Ziehen & Ablegen innerhalb des Explorers: gleiche Platte = verschieben, andere Platte = kopieren
// (Strg gedrückt = immer kopieren, Umschalt = immer verschieben) – genau wie unter Windows.
flist.addEventListener("dragstart", (e) => {
  const row = e.target.closest(".file[data-path]");
  if (!row) return;
  if (!state.fsel.has(row.dataset.path)) selectRow(row.dataset.path);
  state.drag = selected();
  e.dataTransfer.setData("application/x-nma", JSON.stringify(state.drag));
  e.dataTransfer.effectAllowed = "copyMove";
});
flist.addEventListener("dragend", () => { state.drag = null; $$(".drop-on").forEach((x) => x.classList.remove("drop-on")); });
function dropMode(e, dest) {
  if (e.ctrlKey) return "copy";
  if (e.shiftKey) return "move";
  return state.drag.every((p) => driveOf(p)?.path === driveOf(dest)?.path) ? "move" : "copy";
}
const card = $("#fileCard");
card.addEventListener("dragover", (e) => {
  e.preventDefault();
  $$(".drop-on").forEach((x) => x.classList.remove("drop-on", "drop-ext"));
  const t = e.target.closest("[data-drop]");
  if (state.drag) {
    if (t && !state.drag.includes(t.dataset.drop)) {
      t.classList.add("drop-on");
      e.dataTransfer.dropEffect = dropMode(e, t.dataset.drop);
    } else e.dataTransfer.dropEffect = "none";
    return;
  }
  // Von außen (Desktop): Ziel ist der Ordner/die Platte unter der Maus (leuchtet farbig), sonst der geöffnete Ordner
  card.classList.add("drag");
  const dest = externalDest(t);
  e.dataTransfer.dropEffect = dest ? "copy" : "none";
  if (t) t.classList.add("drop-on", "drop-ext");
  const hint = $("#fDropHint");
  hint.classList.toggle("on-target", !!t);
  hint.innerHTML = dest ? `<span>${ic("upload")} landet in <b>„${esc(baseName(dest) || dest)}“</b></span>` : `<span>Erst eine Platte oder einen Ordner öffnen</span>`;
  hint.hidden = false;
});
function externalDest(t) {
  if (t) return t.dataset.drop;
  return state.files?.search ? null : state.files?.path;
}
card.addEventListener("dragleave", (e) => {
  if (card.contains(e.relatedTarget)) return;
  card.classList.remove("drag");
  $$(".drop-on").forEach((x) => x.classList.remove("drop-on", "drop-ext"));
  $("#fDropHint").hidden = true;
});
card.addEventListener("drop", (e) => {
  e.preventDefault();
  card.classList.remove("drag");
  $$(".drop-on").forEach((x) => x.classList.remove("drop-on", "drop-ext"));
  const t = e.target.closest("[data-drop]");
  if (state.drag) {
    const paths = state.drag;
    state.drag = null;
    if (t && !paths.includes(t.dataset.drop)) transfer(paths, t.dataset.drop, dropMode(e, t.dataset.drop));
    return;
  }
  $("#fDropHint").hidden = true;
  const dest = externalDest(t);
  if (!dest) return toast("Bitte zuerst ein Laufwerk/einen Ordner öffnen", true);
  // Einträge sofort holen – nach dem Ereignis sind sie nicht mehr lesbar
  const entries = [...e.dataTransfer.items].filter((i) => i.kind === "file").map((i) => i.webkitGetAsEntry?.()).filter(Boolean);
  const loose = [...e.dataTransfer.files];
  (async () => {
    let files = loose, dirs = [];
    if (entries.some((en) => en.isDirectory)) {
      toast("Ordner wird eingelesen …");
      ({ files, dirs } = await collectEntries(entries));
    }
    if (!files.length && !dirs.length) return;
    // Vor dem Hochladen immer zeigen, WOHIN es geht
    const names = entries.length ? entries.map((en) => (en.isDirectory ? "Ordner: " : "") + en.name) : loose.map((f) => f.name);
    const size = files.reduce((a, x) => a + (x.file || x).size, 0);
    const ok = await ask({
      title: `Hochladen nach „${baseName(dest) || dest}“?`,
      text: `${names.slice(0, 6).join("\n")}${names.length > 6 ? `\n… und ${names.length - 6} weitere` : ""}\n\n${files.length} Datei(en), ${bytes(size)}\nZiel: ${dest}`,
      ok: "hochladen",
    });
    if (ok !== null) addUploads(files, dest, dirs);
  })().catch((err) => toast("Konnte nicht gelesen werden: " + err.message, true));
});

function download(path) {
  const a = document.createElement("a");
  a.href = dlUrl(path);
  a.download = "";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function preview(path) {
  const name = baseName(path), url = dlUrl(path, true), n = name.toLowerCase();
  $("#pvTitle").textContent = name;
  $("#pvDl").href = dlUrl(path);
  $("#pvDl").hidden = false;
  const body = $("#pvBody");
  if (IMG.test(n)) body.innerHTML = `<img alt="" src="${esc(url)}">`;
  else if (/\.(mp4|webm|m4v|mov|mkv)$/.test(n)) body.innerHTML = `<video controls autoplay playsinline src="${esc(url)}"></video>`;
  else if (/\.(mp3|m4a|flac|ogg|wav|opus)$/.test(n)) body.innerHTML = `<audio controls autoplay src="${esc(url)}"></audio>`;
  else if (/\.pdf$/.test(n)) body.innerHTML = `<iframe src="${esc(url)}"></iframe>`;
  else {
    body.innerHTML = `<pre class="logtext">Lade …</pre>`;
    fetch(url, { headers: { Range: "bytes=0-524287" } }).then((r) => r.text()).then((t) => ($("pre", body).textContent = t));
  }
  $("#preview").hidden = false;
}
$("#pvClose").addEventListener("click", () => { $("#preview").hidden = true; $("#pvBody").innerHTML = ""; });

async function deleteFiles(paths) {
  const names = paths.map(baseName);
  const ok = await ask({
    title: paths.length > 1 ? `${paths.length} Elemente löschen?` : `„${names[0]}“ löschen?`, danger: true, ok: "endgültig löschen",
    text: `Es gibt keinen Papierkorb – gelöschte Dateien sind weg!${paths.length > 1 ? "\n" + names.slice(0, 8).join(", ") + (names.length > 8 ? " …" : "") : ""}`,
  });
  if (ok === null) return;
  if (await startJob("/api/files/delete", { paths })) { state.fsel.clear(); renderFiles(); }
}

// ------------------------------------------------------------ Hochladen (in Stücken, damit auch riesige Dateien durch Cloudflare passen)
const CHUNK = 32 * 1024 * 1024;
const queue = [];
let uploading = false;

$("#fUploadBtn").addEventListener("click", () => $("#fInput").click());
$("#fUploadDirBtn").addEventListener("click", () => $("#fDirInput").click());
if (TOUCH) $("#fUploadDirBtn").style.display = "none"; // Handys können keine Ordner auswählen
$("#fInput").addEventListener("change", (e) => { addUploads([...e.target.files]); e.target.value = ""; });
// Ordner-Auswahl: webkitRelativePath = "Ordner/Unterordner/datei.jpg"
$("#fDirInput").addEventListener("change", (e) => {
  addUploads([...e.target.files].map((file) => ({ file, sub: file.webkitRelativePath.split("/").slice(0, -1).join("/") })));
  e.target.value = "";
});

// Gezogene Ordner (z. B. vom Windows-Desktop) samt Unterordnern einlesen
async function collectEntries(entries) {
  const files = [], dirs = [];
  const fileOf = (en) => new Promise((ok, no) => en.file(ok, no));
  const readAll = async (dir) => {
    const r = dir.createReader(), out = [];
    while (true) {
      const batch = await new Promise((ok, no) => r.readEntries(ok, no));
      if (!batch.length) return out;
      out.push(...batch);
    }
  };
  async function walk(en, sub) {
    if (en.isFile) return files.push({ file: await fileOf(en), sub });
    const p = sub ? `${sub}/${en.name}` : en.name;
    const kids = await readAll(en);
    if (!kids.length) dirs.push(p);
    for (const k of kids) await walk(k, p);
  }
  for (const en of entries) await walk(en, "");
  return { files, dirs };
}

// files: File[] oder {file, sub}[] (sub = Unterordner relativ zum Ziel); emptyDirs: leere Ordner, die mit angelegt werden
function addUploads(files, dir, emptyDirs = []) {
  dir = dir || state.files?.path;
  if (!dir) return toast("Bitte zuerst ein Laufwerk/einen Ordner öffnen", true);
  const entries = files.map((f) => (f instanceof File ? { file: f, sub: "" } : f));
  for (const { file } of entries.filter((x) => !x.sub)) {
    const el = document.createElement("div");
    el.className = "up";
    el.innerHTML = `<div class="row-between"><span></span><span class="mono dim">wartet</span></div><div class="bar"><i></i></div>`;
    $("span", el).textContent = file.name;
    $("#uploads").appendChild(el);
    queue.push({ file, sub: "", dir, el });
  }
  // Ordner: eine Zeile pro Ordner statt tausender Einzelzeilen
  const groups = new Map();
  const group = (path) => {
    const top = path.split("/")[0];
    if (!groups.has(top)) groups.set(top, { name: top, files: [], dirs: [] });
    return groups.get(top);
  };
  entries.filter((x) => x.sub).forEach((x) => group(x.sub).files.push(x));
  emptyDirs.forEach((d) => group(d).dirs.push(d));
  for (const g of groups.values()) {
    const el = document.createElement("div");
    el.className = "up";
    el.innerHTML = `<div class="row-between"><span></span><span class="mono dim">wartet</span></div><div class="bar"><i></i></div>`;
    $("span", el).innerHTML = `${ic("dir")} ${esc(g.name)}`;
    $("#uploads").appendChild(el);
    Object.assign(g, { el, dir, total: g.files.length, done: 0, skipped: 0, failed: [], bytes: g.files.reduce((a, x) => a + x.file.size, 0), sentDone: 0, t0: 0, overwrite: null });
    if (g.dirs.length) queue.push({ mkdirs: g.dirs, dir, group: g });
    g.files.forEach((x) => queue.push({ ...x, dir, group: g }));
    groupInfo(g);
  }
  if (!uploading) runUploads();
}

function groupInfo(g, current = 0) {
  const sent = g.sentDone + current, p = g.bytes ? (100 * sent) / g.bytes : 100;
  $("i", g.el).style.width = p + "%";
  const speed = g.t0 ? sent / Math.max(0.5, (Date.now() - g.t0) / 1000) : 0;
  $(".mono", g.el).textContent = `${g.done + g.skipped}/${g.total} Dateien · ${Math.round(p)} %${speed ? " · " + rate(speed) : ""}`;
}

function groupFinished(g) {
  if (g.done + g.skipped + g.failed.length < g.total) return;
  if (state.files?.path === g.dir) loadFiles(g.dir, false);
  if (!g.failed.length) {
    toast(`✓ Ordner „${g.name}“ hochgeladen (${g.done} Dateien${g.skipped ? `, ${g.skipped} übersprungen` : ""})`);
    return g.el.remove();
  }
  g.el.classList.add("err");
  $(".mono", g.el).textContent = `${g.failed.length} Datei(en) fehlgeschlagen – z. B. ${g.failed[0]}`;
  setTimeout(() => g.el.remove(), 15000);
}

async function runUploads() {
  uploading = true;
  while (queue.length) {
    const u = queue.shift(), g = u.group;
    if (u.mkdirs) {
      for (const sub of u.mkdirs) {
        const qs = new URLSearchParams({ dir: u.dir, sub, mkdir: 1 });
        const res = await fetch(`/api/files/upload?${qs}`, { method: "POST", headers: { "X-NMA": "1" }, credentials: "same-origin" }).catch(() => null);
        if (!res || !res.ok) toast(`Ordner „${sub}“ konnte nicht angelegt werden`, true);
      }
      if (!g.total) { g.total = 0; groupFinished(g); }
      continue;
    }
    if (g && !g.t0) g.t0 = Date.now();
    try {
      await uploadOne(u);
      if (g) { g.done++; g.sentDone += u.file.size; groupInfo(g); groupFinished(g); continue; }
      u.el.remove();
      if (state.files?.path === u.dir) loadFiles(u.dir, false);
    } catch (err) {
      if (g) {
        if (err.message === "übersprungen") g.skipped++;
        else g.failed.push(`${u.sub}/${u.file.name}: ${err.message}`);
        g.sentDone += u.file.size;
        groupInfo(g);
        groupFinished(g);
        continue;
      }
      u.el.classList.add("err");
      $(".mono", u.el).textContent = err.message;
      setTimeout(() => u.el.remove(), 8000);
    }
  }
  uploading = false;
}

async function uploadOne({ file, dir, sub = "", el, group: g }) {
  const info = el && $(".mono", el), bar = el && $("i", el);
  let offset = 0, overwrite = !!g?.overwrite, tries = 0;
  const t0 = Date.now();
  while (true) {
    const end = Math.min(offset + CHUNK, file.size);
    const qs = new URLSearchParams({ dir, sub, name: file.name, offset, total: file.size, overwrite: overwrite ? 1 : 0 });
    let res, data = {};
    try {
      res = await fetch(`/api/files/upload?${qs}`, {
        method: "POST", headers: { "X-NMA": "1", "Content-Type": "application/octet-stream" },
        body: file.slice(offset, end), credentials: "same-origin",
      });
      data = await res.json().catch(() => ({}));
    } catch {
      res = null;
    }
    if (res && res.status === 409 && data.exists && offset === 0) {
      if (g) {
        // bei Ordnern nur einmal fragen – die Antwort gilt für alle weiteren Dateien
        if (g.overwrite === null) {
          g.overwrite = (await ask({
            title: "Dateien existieren schon",
            text: `„${sub}/${file.name}“ gibt es schon.\n\nAlle schon vorhandenen Dateien aus „${g.name}“ überschreiben?\n(Abbrechen = vorhandene Dateien überspringen)`,
            ok: "alle überschreiben", danger: true,
          })) !== null;
        }
        if (!g.overwrite) throw new Error("übersprungen");
      } else {
        const ok = await ask({ title: "Datei existiert schon", text: `„${file.name}“ gibt es in diesem Ordner bereits. Überschreiben?`, ok: "überschreiben", danger: true });
        if (ok === null) throw new Error("übersprungen");
      }
      overwrite = true;
      continue;
    }
    if (res && res.status === 409 && data.have != null) { offset = data.have; continue; } // Stand abgleichen und fortsetzen
    if (!res || !res.ok) {
      if (res && res.status === 401) { showLogin(); throw new Error("abgemeldet"); }
      if (++tries > 4 || (res && res.status < 500 && res.status !== 408)) throw new Error(data.error || "Upload fehlgeschlagen");
      (info || $(".mono", g.el)).textContent = `Verbindung weg – neuer Versuch ${tries}/4 …`;
      await new Promise((r) => setTimeout(r, 2000 * tries));
      continue;
    }
    tries = 0;
    offset = end;
    if (g) groupInfo(g, offset);
    else {
      const p = file.size ? (100 * offset) / file.size : 100;
      bar.style.width = p + "%";
      const speed = offset / Math.max(0.5, (Date.now() - t0) / 1000);
      info.textContent = `${Math.round(p)} % · ${rate(speed)}`;
    }
    if (data.done) return;
  }
}

// ------------------------------------------------------------ Downloads: JDownloader, SABnzbd, FileBot
const ic = (n) => (n === "dot" ? `<svg class="i" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3" fill="currentColor"/></svg>` : `<svg class="i"><use href="#i-${n}"/></svg>`);
const JD_STATE = { RUNNING: "lädt", IDLE: "bereit", STOPPED_STATE: "gestoppt", PAUSE: "pausiert", PAUSED_STATE: "pausiert", STOPPING: "stoppt …" };
// Eigene Oberflächen: Port je PC; „nur auf diesem PC“ → Knopf nur zeigen, wenn man direkt davor sitzt
function dlWeb(w) {
  const here = ["localhost", "127.0.0.1"].includes(location.hostname);
  for (const k of ["jd", "sab"]) {
    $(`#${k}Web`).href = `http://${location.hostname}:${w[k]}`;
    $(`#${k}Web`).hidden = !w[`${k}_ok`] || (w.local && !here);
  }
}
const DL_MISSING = (n) => emptyBox("download", `${n} ist auf diesem PC nicht installiert.<br>Nachholen im Terminal: <span class="mono">bash ~/.local/share/nodemaster-admin/paket/install.sh --downloads</span>`);
const eta = (sec) => (sec == null || sec < 0 ? "" : sec >= 3600 ? `${Math.floor(sec / 3600)} h ${Math.floor((sec % 3600) / 60)} min` : sec >= 60 ? `${Math.floor(sec / 60)} min` : `${Math.round(sec)} s`);

async function loadDownloads() {
  if (areaOff("downloads")) return;
  let r;
  try { r = await api("/api/dl/status"); } catch { return; }
  state.dl = r;
  dlWeb(r.web);
  renderJd(r.jd);
  renderSab(r.sab);
  loadShrink();
}

// ------------------------------------------------------------ Verkleinern (H.265 per Grafikkarte, nur Deutsch)
const SHRINK_VID = /\.(mkv|mp4|m4v|avi|ts|m2ts|mov|wmv)$/i;
const SHRINK_ST = { queued: ["wartet", "clock", ""], running: ["läuft", "zap", "run"], done: ["fertig", "check", "done"],
  skipped: ["übersprungen", "info", "skip"], failed: ["nicht ersetzt", "alert", "fail"], cancelled: ["abgebrochen", "x", "skip"] };
const mmss = (s) => s >= 3600 ? `${Math.floor(s / 3600)} Std ${Math.round(s % 3600 / 60)} Min` : `${Math.max(1, Math.round(s / 60))} Min`;
async function shrinkAdd(paths) {
  try {
    const r = await api("/api/shrink/add", { method: "POST", body: { paths } });
    toast(r.added ? `${r.added} Video(s) zum Verkleinern angestellt – siehe Downloads → „Verkleinern“` : "Nichts angestellt (schon in der Liste, zu klein oder kein Video)", !r.added);
  } catch (err) { toast(err.message, true); }
}
async function loadShrink() {
  if (areaOff("shrink")) return;
  if (!$("#shrinkList")) return;
  let r;
  try { r = await api("/api/shrink"); } catch { return; }
  state.shrink = r;
  const st = r.settings || {}, cur = r.current || {};
  $$("#shrinkCard .seg[data-kind] button").forEach((b) => b.classList.toggle("active", b.dataset.q === st.quality));
  $("#shrinkPause").innerHTML = ic(st.paused ? "play" : "pause");
  $("#shrinkPause").title = st.paused ? "Weiter" : "Anhalten (die laufende Datei wird noch fertig)";
  const run = r.items.find((i) => i.status === "running");
  setPill("#shrinkInfo", st.paused ? "warn" : run ? "run" : "ok", st.paused ? "angehalten" : run ? `läuft · ${r.queued} wartet` : r.queued ? `${r.queued} wartet` : "bereit");
  // Hinweiszeile im Downloads-Tab (Karte selbst ist im Speicher-Tab)
  const hint = $("#shrinkHint");
  if (hint) {
    hint.hidden = !run && !r.queued;
    $("span", hint).textContent = run ? `Verkleinern läuft: ${run.name}${cur.pct ? ` · ${Math.floor(cur.pct)} %` : ""}${r.queued ? ` · ${r.queued} wartet` : ""} – ansehen im Tab „Speicher“`
      : `Verkleinern: ${r.queued} wartet – ansehen im Tab „Speicher“`;
  }
  setHtml("#shrinkList", shrinkView(r, st, cur));
}
// Name zerlegen: „Serie - S02E04 - Titel.mkv“ / „Serie.S02E04.German…“ / Film
function shrinkName(name, kind) {
  const base = name.replace(/\.\w{2,4}$/, "");
  let m = base.match(/^(.*?)\s+-\s+(S\d+E\d+(?:-?E\d+)?)(?:\s+-\s+(.*))?$/i);
  if (m) return { series: m[1], ep: m[2].toUpperCase(), title: m[3] || "" };
  m = base.match(/^(.*?)[ ._-]+(S\d+E\d+(?:-?E\d+)?)\b/i);
  if (m) return { series: m[1].replace(/[._]+/g, " ").replace(/\s\d{4}$/, ""), ep: m[2].toUpperCase(), title: "" };
  return { series: "", ep: "", title: prettyName(base), movie: true };
}
const shTitle = (n) => n.ep ? `<b class="sh-ep">${esc(n.ep)}</b> · ${esc(n.title || n.series)}` : `<b>${esc(n.title)}</b>`;
const shPct = (b, a) => Math.max(0, Math.round(100 - 100 * a / b));
function shrinkView(r, st, cur) {
  const items = r.items, out = [];
  const run = items.find((i) => i.status === "running");
  const queued = items.filter((i) => i.status === "queued");
  const fin = items.filter((i) => !["queued", "running"].includes(i.status));
  // Kopf: zwei Kacheln
  const bt = r.batch || {};
  const tiles = [];
  if (bt.n > 1) tiles.push(`<div class="sh-sum"><span>Warteschlange</span><div>Datei <b>${Math.min(bt.done + 1, bt.n)}</b> von ${bt.n} · <b class="c-cyan">${Math.floor(bt.pct)} %</b></div><div class="bar"><i style="width:${bt.pct}%"></i></div></div>`);
  if (r.saved > 0) tiles.push(`<div class="sh-sum"><span>Bisher gespart</span><div><b class="c-green sh-big">${bytes(r.saved)}</b></div></div>`);
  if (tiles.length) out.push(`<div class="sh-sums">${tiles.join("")}</div>`);
  // Angehalten
  if (st.paused) out.push(`<button class="sh-paused" data-shrink-toggle>${ic("pause")}<span><b>Angehalten</b>${run ? " – die laufende Datei wird noch fertig" : ""}</span><em>${ic("play")} Weiter</em></button>`);
  // Laufende Datei
  if (run) {
    const me = cur.id === run.id, n = shrinkName(run.name, run.kind);
    const pct = me ? cur.pct || 0 : 0;
    const conv = me && (!cur.step || cur.step === "Umwandeln");
    const jf = me && cur.jf_pause;
    const step = jf ? "Pausiert – Jellyfin braucht die Grafikkarte" : me && cur.step && !conv
      ? `${cur.step}${cur.vmaf && cur.step.startsWith("Qualität") ? ` · ${cur.vmaf}` : ""}` : `Umwandeln${cur.fps ? ` · ${cur.fps} fps` : ""}`;
    const est = me && cur.est ? cur.est : 0;
    const t = [];
    if (conv && cur.speed) t.push(["Tempo", `<b>${esc(cur.speed.replace("x", "×"))}</b>`]);
    if (conv && cur.eta) t.push(["Restzeit", `<b class="c-cyan">${mmss(cur.eta)}</b>`]);
    t.push(["Größe", est ? `${bytes(run.before)} → <b>${bytes(est)}</b>` : `<b>${bytes(run.before)}</b>`]);
    if (est) t.push(["Ersparnis", `<b class="c-green">−${shPct(run.before, est)} %</b>`]);
    else if (me && cur.elapsed) t.push(["Läuft seit", `<b>${mmss(cur.elapsed)}</b>`]);
    out.push(`<div class="sh-run${jf ? " jf" : ""}">
      <div class="sh-ring" style="--p:${conv ? pct : 0}">${conv ? `<b>${Math.floor(pct)}<small>%</small></b>` : ic(jf ? "pause" : "gauge")}</div>
      <div class="sh-run-body"><div class="sh-t">${shTitle(n)}</div>
        <div class="sh-s">${n.series ? `${esc(n.series)} · ` : ""}${run.kind === "tv" ? "Serie" : "Film"}</div>
        <div class="sh-step${jf ? " warn" : ""}">${esc(step)}</div></div>
      <button class="ib" data-shrink="cancel" data-id="${run.id}" title="Abbrechen – Original bleibt">${ic("x")}</button>
      <div class="sh-tiles">${t.map(([k, v]) => `<div><span>${k}</span>${v}</div>`).join("")}</div></div>`);
  }
  // Wartende: nach Serie gruppiert, eine Zeile pro Datei
  if (queued.length) {
    const rows = [];
    let last = null;
    queued.forEach((i, k) => {
      const n = shrinkName(i.name, i.kind), key = n.movie ? "Filme" : i.grp || n.series;
      if (key !== last) {
        let c = 0; for (let x = k; x < queued.length && (shrinkName(queued[x].name).movie ? "Filme" : queued[x].grp || shrinkName(queued[x].name).series) === key; x++) c++;
        const g = !n.movie && r.groups?.[key];
        rows.push(`<div class="sh-grp">${ic(n.movie ? "film" : "tv")}<b>${esc(key)}</b><span>${c} wartet${g ? ` · bisher <b class="c-green">−${bytes(g.before - g.after)}</b>` : ""}</span></div>`);
        last = key;
      }
      rows.push(`<div class="sh-row q"><span class="sh-rt">${shTitle(n)}</span><span class="sh-sz">${bytes(i.before)}</span>
        <button class="ib sm" data-shrink="remove" data-id="${i.id}" title="Aus der Liste nehmen">${ic("trash")}</button></div>`);
    });
    if (r.more_queued) rows.push(`<p class="dim small">… und ${r.more_queued} weitere warten</p>`);
    out.push(`<div class="sh-head">Wartet <b>${r.queued}</b></div>` + capList("shrinkq", rows, "weitere", 8, 2));
  }
  // Erledigte: Serien als Summenzeile (aufklappbar), Filme einzeln
  if (fin.length) {
    const row = (i) => {
      const n = shrinkName(i.name, i.kind), open = state.shOpen?.[i.id] ? " open" : "";
      let icon = "check", cls = "done", right;
      if (i.status === "done") right = `${bytes(i.before)} → <b>${bytes(i.after)}</b> <b class="c-green">−${shPct(i.before, i.after)} %</b>`;
      else {
        [icon, cls] = i.status === "failed" ? ["alert", "fail"] : ["skip", "skip"];
        right = `<span class="sh-why">${i.status === "failed" ? "nicht ersetzt" : i.status === "cancelled" ? "abgebrochen" : "übersprungen"}</span>
          <button class="ib sm" data-shrink="retry" data-id="${i.id}" title="Nochmal versuchen">${ic("refresh")}</button>`;
      }
      return `<details class="sh-row f ${cls}" data-shid="${i.id}"${open}><summary>${ic(icon)}<span class="sh-rt">${shTitle(n)}</span><span class="sh-sz">${right}</span></summary>
        <div class="sh-msg">${n.series ? `<b>${esc(n.series)}</b> · ` : ""}${esc(i.msg || "")}</div></details>`;
    };
    const order = [], by = {};
    fin.forEach((i) => {
      const key = shrinkName(i.name, i.kind).movie ? "film:" + i.id : "tv:" + (i.grp || shrinkName(i.name).series);
      if (!by[key]) { by[key] = []; order.push(key); }
      by[key].push(i);
    });
    const rows = order.map((key) => {
      const list = by[key];
      if (key.startsWith("film:")) return row(list[0]);
      const name = key.slice(3), g = r.groups?.[name] || { n: 0, before: 0, after: 0 };
      const bad = list.filter((i) => i.status !== "done").length, gk = "g:" + name;
      const sum = g.n ? `${bytes(g.before)} → <b>${bytes(g.after)}</b> <b class="c-green">−${bytes(g.before - g.after)} (−${shPct(g.before, g.after)} %)</b>` : "";
      return `<details class="sh-row f sg${bad && !g.n ? " skip" : " done"}" data-shid="${esc(gk)}"${state.shOpen?.[gk] ? " open" : ""}>
        <summary>${ic("tv")}<span class="sh-rt"><b>${esc(name)}</b><span class="sh-cnt">${g.n ? `${g.n} ${g.n === 1 ? "Folge" : "Folgen"}` : ""}${bad ? `${g.n ? " · " : ""}<span class="sh-why">${bad} nicht verkleinert</span>` : ""}</span></span>
          <span class="sh-sz">${sum}</span>${ic("arrow")}</summary>
        <div class="sh-sub">${list.map(row).join("")}</div></details>`;
    });
    out.push(`<div class="sh-head">Erledigt <b>${fin.length}</b><button class="linkbtn small" data-shrink="clear">ausblenden</button></div>` + capList("shrinkdone", rows, "weitere", 6, 1));
  }
  if (!run && !queued.length && !fin.length) out.push(`<p class="dim small">Noch nichts in der Warteschlange.</p>`);
  return out.join("");
}
document.addEventListener("toggle", (e) => {
  const d = e.target;
  if (d.matches?.("details[data-shid]")) (state.shOpen ||= {})[d.dataset.shid] = d.open;
}, true);
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-shrink]"), q = e.target.closest("#shrinkCard .seg[data-kind] button"), p = e.target.closest("#shrinkPause, [data-shrink-toggle]");
  if (!b && !q && !p) return;
  if (b?.closest("summary")) e.preventDefault();          // Knopf in einer Zeile: nicht gleichzeitig auf-/zuklappen
  const body = b ? { id: b.dataset.id || "" } : q ? { quality: q.dataset.q } : { paused: !state.shrink?.settings?.paused };
  const act = b ? b.dataset.shrink : "settings";
  if (act === "cancel" && await ask({ title: "Verkleinern abbrechen?", ok: "abbrechen", text: "Die halb fertige Datei wird gelöscht, das Original bleibt unverändert." }) === null) return;
  try { await api(`/api/shrink/${act}`, { method: "POST", body }); loadShrink(); } catch (err) { toast(err.message, true); }
});

function dlItem({ name, pct, meta, cls = "", acts = "", icon = "dot" }) {
  return `<div class="dl-item ${cls}">
    <div class="dl-ico">${ic(icon)}</div>
    <div class="dl-body"><div class="dl-name" title="${esc(name)}">${esc(name)}</div>
      ${pct == null ? "" : `<div class="bar"><i style="width:${Math.min(100, pct).toFixed(1)}%"></i></div>`}
      <div class="dl-meta">${meta}</div></div>
    ${acts ? `<div class="dl-acts">${acts}</div>` : ""}</div>`;
}
// Lange Listen: nur die ersten paar zeigen, der Rest steckt in einem Aufklapp-Menü (bleibt beim Aktualisieren offen/zu).
// Downloads: 5 (bei genau 6 lohnt das Menü nicht); Übersicht: ab 7 Einträgen nur 6 zeigen.
const DL_MAX = 5, WATCH_MAX = 6;
function capList(key, rows, what = "weitere", max = DL_MAX, slack = 1) {
  if (rows.length <= max + slack) return rows.join("");
  const open = state.dlMore?.[key];
  return rows.slice(0, max).join("") + `<details class="dl-more" data-more="${key}" data-what="${what}"${open ? " open" : ""}>
    <summary>${ic("arrow")}<span>${open ? "Weniger anzeigen" : `${rows.length - max} ${what} anzeigen`}</span></summary>
    <div class="dl-more-list">${rows.slice(max).join("")}</div></details>`;
}
document.addEventListener("toggle", (e) => {
  const d = e.target;
  if (!d.matches?.("details[data-more]")) return;
  (state.dlMore ||= {})[d.dataset.more] = d.open;
  $("summary span", d).textContent = d.open ? "Weniger anzeigen" : `${$$(".dl-more-list > *", d).length} ${d.dataset.what} anzeigen`;
}, true);
const metaSpans = (arr) => arr.filter(Boolean).map((x) => `<span>${x}</span>`).join("");
const emptyBox = (icon, text) => `<div class="dl-empty">${ic(icon)}<div>${text}</div></div>`;
// Nur neu zeichnen, wenn sich etwas geändert hat – sonst gehen Klicks verloren (Liste wird alle 2,5 s aktualisiert)
function setHtml(sel, html) { const el = $(sel); if (el.dataset.h !== html) { el.innerHTML = html; el.dataset.h = html; } }
function setPill(sel, cls, text) { const el = $(sel); el.className = "pill " + cls; $("em", el).textContent = text; }

function renderJd(jd) {
  if (!jd.online) {
    const gone = state.dl?.web && !state.dl.web.jd_ok;
    setPill("#jdInfo", gone ? "warn" : "bad", gone ? "nicht installiert" : "offline");
    $("#jdSpeed").textContent = "–"; $("#jdSub").textContent = "";
    setHtml("#jdList", gone ? DL_MISSING("JDownloader") : emptyBox("power", "JDownloader läuft nicht.<br>Starten: Tab „Docker“ → jdownloader2 → Start"));
    return;
  }
  const st = JD_STATE[jd.state] || jd.state, running = jd.state === "RUNNING", paused = /PAUSE/.test(jd.state);
  setPill("#jdInfo", running ? "run" : paused ? "warn" : "ok", st);
  $("#jdSpeed").textContent = jd.speed ? rate(jd.speed) : "–";
  const open = jd.packages.filter((p) => !p.finished).length;
  $("#jdSub").textContent = [jd.limit ? `max. ${rate(jd.limit)}` : "", jd.packages.length ? `${open} offen · ${jd.packages.length - open} fertig` : ""].filter(Boolean).join(" · ");
  showLimit("#jdLimit", jd.limit);
  $("#jdGrab").hidden = !jd.grabber;
  $("#jdGrab").innerHTML = `${ic("play")}${jd.grabber} im Linksammler laden`;
  $("#jdPause").dataset.jd = paused ? "resume" : "pause";
  $("#jdPause").classList.toggle("on", paused);
  $("#jdPause").title = paused ? "Fortsetzen" : "Pause";
  $$("[data-jd=start]")[0].classList.toggle("on", running);
  const xErr = (p) => p.extract?.state === "error";
  const lock = jd.packages.find((p) => xErr(p) && p.extract.password);
  if (lock && state.tab === "downloads") pwAutoAsk("jd", lock.id, lock.name);
  setHtml("#jdList", jd.packages.length ? capList("jd", jd.packages.map((p) => dlItem({
    name: p.name, cls: xErr(p) ? "fail" : p.finished ? "done" : p.running ? "run" : "",
    icon: xErr(p) ? (p.extract.password ? "lock" : "x") : p.finished ? "check" : p.running ? "download" : "clock",
    pct: p.finished ? null : p.total ? (100 * p.loaded) / p.total : 0,
    meta: metaSpans([p.finished ? bytes(p.total) : `${bytes(p.loaded)} / ${bytes(p.total)}`, `${p.files} Datei${p.files === 1 ? "" : "en"}`,
      p.speed ? rate(p.speed) : "", p.eta ? "noch " + eta(p.eta) : "",
      xErr(p) ? `<span class="err${p.extract.password ? " pw" : ""}">${p.extract.password ? "Entpacken: Passwort fehlt oder falsch" : esc(p.extract.text || "Entpacken fehlgeschlagen")}</span>`
        : p.extract?.state === "running" ? esc(p.extract.text || "wird entpackt …") : p.finished ? "fertig" : esc(p.status)]),
    acts: `${xErr(p) ? `<button class="ib" data-pwfix="jd" data-id="${p.id}" data-name="${esc(p.name)}" title="Mit Passwort entpacken">${ic("lock")}</button>` : ""}
      <button class="ib del" data-jdrm="${p.id}" title="Aus der Liste nehmen (Dateien bleiben)">${ic("x")}</button>`,
  }))) : emptyBox("link", "Keine Downloads – Links oben einfügen"));
}

function renderSab(sab) {
  if (!sab.online) {
    const gone = state.dl?.web && !state.dl.web.sab_ok;
    setPill("#sabInfo", gone ? "warn" : "bad", gone ? "nicht installiert" : "offline");
    $("#sabSpeed").textContent = "–"; $("#sabSub").textContent = "";
    setHtml("#sabList", gone ? DL_MISSING("SABnzbd") : emptyBox("power", "SABnzbd antwortet nicht"));
    setHtml("#sabHist", "");
    $("#sabClear").hidden = true;
    return;
  }
  const busy = sab.queue.length && !sab.paused;
  setPill("#sabInfo", sab.paused ? "warn" : busy ? "run" : "ok", sab.paused ? "pausiert" : busy ? "lädt" : "bereit");
  $("#sabSpeed").textContent = busy && sab.speed ? rate(sab.speed) : "–";
  $("#sabSub").textContent = [sab.limit ? `max. ${rate(sab.limit)}` : "", sab.queue.length ? `noch ${sab.sizeleft} · ${sab.timeleft}` : ""].filter(Boolean).join(" · ");
  showLimit("#sabLimit", sab.limit);
  setHtml("#sabList", sab.queue.length ? capList("sab", sab.queue.map((q) => dlItem({
    name: q.name, cls: q.status === "Downloading" ? "run" : "", icon: q.status === "Paused" ? "pause" : q.status === "Downloading" ? "download" : "clock", pct: q.percent,
    meta: metaSpans([`${bytes((q.mb - q.mbleft) * 1048576)} / ${bytes(q.mb * 1048576)}`,
      q.status === "Paused" ? "pausiert" : q.timeleft && q.status === "Downloading" ? "noch " + q.timeleft : esc(q.status)]),
    acts: `<button class="ib" data-sabq="${q.status === "Paused" ? "resume_item" : "pause_item"}" data-id="${esc(q.id)}" title="${q.status === "Paused" ? "Weiter" : "Pause"}">${ic(q.status === "Paused" ? "play" : "pause")}</button>
      <button class="ib del" data-sabq="delete" data-id="${esc(q.id)}" title="Abbrechen und Teil-Dateien löschen">${ic("x")}</button>`,
  })), "weitere in der Warteschlange") : emptyBox("inbox", "Warteschlange leer"));
  const lock = sab.history.find((h) => h.password);
  if (lock && state.tab === "downloads") pwAutoAsk("sab", lock.id, lock.name);
  $("#sabClear").hidden = sab.history.length < 2;
  setHtml("#sabHist", sab.history.length ? capList("sabh", sab.history.map((h) => dlItem({
    name: h.name, cls: h.status === "Completed" ? "done" : h.status === "Failed" ? "fail" : "", icon: h.status === "Completed" ? "check" : h.status === "Failed" ? "x" : "clock",
    meta: metaSpans([h.done ? ago(h.done) : "", h.bytes ? bytes(h.bytes) : "",
      h.status === "Failed" ? `<span class="err${h.password ? " pw" : ""}">${h.password ? "Entpacken: Passwort fehlt oder falsch" : esc(h.error || "fehlgeschlagen")}</span>` : h.status === "Completed" ? "" : esc(h.status)]),
    acts: `${h.status === "Failed" ? `<button class="ib" data-pwfix="sab" data-id="${esc(h.id)}" data-name="${esc(h.name)}" title="Mit Passwort nochmal versuchen">${ic("lock")}</button>` : ""}
      <button class="ib del" data-sabq="history_delete" data-id="${esc(h.id)}" title="Aus dem Verlauf nehmen (Dateien bleiben)">${ic("x")}</button>`,
  })), "ältere") : emptyBox("done", "Noch nichts fertig"));
}

// --- Drosseln: Geschwindigkeit begrenzen (0 = unbegrenzt)
function showLimit(sel, bps) {
  const b = $(sel);
  b.classList.toggle("hot", !!bps);
  b.innerHTML = `${ic("gauge")}<span>${bps ? rate(bps) : "Tempo"}</span>`;
  b.dataset.bps = bps || 0;
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-limit]");
  if (!b) return;
  const prog = b.dataset.limit, name = prog === "jd" ? "JDownloader" : "SABnzbd", MB = 1024 * 1024;
  const key = await sheet(`${name}: Geschwindigkeit begrenzen`, [
    { key: "0", icon: "zap", label: "Unbegrenzt (volle Leitung)" },
    ...[50, 25, 10, 5, 2, 1].map((n) => ({ key: String(n * MB), icon: "gauge", label: `${n} MB/s${n >= 10 ? "" : " – kaum spürbar fürs Netz"}` })),
    { key: "custom", icon: "pencil", label: "Eigener Wert …" },
  ]);
  if (key == null) return;
  let bps = Number(key);
  if (key === "custom") {
    const v = await ask({ title: "Eigene Grenze", text: "Höchstgeschwindigkeit in MB/s (z. B. 7,5). 0 = unbegrenzt.", input: b.dataset.bps > 0 ? String(+(b.dataset.bps / MB).toFixed(1)).replace(".", ",") : "10", ok: "übernehmen" });
    if (v == null) return;
    const n = parseFloat(v.replace(",", "."));
    if (!(n >= 0)) return toast("Bitte eine Zahl eingeben", true);
    bps = Math.round(n * MB);
  }
  dlAction(`/api/dl/${prog}/limit`, { bps }, bps ? `✓ ${name} lädt jetzt mit max. ${rate(bps)}` : `✓ ${name} lädt wieder mit voller Geschwindigkeit`);
});

async function dlAction(url, body = {}, msg) {
  try {
    await api(url, { method: "POST", body });
    if (msg) toast(msg);
    setTimeout(loadDownloads, 400);
    return true;
  } catch (err) { if (!err.cancelled) toast(err.message, true); return false; }
}

$("[data-view=downloads]").addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.jd) return dlAction(`/api/dl/jd/${b.dataset.jd}`, {}, b.dataset.jd === "clear" ? "✓ Fertige ausgeblendet" : null);
  if (b.dataset.jdrm) return dlAction("/api/dl/jd/remove", { ids: [Number(b.dataset.jdrm)] });
  if (b.dataset.sab) return dlAction(`/api/dl/sab/${b.dataset.sab}`);
  if (b.dataset.sabclear) {
    if ((await ask({ title: "Alle fertigen entfernen?", text: "Alle Einträge unter „Zuletzt fertig“ (auch fehlgeschlagene) werden aus der Liste genommen. Die geladenen Dateien bleiben erhalten.", ok: "Alle entfernen" })) === null) return;
    return dlAction("/api/dl/sab/history_clear", {}, "✓ Liste geleert");
  }
  if (b.dataset.sabq) {
    if (b.dataset.sabq === "delete" && (await ask({ title: "Download abbrechen?", text: "Der Download wird abgebrochen und die halb geladenen Dateien gelöscht.", ok: "abbrechen", danger: true })) === null) return;
    return dlAction(`/api/dl/sab/${b.dataset.sabq}`, { id: b.dataset.id });
  }
  if (b.dataset.fb) return openSort(state.fbItems[Number(b.dataset.fb)]);
});

$("#jdAdd").addEventListener("submit", async (e) => {
  e.preventDefault();
  const links = $("#jdLinks").value.trim();
  if (!links) return;
  if (await dlAction("/api/dl/jd/add", { links, password: $("#jdPw").value.trim() }, "✓ An JDownloader übergeben")) { $("#jdLinks").value = ""; $("#jdPw").value = ""; $("#jdPw").hidden = true; }
});
$("#sabAdd").addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = $("#sabUrl").value.trim();
  if (!url) return;
  if (await dlAction("/api/dl/sab/add", { url, password: $("#sabPw").value.trim() }, "✓ An SABnzbd übergeben")) { $("#sabUrl").value = ""; $("#sabPw").value = ""; $("#sabPw").hidden = true; }
});
// Passwortfeld erst zeigen, wenn ein Link drinsteht
for (const [f, pw] of [["#jdLinks", "#jdPw"], ["#sabUrl", "#sabPw"]]) $(f).addEventListener("input", (e) => { if (e.target.value.trim()) $(pw).hidden = false; });
// Entpacken mit Passwort nochmal versuchen
async function pwPrompt(prog, id, name, auto = false) {
  const pw = await ask({ title: auto ? "Passwort zum Entpacken fehlt" : "Entpack-Passwort",
    text: `${auto ? "Keins der gespeicherten Passwörter passt. " : ""}Passwort für „${name}“ – steht meist auf der Seite, von der die Links sind. Es wird auch in der Passwortliste gespeichert.`,
    input: "", ok: "entpacken" });
  if (pw == null) return;
  const sab = prog === "sab";
  dlAction(sab ? "/api/dl/sab/retry" : "/api/dl/jd/extract", { id: sab ? id : Number(id), password: pw }, "✓ Wird mit dem Passwort neu entpackt");
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-pwfix]");
  if (b) pwPrompt(b.dataset.pwfix, b.dataset.id, b.dataset.name);
});
// Pop-up von selbst, sobald ein Download am Passwort scheitert – je Download nur einmal (auch nach Neuladen)
function pwAutoAsk(prog, id, name) {
  let seen = [];
  try { seen = JSON.parse(localStorage.getItem("nmaPwAsked") || "[]"); } catch {}
  const key = `${prog}:${id}`;
  if (seen.includes(key) || $$(".modal").some((m) => !m.hidden)) return;
  seen = [...seen.slice(-50), key];
  try { localStorage.setItem("nmaPwAsked", JSON.stringify(seen)); } catch {}
  pwPrompt(prog, id, name, true);
}
$("#jdGrab").addEventListener("click", () => dlAction("/api/dl/jd/grab_start", {}, "✓ Downloads gestartet"));
$("#jdFileBtn").addEventListener("click", () => $("#jdFile").click());
$("#jdFile").addEventListener("change", (e) => { jdFiles([...e.target.files]); e.target.value = ""; });
// Link-Dateien auf das Eingabefeld ziehen
$("#jdLinks").addEventListener("dragover", (e) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); e.currentTarget.classList.add("drag"); } });
$("#jdLinks").addEventListener("dragleave", (e) => e.currentTarget.classList.remove("drag"));
$("#jdLinks").addEventListener("drop", (e) => {
  if (!e.dataTransfer.files.length) return;
  e.preventDefault();
  e.currentTarget.classList.remove("drag");
  jdFiles([...e.dataTransfer.files]);
});
async function jdFiles(files) {
  for (const f of files) {
    const res = await fetch(`/api/dl/jd/file?name=${encodeURIComponent(f.name)}`, { method: "POST", headers: { "X-NMA": "1" }, body: f, credentials: "same-origin" }).catch(() => null);
    const d = res ? await res.json().catch(() => ({})) : {};
    if (!res || !res.ok) { toast(`${f.name}: ${d.error || "fehlgeschlagen"}`, true); continue; }
    toast(d.container ? `✓ ${f.name}: Container wird entschlüsselt – Downloads starten gleich` : `✓ ${f.name}: ${d.links} Link(s) an JDownloader übergeben`);
  }
  setTimeout(loadDownloads, 1500);
}
$("#sabNzbBtn").addEventListener("click", () => $("#sabNzb").click());
$("#sabNzb").addEventListener("change", async (e) => {
  for (const f of e.target.files) {
    const res = await fetch(`/api/dl/sab/nzb?name=${encodeURIComponent(f.name)}`, { method: "POST", headers: { "X-NMA": "1" }, body: f, credentials: "same-origin" }).catch(() => null);
    const d = res ? await res.json().catch(() => ({})) : {};
    toast(res && res.ok ? `✓ ${f.name} an SABnzbd übergeben` : d.error || "Hochladen fehlgeschlagen", !(res && res.ok));
  }
  e.target.value = "";
  setTimeout(loadDownloads, 600);
});

// --- FileBot: fertige Downloads einsortieren
async function loadFinished() {
  if (areaOff("downloads") || areaOff("sort")) return;
  let r;
  try { r = await api("/api/dl/finished"); } catch (err) { $("#fbList").innerHTML = emptyBox("alert", esc(err.message)); return; }
  state.fb = r;
  if (!r.sort) {      // Ziele und Namen kommen aus Jellyfin – ohne Jellyfin gibt es nichts einzusortieren
    state.fbItems = [];
    setPill("#fbInfo", "warn", "braucht Jellyfin");
    setHtml("#fbLicense", "");
    $("#fbList").innerHTML = emptyBox("info", `Zum Einsortieren braucht bob Jellyfin.<br>Einrichten im Terminal: <span class="mono">bash ~/.local/share/nodemaster-admin/paket/install.sh --jellyfin</span><br>Fertige Downloads findest du solange im Tab „Dateien“.`);
    return;
  }
  state.fbItems = r.items.filter((it) => it.videos);      // nur Ordner/Dateien mit Videos – Programme usw. interessieren hier nicht
  // Titel erkennt FileBot (mit gültiger Lizenz) oder bob selbst über TMDB
  const lic = r.license, eng = r.engine, soon = lic.ok && lic.until && (new Date(lic.until) - Date.now()) / 864e5 < 14;
  setPill("#fbInfo", eng && !(soon && !r.tmdb) ? "ok" : "warn", eng === "filebot" ? `FileBot-Lizenz bis ${lic.until || "?"}` : eng ? "erkennt Titel über TMDB" : "TMDB-Schlüssel fehlt");
  const licBtn = `<button class="btn sm" id="fbLicBtn">${ic("key")} FileBot-Lizenz einspielen</button><input type="file" id="fbLicFile" accept=".psm,.txt" hidden>`;
  const keyForm = `<form id="fbTmdb" class="find-key"><input name="key" placeholder="TMDB-Schlüssel" aria-label="TMDB-Schlüssel" autocomplete="off" spellcheck="false"><button class="btn sm primary">Speichern</button></form>`;
  const how = "Kostenlos: themoviedb.org → Konto anlegen → Einstellungen → API → Schlüssel anfordern.";
  setHtml("#fbLicense", !eng ? `<div class="bk-warn">Damit bob Filme und Serien erkennt, braucht es einen <b>TMDB-Schlüssel</b>. ${how}
      ${keyForm}<details class="fb-lic"><summary>Ich habe eine FileBot-Lizenz</summary>${licBtn}</details></div>`
    : eng === "filebot" && soon && !r.tmdb ? `<div class="bk-warn">Die FileBot-Lizenz läuft am ${esc(lic.until)} ab. Mit einem TMDB-Schlüssel macht bob danach selbst weiter. ${how}${keyForm}</div>`
    : eng === "filebot" && soon ? `<details class="fb-lic" open><summary>Die FileBot-Lizenz läuft am ${esc(lic.until)} ab. Neue Lizenz hier einspielen, sonst erkennt bob die Titel danach selbst.</summary>${licBtn}</details>`
    : eng === "tmdb" ? `<details class="fb-lic"><summary>${lic.until ? `FileBot-Lizenz abgelaufen oder ungültig (${esc(lic.until)}) – bob erkennt die Titel selbst` : "FileBot-Lizenz verwenden (freiwillig)"}</summary>${licBtn}</details>` : "");
  // Eine Karte; bei „ganze Serie“ stecken die Staffel-Karten darunter zum Aufklappen
  const card = (it, i) => `<div class="fb-card ${it.series ? "fb-series" : ""}">
      ${posterHtml(it, it.series ? "tv" : guessKind(it.name), !!eng)}
      <div class="fb-info"><div class="dl-name" title="${esc(it.name)}">${esc(prettyName(it.name))}${it.series ? ` <span class="fb-tag">ganze Serie</span>` : ""}</div>
        <div class="dl-meta">${metaSpans([bytes(it.size), it.series ? `${it.seasons} Staffeln · ${it.paths.length} Folgen` : it.group ? `${it.paths.length} Folgen` : it.videos > 1 ? `${it.videos} Videos` : "", ago(it.mtime)])}</div>
        ${it.group ? `<div class="fb-eps" title="${it.series ? "Staffel · Anzahl Folgen" : "Einzeln geladene Folgen – werden zusammen einsortiert"}">${it.episodes.map((e) => `<span>${esc(e)}</span>`).join("")}</div>`
          : `<div class="fb-rel mono" title="${esc(it.name)}">${esc(it.name)}</div>`}
        <button class="btn primary" data-fb="${i}" ${eng ? "" : "disabled"}>${it.series ? "Ganze Serie einsortieren" : it.group ? "Alle Folgen einsortieren" : "Einsortieren"}</button></div></div>`;
  const idx = new Map(state.fbItems.map((it, i) => [it, i]));
  $("#fbList").innerHTML = state.fbItems.length ? state.fbItems.filter((it) => !it.in_series).map((it) => {
    if (!it.series) return card(it, idx.get(it));
    const members = state.fbItems.filter((m) => m.in_series && it.members.includes(m.path));
    return `<div class="fb-series-wrap">${card(it, idx.get(it))}
      <details class="dl-more fb-members" data-more="fbs-${esc(it.path)}" data-what="Karten einzeln"${state.dlMore?.[`fbs-${it.path}`] ? " open" : ""}><summary>${ic("arrow")}<span>${state.dlMore?.[`fbs-${it.path}`] ? "Weniger anzeigen" : `${members.length} Karten einzeln anzeigen`}</span></summary>
        <div class="dl-more-list">${members.map((m) => card(m, idx.get(m))).join("")}</div></details></div>`;
  }).join("") : emptyBox("done", "Alles einsortiert – keine neuen Filme oder Serien im Download-Ordner");
  wirePosters($("#fbList"));
}
// Cover von TheMovieDB (der Server erkennt den Titel und speichert das Bild zwischen)
const posterUrl = (it, kind) => `/api/dl/poster?${new URLSearchParams({ path: it.path, kind })}`;
function posterHtml(it, kind, load = true) {
  return `<div class="fb-poster">${ic(kind === "tv" ? "tv" : "film")}${load ? `<img loading="lazy" alt="" src="${esc(posterUrl(it, kind))}">` : ""}</div>`;
}
function wirePosters(root) {
  $$(".fb-poster img", root).forEach((img) => {
    img.addEventListener("load", () => img.classList.add("ok"));
    img.addEventListener("error", () => img.remove());
  });
}
// „Die.Schatzinsel.2026.S01.GERMAN.DL.1080p…“ → „Die Schatzinsel 2026 S01“ (Release-Kram weg)
function prettyName(n) {
  const m = n.replace(/\.(mkv|mp4|avi|m4v)$/i, "").split(/[._ ]+/);
  const stop = m.findIndex((w) => /^(german|deutsch|dl|ac3|eac3|dts|720p|1080p|2160p|4k|uhd|web|webrip|web-dl|bluray|bdrip|hdtv|x264|x265|h264|h265|hevc|multi|dubbed)$/i.test(w));
  return (stop > 0 ? m.slice(0, stop) : m).join(" ");
}
$("#fbRefresh").addEventListener("click", loadFinished);

document.addEventListener("click", (e) => { if (e.target.closest("#fbLicBtn")) $("#fbLicFile").click(); });
$("#fbLicense").addEventListener("submit", async (e) => {
  if (e.target.id !== "fbTmdb") return;
  e.preventDefault();
  try {
    await api("/api/dl/filebot/tmdb", { method: "POST", body: { key: e.target.key.value.trim() } });
    toast("✓ TMDB-Schlüssel gespeichert");
    loadFinished();
  } catch (err) { toast(err.message, true); }
});
document.addEventListener("change", async (e) => {
  if (e.target.id !== "fbLicFile" || !e.target.files[0]) return;
  const text = await e.target.files[0].text();
  if (await startJob("/api/dl/filebot/license", { text })) state.fbReload = true;
});

function guessKind(name) { return /\bS\d{1,2}E\d{1,3}\b|\bS\d{1,2}\b|staffel|season|\d{1,2}x\d{2}/i.test(name) ? "tv" : "movie"; }

function openSort(it) {
  if (!it) return;
  // Staffel-/Serien-Karten sind immer Serien (der Name „Slow Horses“ allein verrät das nicht)
  state.fbSel = { item: it, kind: it.series || it.group ? "tv" : guessKind(it.name), preview: null };
  $("#fbTitle").textContent = prettyName(it.name);
  $("#fbTitle").title = it.name;
  $("#fbError").textContent = "";
  $("#fbQuery").value = "";
  $("#fbManual").hidden = true;
  state.fbSel.pick = null;
  state.fbSel.into = null;
  fbKind(state.fbSel.kind);
  $("#fbModal").hidden = false;
  fbShrinkBusy();
  if (state.fb.engine) $("#fbForm").requestSubmit();     // gleich automatisch Bibliothek/Platte vorschlagen
}
function fbKind(kind) {
  state.fbSel.kind = kind;
  state.fbSel.auto = true;
  $("#fbPoster").outerHTML = posterHtml(state.fbSel.item, kind).replace('class="fb-poster"', 'class="fb-poster" id="fbPoster"');
  wirePosters($("#fbModal"));
  $$("#fbKind button").forEach((b) => b.classList.toggle("active", b.dataset.k === kind));
  const libs = state.fb.libraries.filter((l) => l.kind === kind);
  $("#fbLib").innerHTML = libs.map((l) => `<option value="${esc(l.name)}">${esc(l.name)}</option>`).join("") || `<option value="">(keine passende Bibliothek)</option>`;
  fbLib();
}
function fbLib() {
  const lib = state.fb.libraries.find((l) => l.name === $("#fbLib").value && l.kind === state.fbSel.kind);
  $("#fbDest").innerHTML = (lib?.locations || []).map((l) => `<option value="${esc(l.path)}">${esc(l.drive)} – ${bytes(l.free)} frei</option>`).join("");
  fbReset();
}
try { $("#fbShrink").checked = localStorage.getItem("nma_shrink") === "1"; } catch { /* egal */ }
// Hinweis, wenn die Grafikkarte schon arbeitet: Datei wird erst danach umgewandelt (und erst dann einsortiert)
async function fbShrinkBusy() {
  const el = $("#fbShrinkBusy");
  if (!$("#fbShrink").checked) { el.hidden = true; return; }
  let st;
  try { st = await api("/api/shrink"); } catch { el.hidden = true; return; }
  const run = (st.items || []).find((i) => i.status === "running");
  if (!run) { el.hidden = true; return; }
  const eta = st.current?.eta ? ` · noch ca. ${dur(st.current.eta)}` : "";
  const rest = st.queued ? ` Die Warteschlange (${st.queued} Dateien) wartet so lange.` : "";
  el.innerHTML = `${ic("clock")}<span>Gerade wird schon umgewandelt: <b>${esc(prettyName(run.name))}</b>${eta}. ` +
    `Deine Datei kommt direkt danach dran und wird erst nach dem Verkleinern einsortiert.${rest}</span>`;
  el.hidden = false;
}
$("#fbShrink").addEventListener("change", fbShrinkBusy);
function fbReset() { $("#fbReplaceRow").hidden = true; state.fbSel.preview = null; $("#fbResult").innerHTML = ""; $("#fbGo").hidden = true; $("#fbError").textContent = ""; }
document.addEventListener("click", (e) => {
  const pk = e.target.closest("[data-pick]");
  if (pk) { state.fbSel.pick = Number(pk.dataset.pick); return $("#fbForm").requestSubmit(); }
  const sg = e.target.closest("[data-suggest]");
  if (!sg) return;
  $("#fbQuery").value = sg.dataset.suggest;
  $("#fbForm").requestSubmit();
});
document.addEventListener("click", (e) => {
  if (e.target.id !== "fbOpenDir") return;
  const it = state.fbSel.item;
  $("#fbModal").hidden = true;
  setTab("files");
  loadFiles(it.group ? it.base : it.dir ? it.path : it.base);
});
$("#fbKind").addEventListener("click", (e) => { const b = e.target.closest("[data-k]"); if (b) fbKind(b.dataset.k); });
$("#fbLib").addEventListener("change", () => { state.fbSel.auto = false; fbLib(); });
$("#fbDest").addEventListener("change", () => { state.fbSel.auto = false; fbReset(); });
function fbSelect(libName, dest) {
  const lib = state.fb.libraries.find((l) => l.name === libName && l.kind === state.fbSel.kind);
  if (!lib) return;
  $("#fbLib").value = lib.name;
  $("#fbDest").innerHTML = lib.locations.map((l) => `<option value="${esc(l.path)}">${esc(l.drive)} – ${bytes(l.free)} frei</option>`).join("");
  $("#fbDest").value = dest;
}
$("#fbClose").addEventListener("click", () => ($("#fbModal").hidden = true));

$("#fbForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  fbReset();
  const dest = $("#fbDest").value;
  if (!dest && !state.fbSel.auto) return ($("#fbError").textContent = "Bitte Bibliothek und Platte wählen.");
  const btn = $("#fbPrev");
  btn.classList.add("busy"); btn.innerHTML = `${ic("search")} Suche läuft …`;
  const token = [...crypto.getRandomValues(new Uint8Array(8))].map((b) => b.toString(16).padStart(2, "0")).join("");
  const stopLoader = fbLoader(token);
  try {
    const query = $("#fbQuery").value.trim();
    const r = await api("/api/dl/filebot/preview", { method: "POST", body: { src: state.fbSel.item.paths || state.fbSel.item.path, dest, kind: state.fbSel.kind, query, auto: state.fbSel.auto, pick: state.fbSel.pick, into: state.fbSel.into, token } });
    stopLoader();
    if (r.lib) fbSelect(r.lib, r.dest);
    if (!r.licensed) { $("#fbError").textContent = "FileBot-Lizenz fehlt oder ist ungültig."; return; }
    if (!r.id) {
      // Nicht sicher → nichts umbenennen, sondern sagen, was nicht passt
      $("#fbManual").hidden = false;
      if (!query && r.guess?.title) $("#fbQuery").placeholder = `z. B. ${r.guess.title}${r.guess.year ? " " + r.guess.year : ""}`;
      const list = r.unsure.length ? r.unsure : [{ file: state.fbSel.item.name, reason: "Nichts Passendes gefunden" }];
      if (r.candidates?.length) return fbPicker(r.candidates);
      if (r.similar?.length && !r.unsure.length) return fbSimilar(r);
      $("#fbResult").innerHTML = `<div class="fb-unsure"><b>${ic("alert")} Nicht sicher erkannt – es wurde nichts umbenannt.</b>
          ${list.slice(0, 8).map((u) => `<div class="mono small">${esc(u.file)}<br><span>→ ${esc(u.reason)}</span>
            ${u.ai_reason ? `<div class="fb-ai">${ic("sparkle")} Claude: ${esc(u.ai_reason)}</div>` : ""}
            ${u.suggest ? `<button class="btn sm" type="button" data-suggest="${esc(u.suggest)}">„${esc(u.suggest)}“ übernehmen und neu prüfen</button>` : ""}</div>`).join("")}
          ${r.ai_error ? `<div class="small dim">${ic("sparkle")} Zweite Meinung nicht möglich: ${esc(r.ai_error)}</div>` : ""}
          ${r.candidates?.length ? `<div class="small">Es gibt mehrere Titel mit diesem Namen – welcher ist es?</div>
            <div class="fb-picks">${r.candidates.map((c) => `<button class="btn sm" type="button" data-pick="${c.id}">${esc(c.name)} <span class="dim">· ${esc(c.info)} · TMDB ${c.id}</span></button>`).join("")}</div>` : ""}
          ${list.length > 8 ? `<div class="small">… und ${list.length - 8} weitere</div>` : ""}
          <div class="small">Trag oben den richtigen Titel ein (am besten mit Jahr) und drück nochmal „Vorschau“ – oder sortiere es von Hand ein.</div>
          <button class="btn sm" type="button" id="fbOpenDir">${ic("folder")} Im Dateimanager öffnen</button></div>
        ${r.moves.length ? `<div class="dim small">Diese Zuordnung wäre es gewesen:</div>` + r.moves.slice(0, 5).map((m) => `<div class="fb-move"><div class="from">${esc(baseName(m.from))}</div><div class="to">→ ${esc(m.to.replace(r.dest + "/", ""))}</div></div>`).join("") : ""}`;
      return;
    }
    state.fbSel.preview = r.id;
    let head = "";
    if (r.existing) {
      // Serie gibt es schon → Auswahl auf die vorhandene Bibliothek/Platte umstellen
      const x = r.existing;
      head = `<div class="fb-exist">${ic("tv")} Die Serie gibt es schon: <b>„${esc(x.folder)}“</b> auf <b>${esc(x.drive)}</b> (${esc(x.lib)}) – die neuen Folgen kommen dort dazu.
        ${x.others.length ? `<small>Außerdem gefunden: ${x.others.map((o) => `${esc(o.folder)} auf ${esc(o.drive)}`).join(", ")}</small>` : ""}</div>`;
    }
    if (r.existing?.chosen) head = head.replace("Die Serie gibt es schon:", "Von dir gewählt:");
    if (r.new_series && !r.namesakes?.length) {
      const nm = (r.moves[0]?.to || "").replace(r.dest + "/", "").split("/")[0];
      head += `<div class="bk-warn">${ic("folder")} <b>Neue Serie:</b> „${esc(nm)}“ gibt es noch auf keiner Platte – der Ordner wird neu angelegt.
        <small>Hast du sie doch schon (unter anderem Namen)? Dann oben „Richtiger Titel“ eintragen oder im Dateimanager nachsehen.</small></div>`;
    }
    if (r.namesakes?.length) {
      head += `<div class="fb-exist">${ic("tv")} Gleichnamige, aber <b>andere</b> Serie gefunden: ${r.namesakes.map((n) => `„${esc(n.folder)}“${n.year ? ` (${esc(n.year)})` : ""} auf ${esc(n.drive)}`).join(", ")}.
        Damit nichts vermischt wird, bekommt diese Serie einen eigenen Ordner mit Jahr.</div>`;
    }
    if (r.autopick) head += `<div class="fb-ok">${ic("check")} Mehrere Titel mit diesem Namen – genommen wurde <b>„${esc(r.autopick.name)}“</b>, weil ${r.autopick.owned ? "du die Serie schon in Jellyfin hast" : "er genau wie die Datei heißt"}.
      <span class="small dim">Falsch? Oben bei „Richtiger Titel“ den Namen mit Jahr eintragen.</span></div>`;
    if (r.filter && /^y ==/.test(r.filter)) head += `<div class="small dim">Mehrere Titel mit gleichem Namen – das Jahr ${esc(r.filter.slice(5))} aus dem Dateinamen hat entschieden.</div>`;
    if (r.suggestion) {
      head += r.suggestion.lib
        ? `<div class="fb-sug">${ic("library")} Vorschlag: <b>${esc(r.suggestion.lib)}</b> auf <b>${esc(r.dest.split("/")[3] || "")}</b> – ${esc(r.suggestion.reason)}<small>Passt nicht? Oben einfach Bibliothek oder Platte ändern.</small></div>`
        : `<div class="bk-warn">${ic("library")} ${esc(r.suggestion.reason)}</div>`;
    }
    if (r.duplicates?.length) {
      const small = r.duplicates.filter((d) => d.smaller), big = r.duplicates.filter((d) => !d.smaller);
      const list = (ds) => ds.map((d) => `<b>${esc(baseName(d.path))}</b> auf ${esc(d.drive)} (${esc(d.lib)}${d.size ? ", " + bytes(d.size) : ""})`).join(", ");
      if (small.length) head += `<div class="fb-sug">${ic("copy")} Diesen Film gibt es schon in <b>kleinerer</b> Fassung: ${list(small)}.
        <small>Mit „Größere Dateien ersetzen“ (unten) wird die alte Fassung nach dem Einsortieren gelöscht.</small></div>`;
      if (big.length) head += `<div class="bk-warn">${ic("copy")} Diesen Film gibt es schon${small.length ? " außerdem" : ""}: ${list(big)}.
        Die vorhandene Datei ist gleich groß oder größer – einsortieren heißt, du hast ihn doppelt.</div>`;
    }
    if (r.confirmed?.length) {
      head += `<div class="fb-ok">${ic("sparkle")} Von Claude geprüft und bestätigt:${r.confirmed.map((c) => `<div class="small"><b>${esc(c.to)}</b> – ${esc(c.ai_reason)}</div>`).join("")}</div>`;
    }
    // Schon vorhanden (gleich groß) → wird übersprungen, der Download ist doppelt
    const VIDEO_RE = /\.(mkv|mp4|avi|m4v|mov|ts|wmv|webm|mpg|mpeg)$/i;
    const vid = (m) => VIDEO_RE.test(m.from);
    const fresh = r.moves.filter((m) => !m.exists), same = r.moves.filter((m) => m.exists && m.same && vid(m)).length;
    const repl = r.moves.filter((m) => m.exists && m.replace && vid(m)), small = r.moves.filter((m) => m.exists && m.smaller).length;
    if (same) head += `<div class="fb-ok">${ic("check")} <b>${same === 1 ? "Ein Video ist" : same + " Videos sind"} schon genau so in der Bibliothek</b> (gleicher Name, gleiche Größe) – wird übersprungen.</div>`;
    if (repl.length) head += `<div class="fb-sug">${ic("refresh")} <b>${repl.length === 1 ? "Eine Datei gibt" : repl.length + " Dateien gibt"} es schon – die neue ist größer</b> (meist bessere Qualität).
      <small>Mit „Größere Dateien ersetzen“ (unten) kommt die neue an ihre Stelle, die alte wird gelöscht.</small></div>`;
    if (small) head += `<div class="fb-ok">${ic("check")} <b>${small === 1 ? "Ein Video gibt" : small + " Videos gibt"} es schon in größerer Fassung</b> – die vorhandene bleibt, der Download wird nicht gebraucht.</div>`;
    const sz = (m) => `${bytes(m.new_size)} statt ${bytes(m.old_size)}`;
    const tag = (m) => !m.exists ? "→ " : m.same ? `${ic("check")} schon da: ` : m.smaller ? `${ic("check")} bleibt (vorhandene ist größer, ${bytes(m.old_size)}): `
      : m.replace && vid(m) ? `<span class="rep">${ic("refresh")} ersetzen (${sz(m)}):</span> ` : `${ic("check")} schon da: `;
    $("#fbResult").innerHTML = head + r.moves.map((m) => `<div class="fb-move${m.exists && !(m.replace && vid(m)) ? " have" : ""}"><div class="from">${esc(baseName(m.from))}</div><div class="to">${tag(m)}${esc(m.to.replace(r.dest + "/", ""))}</div>${m.old_path ? `<div class="from">vorhanden als: ${esc(baseName(m.old_path))}</div>` : ""}</div>`).join("");
    const canRepl = repl.length || r.duplicates?.some((d) => d.smaller);
    $("#fbReplaceRow").hidden = !canRepl;
    $("#fbReplace").checked = true;
    const goLabel = () => {
      const n = fresh.length + ($("#fbReplace").checked ? repl.length : 0);
      $("#fbGo").innerHTML = n ? `${ic("check")} ${n} Datei(en) jetzt einsortieren` : `${ic("broom")} Doppelten Download aufräumen`;
    };
    $("#fbReplace").onchange = goLabel;
    if (!fresh.length && !repl.length) $("#fbCleanup").checked = true;
    $("#fbGo").hidden = false;
    goLabel();
  } catch (err) { stopLoader(); $("#fbError").textContent = err.message; }
  finally { stopLoader(); btn.classList.remove("busy"); btn.innerHTML = `${ic("search")} Vorschau`; }
});

// Sicherheitsnetz: keine sichere Serie gefunden, aber ähnlich heißende Ordner → fragen, bevor ein neuer Ordner entsteht
function fbSimilar(r) {
  const to = r.moves.find((m) => VIDEO_EXT.test(m.from)) || r.moves[0];
  const name = to.to.replace(r.dest + "/", "").split("/")[0];
  $("#fbResult").innerHTML = `<div class="fb-sim">
    <b>${ic("alert")} Gibt es „${esc(name)}“ vielleicht schon unter anderem Namen?</b>
    <span class="small">Jellyfin kennt die Serie noch nicht sicher – diese Ordner heißen ähnlich. Ist es einer davon, kommen die Folgen dorthin.</span>
    <div class="fb-sim-list">${r.similar.map((h) => `<button class="fb-sim-it" type="button" data-into="${esc(h.path)}">
        ${ic("tv")}<span><b>${esc(h.folder)}</b><small>${esc(h.drive)} · ${esc(h.lib)}${h.seasons ? ` · ${h.seasons} Staffel${h.seasons === 1 ? "" : "n"}` : ""}${h.has_season ? ` · <b class="ok">hat schon diese Staffel</b>` : ""}</small></span>${ic("arrow")}</button>`).join("")}</div>
    <button class="btn sm" type="button" data-into="new">${ic("folder")} Nein – neue Serie „${esc(name)}“ anlegen</button></div>`;
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-into]");
  if (!b) return;
  state.fbSel.into = b.dataset.into;
  $("#fbForm").requestSubmit();
});
const VIDEO_EXT = /\.(mkv|mp4|avi|m4v|mov|ts|wmv|webm|mpg|mpeg)$/i;

// Auswahl bei gleichnamigen Titeln: Kacheln mit Cover, Jahr, Staffeln/Folgen und Link zu TheMovieDB
function fbPicker(cands) {
  const kind = state.fbSel.kind, tv = kind === "tv";
  const facts = (info) => {
    const eps = /(\d+) episodes?/.exec(info), seasons = new Set([...info.matchAll(/(\d+)x\d+/g)].map((m) => m[1])).size;
    return eps ? [seasons ? `${seasons} Staffel${seasons === 1 ? "" : "n"}` : "", `${eps[1]} Folge${eps[1] === "1" ? "" : "n"}`].filter(Boolean).join(" · ") : info;
  };
  $("#fbManual").hidden = false;
  $("#fbResult").innerHTML = `<div class="fb-pick">
      <div class="fb-pick-head">${ic(tv ? "tv" : "film")}<div><b>${tv ? "Welche Serie" : "Welcher Film"} ist es?</b>
        <small>Es gibt mehrere Titel mit diesem Namen. Tipp auf den richtigen – danach wird nochmal genau geprüft.</small></div></div>
      <div class="fb-pick-list">${cands.map((c) => `
        <div class="fb-cand${c.match ? " best" : ""}" role="button" tabindex="0" data-pick="${c.id}">
          <span class="fb-poster">${ic(tv ? "tv" : "film")}<img alt="" src="/api/dl/poster?${new URLSearchParams({ id: c.id, kind })}"></span>
          <span class="fb-cand-body">
            ${c.match ? `<span class="fb-cand-tag">${ic("check")} heißt genau wie die Datei</span>` : ""}
            <span class="fb-cand-name">${esc(c.name)} <span class="fb-cand-year" data-year="${c.id}"></span></span>
            <span class="fb-cand-facts">${esc(facts(c.info))}</span>
            <a class="fb-cand-link" href="https://www.themoviedb.org/${tv ? "tv" : "movie"}/${c.id}" target="_blank" rel="noopener">${ic("external")} bei TheMovieDB ansehen</a>
          </span>
          <span class="fb-cand-go">${ic("arrow")}</span>
        </div>`).join("")}</div>
      <div class="small dim">Nicht dabei? Oben bei „Richtiger Titel“ den Namen eintragen (am besten mit Jahr) und „Vorschau“ drücken.</div>
    </div>`;
  wirePosters($("#fbResult"));
  for (const c of cands) {
    api(`/api/dl/idinfo?${new URLSearchParams({ id: c.id, kind })}`).then((i) => {
      const el = $(`[data-year="${c.id}"]`);
      if (el && i.year) el.textContent = `(${i.year})`;
    }).catch(() => {});
  }
}
document.addEventListener("click", (e) => { if (e.target.closest(".fb-cand-link")) e.stopPropagation(); }, true);

// Ladebildschirm während der Vorschau: zeigt den aktuellen Schritt (fragt den Server alle 0,7 s)
const FB_STEPS = [["search", "Titel suchen"], ["info", "Infos laden"], ["place", "Platz finden"], ["check", "Prüfen"]];
function fbLoader(token) {
  const t0 = Date.now();
  $("#fbResult").innerHTML = `<div class="fb-load">
      <div class="fbl-anim"><span></span><span></span>${ic(state.fbSel.kind === "tv" ? "tv" : "film")}</div>
      <div class="fbl-text" id="fblText">Es geht los …</div>
      <div class="fbl-steps" id="fblSteps"></div>
      <div class="fbl-time" id="fblTime"></div></div>`;
  let stopped = false;
  const tick = async () => {
    let st = {};
    try { st = await api(`/api/dl/filebot/stage?t=${token}`); } catch { /* egal */ }
    if (stopped || !$("#fblText")) return;
    const secs = Math.round((Date.now() - t0) / 1000);
    if (st.text) $("#fblText").textContent = st.text;
    const reached = st.steps || [];
    setHtml("#fblSteps", FB_STEPS.map(([k, label]) => {
      const cls = k === st.key ? "run" : reached.includes(k) ? "ok" : "wait";
      return `<span class="fbl-step ${cls}">${cls === "ok" ? ic("check") : cls === "run" ? "<b></b>" : "<i></i>"}${label}</span>`;
    }).join(""));
    $("#fblTime").textContent = `${secs} s` + (secs > 25 && st.key === "search" ? " · beim ersten Mal dauert es etwas länger" : "");
  };
  tick();
  const timer = setInterval(tick, 700);
  return () => { stopped = true; clearInterval(timer); $(".fb-load")?.remove(); };
}
$("#fbGo").addEventListener("click", async () => {
  if (!state.fbSel.preview) return;
  try { localStorage.setItem("nma_shrink", $("#fbShrink").checked ? "1" : "0"); } catch { /* egal */ }
  if (await startJob("/api/dl/filebot/run", { id: state.fbSel.preview, cleanup: $("#fbCleanup").checked, replace: !$("#fbReplaceRow").hidden && $("#fbReplace").checked, shrink: $("#fbShrink").checked, name: prettyName(state.fbSel.item.name) })) {
    $("#fbModal").hidden = true;
    state.fbReload = true;
  }
});

// --- Premium-Konten (JDownloader) und Usenet-Server (SABnzbd)
const fmtDay = (ts) => new Date(ts * 1000).toLocaleDateString("de-DE");
async function openAccounts(prog) {
  state.accProg = prog;
  $("#accTitle").textContent = prog === "jd" ? "JDownloader – Premium-Konten" : prog === "pw" ? "Entpack-Passwörter" : "SABnzbd – Usenet-Server";
  $("#jdAccForm").hidden = prog !== "jd";
  $("#sabAccForm").hidden = prog !== "sab";
  $("#pwForm").hidden = prog !== "pw";
  $("#accError").textContent = "";
  $("#accList").innerHTML = `<div class="dl-empty">Lade …</div>`;
  sabFormReset();
  $("#accModal").hidden = false;
  if (prog === "jd" && !$("#jdHosters").options.length) {
    api("/api/dl/hosters").then((r) => { $("#jdHosters").innerHTML = r.hosters.map((h) => `<option value="${esc(h)}">`).join(""); }).catch(() => {});
  }
  loadAccounts();
}
async function loadAccounts() {
  if (state.accProg === "pw") return loadPasswords();
  let r;
  try { r = await api("/api/dl/accounts"); } catch (err) { $("#accError").textContent = err.message; return; }
  state.acc = r;
  if (state.accProg === "jd") {
    const jd = r.jd;
    $("#accList").innerHTML = !jd.online ? `<div class="dl-empty">JDownloader läuft nicht.</div>` : jd.accounts.length ? jd.accounts.map((a) => {
      const okish = !a.errtype && a.enabled;
      const meta = [a.user, a.until ? `gültig bis ${fmtDay(a.until)}` : "", a.left != null ? `${bytes(a.left)}${a.max ? " / " + bytes(a.max) : ""} Traffic` : "",
        !a.enabled ? "ausgeschaltet" : a.error ? `<span class="bad">✗ ${esc(a.error)}</span>` : `<span class="ok">✓ ok</span>`];
      return dlItem({
        name: a.hoster, cls: a.enabled ? (okish ? "done" : a.error ? "fail" : "") : "acc-off",
        meta: meta.filter(Boolean).map((x) => `<span>${x.startsWith("<") ? x : esc(x)}</span>`).join(""),
        acts: `<button class="ib" data-acc="refresh" data-id="${a.id}" title="Konto prüfen">${ic("refresh")}</button>
          <button class="ib" data-acc="${a.enabled ? "disable" : "enable"}" data-id="${a.id}" title="${a.enabled ? "Ausschalten" : "Einschalten"}">${ic(a.enabled ? "pause" : "play")}</button>
          <button class="ib del" data-acc="remove" data-id="${a.id}" title="Löschen">${ic("x")}</button>`,
      });
    }).join("") : `<div class="dl-empty">Noch keine Premium-Konten.</div>`;
  } else {
    const sab = r.sab;
    $("#accList").innerHTML = !sab.online ? `<div class="dl-empty">SABnzbd antwortet nicht.</div>` : sab.servers.length ? sab.servers.map((x, i) => dlItem({
      name: `${x.host}:${x.port}`, cls: x.enabled ? "done" : "acc-off",
      meta: [x.user, `${x.connections} Verbindungen`, x.ssl ? "SSL" : "ohne SSL", x.expires ? `läuft ab ${x.expires}` : "", x.enabled ? "" : "ausgeschaltet"]
        .filter(Boolean).map((t) => `<span>${esc(t)}</span>`).join(""),
      acts: `<button class="ib" data-srv="test" data-i="${i}" title="Verbindung testen">${ic("plug")}</button>
        <button class="ib" data-srv="edit" data-i="${i}" title="Bearbeiten">${ic("pencil")}</button>
        <button class="ib" data-srv="${x.enabled ? "disable" : "enable"}" data-i="${i}" title="${x.enabled ? "Ausschalten" : "Einschalten"}">${ic(x.enabled ? "pause" : "play")}</button>
        <button class="ib del" data-srv="delete" data-i="${i}" title="Löschen">${ic("x")}</button>`,
    })).join("") : `<div class="dl-empty">Noch kein Usenet-Server eingetragen.</div>`;
  }
}
async function accPost(prog, act, body, msg) {
  $("#accError").textContent = "";
  try {
    const r = await api(`/api/dl/acc/${prog}/${act}`, { method: "POST", body });
    if (msg) toast(msg);
    loadAccounts();
    if (act === "refresh") setTimeout(loadAccounts, 4000);
    return r;
  } catch (err) { if (!err.cancelled) $("#accError").textContent = err.message; return null; }
}
$("#jdAccBtn").addEventListener("click", () => openAccounts("jd"));
$$("[data-pwlist]").forEach((b) => b.addEventListener("click", () => openAccounts("pw")));
async function loadPasswords() {
  let r;
  try { r = await api("/api/dl/passwords"); } catch (err) { $("#accError").textContent = err.message; $("#accList").innerHTML = ""; return; }
  $("#accList").innerHTML = r.passwords.length ? r.passwords.map((p) => dlItem({
    name: p, icon: "lock", meta: "",
    acts: `<button class="ib del" data-pwrm="${esc(p)}" title="Aus der Liste löschen">${ic("x")}</button>`,
  })).join("") : `<div class="dl-empty">Noch keine Passwörter.</div>`;
}
async function pwPost(act, password, msg) {
  $("#accError").textContent = "";
  try { await api(`/api/dl/pw/${act}`, { method: "POST", body: { password } }); toast(msg); loadPasswords(); return true; }
  catch (err) { if (!err.cancelled) $("#accError").textContent = err.message; return false; }
}
$("#pwForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target.password;
  if (f.value.trim() && (await pwPost("add", f.value.trim(), "✓ Passwort gespeichert"))) f.value = "";
});
$("#accList").addEventListener("click", (e) => {
  const b = e.target.closest("[data-pwrm]");
  if (b) pwPost("remove", b.dataset.pwrm, "✓ Passwort gelöscht");
});
$("#sabAccBtn").addEventListener("click", () => openAccounts("sab"));
$("#accClose").addEventListener("click", () => ($("#accModal").hidden = true));
$("#accList").addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.acc) {
    const a = state.acc.jd.accounts.find((x) => String(x.id) === b.dataset.id);
    if (b.dataset.acc === "remove" && (await ask({ title: `Konto „${a.hoster}“ löschen?`, text: `${a.user} wird aus JDownloader entfernt.`, ok: "löschen", danger: true })) === null) return;
    return accPost("jd", b.dataset.acc, { ids: [a.id] }, b.dataset.acc === "refresh" ? "Konto wird geprüft …" : null);
  }
  if (b.dataset.srv) {
    const x = state.acc.sab.servers[Number(b.dataset.i)], act = b.dataset.srv;
    if (act === "edit") return sabFormFill(x);
    if (act === "test") {
      toast("Teste Verbindung …");
      const r = await accPost("sab", "test", { name: x.name, host: x.host, port: x.port, ssl: x.ssl, user: x.user, connections: 1 });
      if (r) toast(r.ok ? `✓ ${r.message || "Verbindung ok"}` : `✗ ${r.message || "Verbindung fehlgeschlagen"}`, !r.ok);
      return;
    }
    if (act === "delete" && (await ask({ title: `Server „${x.host}“ löschen?`, text: "Der Server wird aus SABnzbd entfernt.", ok: "löschen", danger: true })) === null) return;
    return accPost("sab", act, { name: x.name });
  }
});
$("#jdAccForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  const r = await accPost("jd", "add", { hoster: f.hoster.value.trim(), user: f.user.value.trim(), password: f.password.value }, "✓ Konto hinzugefügt – wird geprüft …");
  if (r) { f.reset(); setTimeout(loadAccounts, 4000); }
});
function sabFormFill(x) {
  const f = $("#sabAccForm");
  f.name.value = x.name; f.host.value = x.host; f.port.value = x.port; f.connections.value = x.connections;
  f.ssl.checked = x.ssl; f.user.value = x.user || ""; f.password.value = ""; f.enabled.value = x.enabled ? "1" : "";
  f.password.placeholder = "leer lassen = Passwort bleibt";
  $("#sabFormTitle").textContent = `Server bearbeiten: ${x.host}`;
  $("#sabFormReset").hidden = false;
  f.host.focus();
}
function sabFormReset() {
  const f = $("#sabAccForm");
  f.reset(); f.name.value = ""; f.enabled.value = "1"; f.password.placeholder = "";
  $("#sabFormTitle").textContent = "Server hinzufügen";
  $("#sabFormReset").hidden = true;
}
$("#sabFormReset").addEventListener("click", sabFormReset);
const sabFormData = () => {
  const f = $("#sabAccForm");
  return { name: f.name.value, host: f.host.value.trim(), port: Number(f.port.value), connections: Number(f.connections.value),
    ssl: f.ssl.checked, user: f.user.value.trim(), password: f.password.value, enabled: !!f.enabled.value };
};
$("#sabAccForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (await accPost("sab", "save", sabFormData(), "✓ Server gespeichert")) sabFormReset();
});
$("#sabTest").addEventListener("click", async () => {
  const d = sabFormData();
  if (!d.host) return ($("#accError").textContent = "Bitte zuerst den Server eintragen.");
  const btn = $("#sabTest");
  btn.classList.add("busy"); btn.innerHTML = `${ic("plug")} Teste …`;
  const r = await accPost("sab", "test", { ...d, connections: 1 });
  btn.classList.remove("busy"); btn.innerHTML = `${ic("plug")} Verbindung testen`;
  if (r) $("#accError").innerHTML = r.ok ? `<span class="c-green">✓ ${esc(r.message || "Verbindung ok")}</span>` : `✗ ${esc(r.message || "Verbindung fehlgeschlagen")}`;
});

// ------------------------------------------------------------ Jellyfin steuern
$("#jfScan").addEventListener("click", async (e) => {
  e.stopPropagation();
  try { await api("/api/jellyfin/scan", { method: "POST", body: {} }); toast("✓ Jellyfin durchsucht die Bibliothek"); } catch (err) { toast(err.message, true); }
});
const noEmoji = (t) => String(t || "").replace(/[\u{1F000}-\u{1FFFF}\u{2600}-\u{27BF}\u{2B00}-\u{2BFF}\u{FE0F}\u{200D}\u{20E3}]/gu, "").replace(/\s{2,}/g, " ").trim();
const agoShort = (ts) => { const m = Math.max(0, (Date.now() / 1000 - ts) / 60); return m < 1 ? "jetzt" : m < 60 ? `vor ${Math.floor(m)} Min` : `vor ${Math.floor(m / 60)} Std`; };
// Dienst antippen: Öffnen / Logs / Neu starten
const sinceTxt = (ts) => { const m = Math.max(0, (Date.now() / 1000 - (ts || 0)) / 60); return m < 60 ? `${Math.floor(m)} Min` : m < 2880 ? `${Math.floor(m / 60)} Std` : `${Math.floor(m / 1440)} T`; };
$("#svcGrid").addEventListener("click", async (e) => {
  const t = e.target.closest("[data-svc]");
  const g = t && state.services.find((x) => x.container === t.dataset.svc);
  if (!g) return;
  const parts = g.parts.map((p) => `${p.name} ${p.state === "ok" ? "ok" : `– ${p.why}`}`).join(", ");
  const key = await sheet(`${g.title}${g.state === "ok" ? " · stabil" : ` · ${g.why}`}${parts ? ` (${parts})` : ""}`, [
    ...(g.open ? [{ key: "open", icon: "external", label: "Öffnen" }] : []),
    { key: "logs", icon: "filetext", label: "Logs ansehen" },
    { key: "restart", icon: "rotate", label: "Neu starten" },
  ]);
  if (key === "open") window.open(`http://${location.hostname}:${g.open}/`, "_blank", "noopener");
  if (key === "logs") openLogs(g.container);
  if (key !== "restart") return;
  let code;
  if ((state.docker || []).find((x) => x.name === g.container)?.protected) {
    code = await ask({ title: `${g.title} neu starten?`, danger: true, code: true, ok: "neu starten",
      text: "Dieser Dienst ist geschützt. Während des Neustarts kommst du eventuell kurz nicht von außen aufs Dashboard." });
    if (code === null) return;
  } else if (await ask({ title: `${g.title} neu starten?`, ok: "neu starten",
    text: `Der Container „${g.container}“ wird neu gestartet und ist kurz nicht erreichbar.${g.parts.length ? " Datenbank & Co. laufen weiter." : ""}` }) === null) return;
  try {
    await api(`/api/docker/${encodeURIComponent(g.container)}/restart`, { method: "POST", body: code ? { code } : {} });
    toast(`✓ ${g.title} wurde neu gestartet`);
  } catch (err) { toast(`${g.title}: ${err.message}`, true); }
});

$("#streams").addEventListener("click", async (e) => {
  const st = e.target.closest("[data-sid]");
  if (!st) return;
  const id = st.dataset.sid, who = st.dataset.user;
  const key = await sheet(`${who}: ${st.dataset.title}`, [
    { key: "msg", icon: "message", label: "Nachricht auf den Bildschirm senden" },
    { key: "stop", icon: "stop", label: "Wiedergabe beenden", cls: "danger" },
  ]);
  try {
    if (key === "stop") {
      if (await ask({ title: "Wiedergabe beenden?", text: `Der Stream von ${who} wird gestoppt.`, ok: "beenden", danger: true }) === null) return;
      await api("/api/jellyfin/stop", { method: "POST", body: { id } });
      toast("✓ Wiedergabe beendet");
    }
    if (key === "msg") {
      const text = await ask({ title: `Nachricht an ${who}`, input: "", ok: "senden" });
      if (text === null) return;
      await api("/api/jellyfin/message", { method: "POST", body: { id, text } });
      toast("✓ Nachricht gesendet");
    }
  } catch (err) { toast(err.message, true); }
});

// ------------------------------------------------------------ Docker: Wartung (Updates, Aufräumen)
async function loadMaint() {
  if (areaOff("docker")) return;
  try {
    const [u, df] = await Promise.all([api("/api/updates"), api("/api/docker/df")]);
    const list = Object.entries(u.images).filter(([, v]) => v.update);
    $("#updCount").textContent = u.running ? "Prüfe Updates …" : list.length ? `${list.length} Update${list.length > 1 ? "s" : ""} verfügbar` : "Alles aktuell";
    $("#updInfo").textContent = u.checked ? `geprüft ${new Date(u.checked * 1000).toLocaleString("de-DE", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })}` : "";
    const img = df.rows.find((r) => r.Type === "Images");
    $("#dfInfo").textContent = img ? `Images ${img.Size} · frei machbar ${img.Reclaimable.split(" ")[0]}` : "";
    if (u.running) setTimeout(loadMaint, 4000);
  } catch { /* egal */ }
}
$("#updCheck").addEventListener("click", async () => {
  await api("/api/updates/check", { method: "POST", body: {} }).catch(() => {});
  toast("Suche nach Updates … (dauert ca. 20 Sekunden)");
  setTimeout(loadMaint, 800);
});
$("#dkPrune").addEventListener("click", async () => {
  const opts = await ask({
    title: "Docker aufräumen", ok: "aufräumen", danger: true,
    text: "Entfernt Daten, die kein Container mehr braucht. Laufende und gestoppte Container bleiben unberührt.",
    checks: [{ label: "Ungenutzte Images löschen (spart meist am meisten)", checked: true },
             { label: "Build-Cache löschen", checked: true }, { label: "Ungenutzte Netzwerke löschen", checked: false }],
  });
  if (opts === null) return;
  startJob("/api/docker/prune", { images: opts[0], cache: opts[1], networks: opts[2] });
});

// ------------------------------------------------------------ Dateien: Suche über alle Platten, ZIP
$("#fGlobalForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const q = $("#fGlobal").value.trim();
  if (!q) return;
  $("#fList").innerHTML = `<p class="dim empty">Suche …</p>`;
  try {
    const r = await api(`/api/files/search?q=${encodeURIComponent(q)}`);
    const age = r.built ? `Index vom ${new Date(r.built * 1000).toLocaleString("de-DE", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })} · ${r.count.toLocaleString("de-DE")} Einträge` : "";
    state.files = { search: q, path: "", age, building: r.building, items: r.results.map((it) => ({ ...it, name: baseName(it.path) })) };
    state.fsel = new Set();
    state.fhist = state.fhist.slice(0, state.fpos + 1);
    renderFiles();
  } catch (err) { toast(err.message, true); }
});
document.addEventListener("click", async (e) => {
  if (e.target.id !== "reindex") return;
  await api("/api/files/reindex", { method: "POST", body: {} }).catch(() => {});
  toast("Index wird neu aufgebaut – das kann einige Minuten dauern.");
});
const zipUrl = (paths) => "/api/files/zip?" + paths.map((p) => "path=" + encodeURIComponent(p)).join("&");
function downloadZip(paths) {
  const a = document.createElement("a");
  a.href = zipUrl(paths);
  a.download = "";
  document.body.appendChild(a);
  a.click();
  a.remove();
  toast("ZIP wird erstellt und direkt geladen …");
}

// ------------------------------------------------------------ Laufwerke: neu, SMART, sicher entfernen
function renderNewDrives(list) {
  state.newDrives = list || [];
  const open = state.newDrives.filter((d) => !d.ignored), ign = state.newDrives.filter((d) => d.ignored);
  const info = (d) => `${esc(d.model || d.kname)} · ${bytes(d.size)} · ${esc(d.fs.toUpperCase())}${d.label ? ` · Label „${esc(d.label)}“` : ""}`;
  const html = open.map((d) => d.unreadable ? `<div class="newdrive">
      <div><b class="c-red">${ic("alert")} ${esc(d.name)} antwortet nicht – Daten sind NICHT gelesen</b>
        <span class="dim small">${esc(d.model || d.kname)} · ${bytes(d.size)}${d.serial ? ` · Seriennr. ${esc(d.serial)}` : ""} · /dev/${esc(d.kname)}</span>
        <span class="small">Die Platte meldet Lesefehler, deshalb sind keine Partitionen sichtbar. Nicht formatieren! Meist hilft: Server aus, Kabel/Strom der Platte prüfen, wieder an.</span></div>
      </div>` : d.blank ? `<div class="newdrive">
      <div><b>${ic("drive")} Neue leere Platte – noch nicht formatiert</b>
        <span class="dim small">${esc(d.model || d.kname)} · ${bytes(d.size)}${d.serial ? ` · Seriennr. ${esc(d.serial)}` : ""} · /dev/${esc(d.kname)}</span>
        ${(d.replaces || []).length ? `<span class="small">Ersatz für die fehlende Platte <b class="mono">${esc(d.replaces.join(", "))}</b>?</span>` : ""}</div>
      <div class="nd-btns">
        <button class="btn sm primary" data-nd="format" data-kname="${esc(d.kname)}">${ic("drive")} Formatieren und einbinden …</button>
        <button class="btn sm ghost" data-nd="ignore" data-kname="${esc(d.kname)}">Ignorieren</button>
      </div></div>` : d.action === "mount-known" ? `<div class="newdrive">
      <div><b>${ic("drive")} ${esc(d.name)} ist nicht eingebunden</b><span class="dim small">${info(d)}</span></div>
      <div class="nd-btns"><button class="btn sm primary" data-nd="known" data-kname="${esc(d.kname)}">Einbinden</button></div></div>` : `<div class="newdrive">
      <div><b>${ic("drive")} Neue Platte gefunden</b><span class="dim small">${info(d)}</span>
        <span class="small">Vorschlag: <b class="mono">${esc(d.name || "—")}</b></span></div>
      <div class="nd-btns">
        <button class="btn sm primary" data-nd="permanent" data-kname="${esc(d.kname)}">${ic("check")} Dauerhaft einbinden</button>
        <button class="btn sm" data-nd="once" data-kname="${esc(d.kname)}">Nur dieses Mal</button>
        <button class="btn sm ghost" data-nd="ignore" data-kname="${esc(d.kname)}">Ignorieren</button>
      </div></div>`).join("") +
    (ign.length ? `<p class="dim small nd-ign">${ign.length} ignorierte Platte${ign.length > 1 ? "n" : ""}: ${ign.map((d) =>
      `<button class="linkbtn" data-nd="unignore" data-kname="${esc(d.kname)}">${esc(d.model || d.kname)} (${bytes(d.size)}) wieder anzeigen</button>`).join(", ")}</p>` : "");
  $$(".newdrives").forEach((el) => { if (el.dataset.html !== html) { el.innerHTML = html; el.dataset.html = html; } });
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-nd]");
  if (!b) return;
  e.stopPropagation();
  const d = state.newDrives.find((x) => x.kname === b.dataset.kname);
  if (!d) return;
  const act = b.dataset.nd;
  if (act === "ignore" || act === "unignore") {
    try {
      await api("/api/disks/ignore", { method: "POST", body: { uuid: d.uuid, ignore: act === "ignore" } });
      d.ignored = act === "ignore";
      renderNewDrives(state.newDrives);
      if (d.ignored) toast("Wird nicht mehr angezeigt – bleibt uneingebunden. Unten „wieder anzeigen“ macht das rückgängig.");
    } catch (err) { toast(err.message, true); }
    return;
  }
  if (act === "format") return formatDrive(d);
  if (act === "known") return startJob("/api/disks/mount", { kname: d.kname, mode: "permanent" });
  const permanent = act === "permanent";
  const def = permanent ? d.name : "USB_" + ((d.label || d.kname).replace(/[^A-Za-z0-9_.-]/g, "_"));
  const name = await ask({
    title: permanent ? "Dauerhaft einbinden" : "Nur dieses Mal einbinden", input: def, ok: "einbinden",
    text: permanent
      ? `${d.model || d.kname} (${bytes(d.size)}) wird unter /media/…/<Name> eingebunden und ist auch nach jedem Neustart wieder da.\nAuf der Platte wird nichts verändert oder gelöscht.\n\nName:`
      : `${d.model || d.kname} (${bytes(d.size)}) wird bis zum Abziehen oder Neustart eingebunden – ohne dauerhaften Eintrag.\n\nName:`,
  });
  if (name === null) return;
  startJob("/api/disks/mount", { kname: d.kname, mode: act, name });
});

// Leere Platte formatieren: Name fragen → Format wählen → Namen zur Bestätigung eintippen → (2FA) → Job.
// Der Server und der Root-Helfer prüfen alles noch einmal (nur völlig leere Platten, Seriennummer muss passen).
async function formatDrive(d) {
  const who = `${d.model || d.kname} · ${bytes(d.size)}${d.serial ? ` · Seriennr. ${d.serial}` : ""} · /dev/${d.kname}`;
  const taken = new Set(((state.stats || {}).drives || []).map((x) => (x.mount || "").split("/").pop().toLowerCase()));
  let name = d.name || "";
  for (;;) {
    name = await ask({
      title: "Wie soll die Platte heißen?", input: name, ok: "weiter",
      text: `${who}\n\nDie Platte erscheint danach unter /media/<Benutzer>/<Name>. Der Name wird auch auf die Platte geschrieben.\n` +
        "Erlaubt: Buchstaben, Ziffern, _ und - (höchstens 16 Zeichen, keine Leerzeichen).\n\nName:",
    });
    if (name === null) return;
    if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$/.test(name)) { toast("Ungültiger Name – nur Buchstaben, Ziffern, _ und -, max. 16 Zeichen", true); continue; }
    if (taken.has(name.toLowerCase())) { toast(`„${name}“ gibt es schon – bitte einen anderen Namen`, true); continue; }
    break;
  }
  const fs = await sheet(`Format für ${name}`, [
    { key: "ext4", icon: "drive", label: "ext4 – empfohlen (schnell, für den Server)", cls: "primary" },
    { key: "ntfs", icon: "drive", label: "NTFS – auch direkt an Windows-PCs lesbar" },
  ]);
  if (!fs) return;
  const confirm = await ask({
    title: `${name} formatieren?`, danger: true, ok: "formatieren", input: "",
    text: `${who}\n\nFormat: ${fs.toUpperCase()} · Name: ${name}\n\nAlles auf dieser Platte wird gelöscht. ` +
      `Es werden nur völlig leere Platten angenommen – deine anderen Platten sind geschützt.\n\nZur Bestätigung „${name}“ eintippen:`,
  });
  if (confirm === null) return;
  if (confirm !== name) return toast("Name stimmt nicht überein – nichts formatiert", true);
  startJob("/api/disks/format", { kname: d.kname, serial: d.serial || "", fs, name, confirm });
}

state.smart = [];
const linkWarn =(d) => { const t = [d.link_24h >= 10 ? `${d.link_24h}× getrennt` : "", d.io_24h ? `${d.io_24h} Lesefehler` : ""].filter(Boolean).join(" · "); return t && t + " in 24 h"; };
async function loadDisks() {
  try {
    const r = await api("/api/disks");
    state.smart = r.smart;
    state.wol = r.wol;
    renderNewDrives(r.unmounted);
    $("#smartInfo").textContent = r.smart_checked ? `geprüft ${new Date(r.smart_checked * 1000).toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" })}` : (r.helper ? "wird geprüft …" : "Hilfsprogramm fehlt");
    const lvlTxt = { ok: "gesund", warn: "beobachten", bad: "AUSTAUSCHEN" };
    $("#smartList").innerHTML = r.smart.length ? r.smart.map((d) => {
      const name = (d.mounts || []).map((m) => m.split("/").pop()).join(", ") || d.kname;
      return `<div class="smrow ${d.level || ""}" data-dev="${esc(d.dev)}">
        <span class="dot ${d.level === "ok" ? "ok" : d.level === "warn" ? "warn" : d.level === "bad" ? "bad" : ""}"></span>
        <span class="smn">${esc(name)}<span class="fp">${esc(d.model || "")}</span>${linkWarn(d) ? `<span class="fp c-yellow">${esc(linkWarn(d))}</span>` : ""}</span>
        <span class="mono small">${d.temp != null ? d.temp + " °C" : ""}</span>
        <span class="mono small dim">${d.hours != null ? Math.round(d.hours / 24 / 365 * 10) / 10 + " J" : ""}</span>
        <span class="small">${d.standby ? ic("moon") + " " : ""}${esc(d.error ? "keine Daten" : lvlTxt[d.level] || "–")}</span></div>`;
    }).join("") : `<p class="dim small">${r.helper ? "Noch keine Daten – die erste Prüfung läuft nach dem Start (dauert etwas)." : "Nach der Installation verfügbar."}</p>`;
    renderWol();
  } catch { /* egal */ }
  loadInventory();
}
async function loadInventory() {
  if (areaOff("inventory")) return;
  try {
    const r = await api("/api/inventory");
    state.inv = r.lists;
    const t = Math.max(0, ...r.lists.map((x) => x.time));
    $("#invInfo").textContent = t ? `Stand ${fmtDT(t)}` : "";
    setHtml("#invList", r.lists.length ? capList("inv", r.lists.map((x) => `<button class="chip" data-inv="${esc(x.name)}" title="Liste herunterladen">${ic("filetext")} ${esc(x.name)}${x.videos != null ? ` <span>${x.videos}</span>` : ""}</button>`),
      "weitere Platten", matchMedia("(min-width: 760px)").matches ? 10 : 6, 0)
      : `<p class="dim small">Noch keine Listen – sie entstehen nach dem nächsten Suchindex-Lauf.</p>`);
  } catch { /* egal */ }
}
function downloadInventory(name) {
  const a = document.createElement("a");
  a.href = `/api/inventory/file?name=${encodeURIComponent(name)}`;
  a.download = `Inhalt-${name}.txt`;
  document.body.appendChild(a); a.click(); a.remove();
}
$("#invList").addEventListener("click", (e) => { const b = e.target.closest("[data-inv]"); if (b) downloadInventory(b.dataset.inv); });
$("#smartRefresh").addEventListener("click", async () => {
  await api("/api/disks/smart", { method: "POST", body: {} }).catch((err) => toast(err.message, true));
  toast("SMART-Prüfung läuft (ca. 1 Minute) …");
  setTimeout(loadDisks, 45000);
});
function smartDetails(d) {
  const rows = [["Modell", d.model], ["Seriennummer", d.serial], ["Gerät", d.dev + (d.tran ? ` (${d.tran})` : "")],
    ["SMART-Gesamt", d.passed === true ? "bestanden" : d.passed === false ? "NICHT bestanden" : "–"],
    ["Temperatur", d.temp != null ? d.temp + " °C" : "–"], ["Betriebsstunden", d.hours != null ? d.hours.toLocaleString("de-DE") + " h" : "–"],
    ["Neu zugewiesene Sektoren", d.realloc ?? "–"], ["Schwebende Sektoren", d.pending ?? "–"],
    ["Unkorrigierbare Sektoren", d.uncorrectable ?? "–"], ["Kabel-/Übertragungsfehler", d.crc ?? "–"],
    ["Verbindungsabbrüche (24 h)", d.link_24h ?? "–"], ["Lesefehler (24 h)", d.io_24h ?? "–"]];
  return rows.map(([k, v]) => `${k}: ${v}`).join("\n") + (d.standby ? "\n\nPlatte schläft gerade – Werte von der letzten Prüfung." : "") +
    "\n\nFaustregel: Schwebende oder unkorrigierbare Sektoren > 0 → Daten sichern und Platte bald tauschen." +
    (linkWarn(d) ? "\nViele Verbindungsabbrüche oder Kabelfehler → meist das SATA-/USB-Kabel oder der Stecker, nicht die Platte." : "");
}
$("#smartList").addEventListener("click", (e) => {
  const row = e.target.closest("[data-dev]");
  const d = row && state.smart.find((x) => x.dev === row.dataset.dev);
  if (d) ask({ title: (d.mounts || []).map((m) => m.split("/").pop()).join(", ") || d.dev, text: smartDetails(d), ok: "schließen" });
});

// Laufwerk antippen (Speicher-Tab): Menü statt direkt öffnen
$("#drvList").addEventListener("click", async (e) => {
  const el = e.target.closest("[data-mount]");
  if (!el) return;
  const mount = el.dataset.mount, name = mount.split("/").pop();
  const sm = state.smart.find((d) => (d.mounts || []).includes(mount));
  const key = await sheet(name, [
    ...(areaOff("files") ? [] : [{ key: "open", icon: "folder", label: "Dateien öffnen" }]),
    ...(sm ? [{ key: "smart", icon: "activity", label: "Gesundheit (SMART)" }] : []),
    ...(!areaOff("inventory") && (state.inv || []).some((x) => x.name === name) ? [{ key: "inv", icon: "filetext", label: "Inhaltsliste herunterladen" }] : []),
    ...(mount.startsWith("/media/") ? [{ key: "eject", icon: "eject", label: "Sicher entfernen", cls: "danger" }] : []),
  ]);
  if (key === "open") { state.fPending = mount; setTab("files"); }
  if (key === "smart") ask({ title: name, text: smartDetails(sm), ok: "schließen" });
  if (key === "inv") downloadInventory(name);
  if (key === "eject") {
    if (await ask({ title: `${name} sicher entfernen?`, danger: true, ok: "entfernen", text: "Die Platte wird ausgehängt und (bei USB) abgeschaltet. Container oder Jellyfin, die darauf zugreifen, finden ihre Dateien dann nicht mehr. Beim nächsten Anstecken wird sie automatisch wieder unter demselben Namen eingebunden." }) === null) return;
    startJob("/api/disks/eject", { name });
  }
});

// ------------------------------------------------------------ Verlauf
state.histRange = "24h";
const HIST = [
  { title: "CPU-Auslastung", unit: "%", max: 100, series: [["cpu", "#22d3ee", "CPU"], ["gpu", "#34d399", "GPU"]] },
  { title: "Temperatur", unit: "°C", series: [["temp", "#fbbf24", "CPU"], ["gtemp", "#f472b6", "GPU"]] },
  { title: "Arbeitsspeicher", unit: "%", max: 100, series: [["ram", "#60a5fa", "RAM"]] },
  { title: "Netzwerk", unit: "B/s", series: [["down", "#22d3ee", "Down"], ["up", "#f472b6", "Up"]] },
];
async function loadHistory() {
  let h;
  try { h = await api(`/api/history?range=${state.histRange}`); } catch { return; }
  if (h.ts.length < 3) { $("#histCharts").innerHTML = `<p class="dim small">Sammle Daten … der Verlauf füllt sich ab jetzt jede Minute (nach ein paar Minuten erscheinen die ersten Kurven).</p>`; return; }
  const fmtT = (t) => new Date(t * 1000).toLocaleString("de-DE", state.histRange === "6h" || state.histRange === "24h" ? { hour: "2-digit", minute: "2-digit" } : { day: "2-digit", month: "2-digit" });
  $("#histCharts").innerHTML = HIST.map((c) => {
    const vals = c.series.flatMap(([k]) => h[k].filter((v) => v != null));
    const max = c.max || Math.max(1, ...vals) * 1.1;
    const n = h.ts.length;
    const lines = c.series.map(([k, col]) => {
      let d = "", pen = false;
      h[k].forEach((v, i) => {
        if (v == null) { pen = false; return; }
        const x = (n > 1 ? (i / (n - 1)) * 300 : 0).toFixed(1), y = (98 - (v / max) * 92).toFixed(1);
        d += `${pen ? "L" : "M"}${x},${y}`;
        pen = true;
      });
      return `<path d="${d}" fill="none" stroke="${col}" stroke-width="1.5" vector-effect="non-scaling-stroke"/>`;
    }).join("");
    const fmt = (v) => (c.unit === "B/s" ? rate(v) : `${de(v, c.unit === "%" ? 0 : 0)} ${c.unit}`);
    const legend = c.series.map(([k, col, lbl]) => {
      const v = h[k].filter((x) => x != null), mx = h[k + "_max"].filter((x) => x != null);
      if (!v.length) return "";
      return `<span><i style="background:${col}"></i>${lbl} Ø ${fmt(v.reduce((a, b) => a + b, 0) / v.length)} · max ${fmt(Math.max(...mx))}</span>`;
    }).join("");
    return `<div class="hchart"><div class="row-between"><b class="small">${c.title}</b><span class="mono dim small">${fmt(max / (c.max ? 1 : 1.1))}</span></div>
      <svg viewBox="0 0 300 100" preserveAspectRatio="none"><line x1="0" y1="98" x2="300" y2="98" stroke="rgba(255,255,255,.08)"/>${lines}</svg>
      <div class="row-between mono dim tiny"><span>${fmtT(h.ts[0])}</span><span>${fmtT(h.ts[n - 1])}</span></div>
      <div class="legend small">${legend}</div></div>`;
  }).join("");
}
$("#histRange").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  state.histRange = b.dataset.r;
  $$("#histRange button").forEach((x) => x.classList.toggle("active", x === b));
  loadHistory();
});

// ------------------------------------------------------------ Benachrichtigungen
const ALERTS = { disk_full: "Laufwerk über 90 % voll", smart: "Festplatten-Warnung (SMART, Kabel, Lesefehler)", container: "Container abgestürzt / unhealthy",
  temp: "CPU/GPU über 85 °C", login: "Anmeldungen & Fehlversuche", boot: "Server wieder online", disks: "Laufwerk angesteckt / abgezogen",
  updates: "Neue Updates verfügbar", jobs: "Aufgabe fehlgeschlagen", backup: "Backup fehlgeschlagen / zu alt",
  projects: "Web-Dienste antworten nicht", subs: "Abos: neue Folgen & Filme auf Deutsch" };
async function loadNotify() {
  try {
    const c = await api("/api/notify");
    const f = $("#notifyForm");
    f.ntfy_url.value = c.ntfy_url || "";
    f.telegram_token.value = c.telegram_token || "";
    f.telegram_chat.value = c.telegram_chat || "";
    $("#alertToggles").innerHTML = Object.entries(ALERTS).map(([k, lbl]) =>
      `<label class="check"><input type="checkbox" name="a_${k}" ${c.alerts[k] ? "checked" : ""}> ${esc(lbl)}</label>`).join("");
  } catch { /* egal */ }
}
$("#notifyForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  const alerts = Object.fromEntries(Object.keys(ALERTS).map((k) => [k, f["a_" + k].checked]));
  try {
    await api("/api/notify", { method: "POST", body: { ntfy_url: f.ntfy_url.value, telegram_token: f.telegram_token.value, telegram_chat: f.telegram_chat.value, alerts } });
    toast("✓ Gespeichert");
  } catch (err) { if (!err.cancelled) toast(err.message, true); }
});
$("#notifyTest").addEventListener("click", async () => {
  try { await api("/api/notify/test", { method: "POST", body: {} }); toast("✓ Test gesendet – schau aufs Handy"); } catch (err) { toast(err.message, true); }
});

// ------------------------------------------------------------ Claude-Fernsteuerung (Remote Control)
async function loadRC() {
  if (areaOff("claude")) return;
  try { state.rc = await api("/api/claude"); } catch (err) { return setHtml("#rcList", `<p class="dim small">${esc(err.message)}</p>`); }
  const r = state.rc, home = state.stats?.home || "";
  const short = (d) => d.startsWith(home + "/") ? "~" + d.slice(home.length) : d;
  const runFor = (ts) => { const m = Math.max(1, Math.round((Date.now() / 1000 - ts) / 60));
    return m < 60 ? `${m} Min.` : m < 2880 ? `${Math.round(m / 60)} Std.` : `${Math.round(m / 1440)} Tagen`; };
  const on = r.sessions.filter((s) => s.level === "ok").length;
  setHtml("#rcSum", r.sessions.length
    ? `<span class="rc-count ${on === r.sessions.length ? "ok" : "warn"}"><b>${on}</b> von ${r.sessions.length} verbunden</span><span class="dim">In der Claude-App unter „Code“ erreichbar</span>`
    : `<span class="dim">Gib einen Ordner frei – er erscheint dann in der Claude-App und du kannst von unterwegs daran arbeiten.</span>`);
  setHtml("#rcList", r.sessions.map((s) => {
    const pill = s.level === "ok" ? "ok" : s.level === "bad" ? "bad" : "run";
    const meta = [
      s.level === "ok" && s.since ? `seit ${runFor(s.since)}` : "",
      s.exists ? "" : `<span class="c-red">Ordner fehlt</span>`,
    ].filter(Boolean).join(" · ");
    return `<button class="rc-tile ${s.level}" data-rc="${esc(s.name)}">
      <span class="rc-ico">${ic("terminal")}</span>
      <span class="rc-main"><b>${esc(s.name)}</b><span class="rc-dir" title="${esc(s.dir)}">${esc(short(s.dir))}</span></span>
      <span class="rc-side"><span class="pill ${pill}"><i></i><em>${esc(s.status)}</em></span>
        <span class="rc-meta">${meta}${meta ? " · " : ""}<span class="rc-boot ${s.enabled ? "" : "off"}">${ic("power")}${s.enabled ? "Neustart an" : "Neustart aus"}</span></span></span>
    </button>`;
  }).join(""));
  setHtml("#rcSuggest", r.suggest.length ? `<div class="rc-sug-h">Hier hast du Claude schon benutzt</div>
    <div class="rc-sugs">${r.suggest.map((s) => `<button class="rc-sug" data-dir="${esc(s.dir)}" data-name="${esc(s.name)}" title="${esc(s.dir)}">${ic("plus")}<span><b>${esc(s.name)}</b><small>${esc(short(s.dir))}</small></span></button>`).join("")}</div>` : "");
}
async function rcAdd(dir, name) {
  if (!dir) {
    dir = await ask({ title: "Ordner freigeben", text: "Kompletter Pfad des Projektordners, z. B. ~/mein-projekt", input: `${state.stats?.home || ""}/`, ok: "weiter" });
    if (dir === null) return;
  }
  const base = dir.replace(/\/+$/, "").split("/").pop() || "Projekt";
  name = await ask({ title: "Name in der Claude-App", text: `Unter diesem Namen findest du den Ordner ${dir} in der Claude-App (nur Buchstaben, Ziffern, _ und -).`, input: name || base.replace(/[^A-Za-z0-9_-]+/g, "_"), ok: "freigeben" });
  if (name === null) return;
  const opts = await ask({ title: `${name} freigeben`, ok: "freigeben", text: "Der Ordner wird jetzt gestartet.",
    checks: [{ label: "Bei jedem Server-Neustart automatisch starten", checked: true }] });
  if (opts === null) return;
  try {
    await api("/api/claude/add", { method: "POST", body: { name, dir, autostart: opts[0] } });
    toast(`✓ ${name} freigegeben – erscheint gleich in der Claude-App`);
    setTimeout(loadRC, 6000);
    loadRC();
  } catch (err) { if (!err.cancelled) toast(err.message, true); }
}
$("#rcAdd").addEventListener("click", () => rcAdd());
$("#rcSuggest").addEventListener("click", (e) => { const b = e.target.closest(".rc-sug"); if (b) rcAdd(b.dataset.dir, b.dataset.name); });
$("#rcList").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-rc]");
  const s = b && state.rc.sessions.find((x) => x.name === b.dataset.rc);
  if (!s) return;
  const own = s.name === "Claude_BOB";
  const key = await sheet(s.name, [
    { key: "restart", icon: "rotate", label: "Neu starten (z. B. wenn nicht verbunden)" },
    s.active ? { key: "stop", icon: "pause", label: s.enabled ? "Pausieren (bis zum nächsten Server-Neustart)" : "Stoppen" } : { key: "start", icon: "play", label: "Jetzt starten" },
    s.enabled ? { key: "disable", icon: "x", label: "Aus dem Neustart nehmen (startet nicht mehr von selbst)" }
              : { key: "enable", icon: "check", label: "In den Neustart aufnehmen (startet von selbst)" },
    { key: "remove", icon: "trash", label: "Freigabe entfernen", cls: "danger" },
  ]);
  if (!key) return;
  const warn = own ? " Achtung: Das ist die Sitzung für bob selbst – eine laufende Claude-Arbeit daran bricht ab." : " Laufende Claude-Arbeit in diesem Ordner bricht ab.";
  if (!["start", "enable", "disable"].includes(key) && await ask({
    title: `${s.name}: ${{ restart: "neu starten", stop: "pausieren", remove: "Freigabe entfernen" }[key]}?`, danger: key === "remove",
    ok: { restart: "neu starten", stop: "pausieren", remove: "entfernen" }[key],
    text: (key === "remove" ? "Der Ordner ist danach nicht mehr in der Claude-App erreichbar. Dateien im Ordner bleiben unangetastet." : "") + warn,
  }) === null) return;
  try {
    await api(`/api/claude/${key}`, { method: "POST", body: { name: s.name } });
    toast({ enable: `✓ ${s.name} startet jetzt bei jedem Server-Neustart`, disable: `✓ ${s.name} startet beim Neustart nicht mehr von selbst` }[key] || "✓ Erledigt");
    loadRC();
    setTimeout(loadRC, 3000);
  } catch (err) { if (!err.cancelled) toast(err.message, true); }
});

// ------------------------------------------------------------ Wake-on-LAN
function renderWol() {
  const w = state.wol || [];
  const rows = w.map((n) => `<div class="kv mono small wolrow">
    <span>${esc(n.iface)}</span><span>${esc(n.mac)}</span>
    <span>Kabel</span><span>${n.link === "up" ? "✓ verbunden" : "✗ kein Kabel"}</span>
    <span>Wake-on-LAN</span><span>${n.enabled ? "✓ aktiv" : n.supports ? "aus" : "nicht unterstützt"}</span></div>`).join("");
  const good = w.find((n) => n.enabled && n.link === "up");
  const pc = esc(state.stats?.hostname || "den PC");
  $("#wolCard").hidden = !w.some((n) => n.supports);
  $("#wolInfo").innerHTML = (rows || `<p class="dim">Nach der Installation verfügbar.</p>`) + `
    <p class="dim">${good
      ? `So startest du den Server, wenn er aus ist: <b>FritzBox</b> → Heimnetz → Netzwerk → ${pc} bearbeiten → <b>„Computer starten“</b>. Unterwegs geht das in der App <b>MyFRITZ!App</b> → Heimnetz → ${pc} → Starten. MAC-Adresse: <b class="mono">${esc(good.mac)}</b>`
      : `Für Wake-on-LAN muss das LAN-Kabel in der <b>eingebauten Netzwerkbuchse</b> stecken (nicht im USB-Adapter) und im BIOS „Power On By PCI-E“ aktiviert sein. Dann kann die FritzBox den Server starten (Heimnetz → Netzwerk → „Computer starten“).`}</p>`;
}

// ------------------------------------------------------------ Backup
function ago(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 90) return "gerade eben";
  if (s < 3600) return `vor ${Math.round(s / 60)} Min.`;
  if (s < 86400) return `vor ${Math.round(s / 3600)} Std.`;
  return `vor ${Math.round(s / 86400)} Tagen`;
}
const fmtDT = (ts) => new Date(ts * 1000).toLocaleString("de-DE", { weekday: "short", day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });

async function loadBackup() {
  if (areaOff("backup")) return;
  let r;
  try { r = await api("/api/backup"); } catch { return; }
  state.backup = r;
  const st = r.status || {}, cfg = r.config, configured = cfg && cfg.configured;
  // Übersicht
  const lvl = !configured ? "warn" : st.running ? "warn" : st.state === "ok" ? "ok" : st.state === "warn" ? "warn" : st.state ? "bad" : "warn";
  const stale = configured && st.last_ok && Date.now() / 1000 - st.last_ok > 36 * 3600;
  $("#bkDot").className = "dot " + (stale ? "bad" : lvl);
  $("#bkInfo").textContent = !r.installed ? "nach Installation" : !configured ? "nicht eingerichtet" : st.running ? "läuft gerade …"
    : st.last_ok ? `${stale ? "überfällig · " : ""}letztes ${ago(st.last_ok)}` : "noch nie gelaufen";
  // System-Karte
  if (!r.installed) {
    $("#bkStatus").innerHTML = `<p class="dim">Das Backup-Programm wird mit <span class="mono">install.sh</span> eingerichtet.</p>`;
  } else if (!configured) {
    $("#bkStatus").innerHTML = `<div class="bk-warn">${ic("alert")}<b>Noch kein Backup eingerichtet.</b> Die Daten auf diesem PC sind ungesichert. Tippe auf „Einstellungen“ – ein Vorschlag ist schon ausgefüllt.</div>`;
  } else {
    const t = (st.targets || []).map((x) => `<div class="bk-target"><span class="dot ${x.ok ? "ok" : "bad"}"></span>
      <b>${esc(x.name)}</b> <span class="mono dim small">${esc(x.repo)}</span>
      <div class="small dim">${x.ok ? `${x.snapshots ?? "?"} Sicherungen · Archiv ${x.repo_size ? bytes(x.repo_size) : "?"} · zuletzt +${bytes(x.added || 0)}${x.warnings ? ` · ${x.warnings} Dateien nicht lesbar` : ""}` : `<span class="c-red">${esc(x.error || "Fehler")}</span>`}</div></div>`).join("");
    $("#bkStatus").innerHTML = `<div class="bk-head"><span class="dot ${stale ? "bad" : lvl}"></span>
      <b>${st.running ? "Backup läuft gerade …" : st.last_ok ? `Letztes erfolgreiches Backup: ${fmtDT(st.last_ok)}` : "Noch kein erfolgreiches Backup"}</b>
      ${st.state === "error" && !st.running ? `<span class="c-red small">· letzter Versuch fehlgeschlagen (${fmtDT(st.ended)})</span>` : ""}</div>
      ${t}${(st.warnings || []).length ? `<div class="small c-yellow">${ic("alert")} ${st.warnings.map(esc).join(" · ")}</div>` : ""}`;
  }
  $("#bkNext").textContent = configured && cfg.enabled ? `täglich ${cfg.time} Uhr` : configured ? "automatisch: aus" : "";
}

$("#bkRun").addEventListener("click", async () => {
  if (await ask({ title: "Backup jetzt starten?", ok: "starten", text: "Das erste Backup dauert je nach Datenmenge eine Weile, danach geht es schnell (nur Änderungen)." }) === null) return;
  if (await startJob("/api/backup/run", {})) setTimeout(loadBackup, 1500);
});

// Einstellungen
function fillBackupForm(cfg, suggest) {
  const f = $("#bkForm");
  const c = cfg && cfg.configured ? cfg : null;
  f.sources.value = (c ? c.sources : suggest?.sources || []).join("\n");
  f.excludes.value = (c ? c.excludes : ["/DATA/AppData/jellyfin/cache", "**/transcodes", "**/.cache", "**/*.log", "**/logs", "*.nma-part",
    ...(suggest?.excludes || [])]).join("\n");
  f.repo1.value = c ? c.targets[0]?.repo || "" : suggest?.target || "";
  f.repo2.value = c ? c.targets[1]?.repo || "" : "";
  f.env2.value = c && c.targets[1] ? Object.entries(c.targets[1].env).map(([k, v]) => `${k}=${v}`).join("\n") : "";
  f.time.value = c ? c.time : "03:30";
  f.kd.value = c ? c.keep.daily : 7;
  f.kw.value = c ? c.keep.weekly : 4;
  f.km.value = c ? c.keep.monthly : 6;
  f.dumps.checked = c ? c.dumps : true;
  f.enabled.checked = c ? c.enabled : true;
}
$("#bkSettings").addEventListener("click", async () => {
  await loadBackup();
  fillBackupForm(state.backup?.config, state.backup?.suggest);
  $("#bkError").textContent = "";
  $("#bkModal").hidden = false;
});
$("#bkClose").addEventListener("click", () => ($("#bkModal").hidden = true));
$("#bkSuggest").addEventListener("click", async () => {
  try {
    const s = await api("/api/backup/suggest");
    const f = $("#bkForm");
    const have = new Set(lines(f.sources.value));
    f.sources.value = [...have, ...s.sources.filter((x) => !have.has(x))].join("\n");
    const ex = new Set(lines(f.excludes.value));
    f.excludes.value = [...ex, ...s.excludes.filter((x) => !ex.has(x))].join("\n");
    if (!f.repo1.value) f.repo1.value = s.target;
    toast("Vorschlag übernommen – bitte kurz prüfen");
  } catch (err) { toast(err.message, true); }
});
const lines = (v) => v.split("\n").map((x) => x.trim()).filter(Boolean);
$("#bkForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  const env2 = Object.fromEntries(lines(f.env2.value).map((l) => [l.split("=")[0].trim(), l.slice(l.indexOf("=") + 1).trim()]));
  const targets = [{ name: "Lokal", repo: f.repo1.value.trim() }];
  if (f.repo2.value.trim()) targets.push({ name: "Extern", repo: f.repo2.value.trim(), env: env2 });
  $("#bkError").textContent = "";
  try {
    await api("/api/backup/config", { method: "POST", body: {
      sources: lines(f.sources.value), excludes: lines(f.excludes.value), targets, time: f.time.value,
      keep: { daily: +f.kd.value, weekly: +f.kw.value, monthly: +f.km.value }, dumps: f.dumps.checked, enabled: f.enabled.checked,
    } });
    $("#bkModal").hidden = true;
    toast("✓ Backup-Einstellungen gespeichert");
    loadBackup();
    const pw = await ask({ title: "Wichtig: Backup-Passwort notieren", ok: "jetzt anzeigen",
      text: "Deine Backups sind verschlüsselt. Ohne das Passwort lassen sie sich NICHT wiederherstellen – auch nicht von mir. Schreib es auf Papier oder speichere es außerhalb dieses Servers." });
    if (pw !== null) showBackupPassword();
  } catch (err) { if (!err.cancelled) $("#bkError").textContent = err.message; }
});

async function showBackupPassword() {
  try {
    const r = await api("/api/backup/password", { method: "POST", body: {} });
    ask({ title: "Backup-Passwort", ok: "notiert", text: `${r.password}\n\nAuf Papier aufschreiben oder in einem Passwort-Manager speichern, der NICHT auf diesem Server liegt (Vaultwarden wird ja selbst gesichert).` });
  } catch (err) { if (!err.cancelled) toast(err.message, true); }
}
$("#bkPass").addEventListener("click", showBackupPassword);

// Sicherungen & Wiederherstellen
state.snapTarget = 0;
$("#bkSnaps").addEventListener("click", () => {
  const cfg = state.backup?.config;
  if (!cfg?.configured) return toast("Backup ist noch nicht eingerichtet", true);
  $("#snapTargets").innerHTML = cfg.targets.map((t, i) => `<button data-t="${i}" class="${i === state.snapTarget ? "active" : ""}">${esc(t.name)}</button>`).join("");
  $("#snapModal").hidden = false;
  loadSnapshots();
});
$("#snapClose").addEventListener("click", () => ($("#snapModal").hidden = true));
$("#snapTargets").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  state.snapTarget = +b.dataset.t;
  $$("#snapTargets button").forEach((x) => x.classList.toggle("active", x === b));
  loadSnapshots();
});
async function loadSnapshots() {
  $("#snapList").innerHTML = `<p class="dim">Lade …</p>`;
  try {
    const r = await api(`/api/backup/snapshots?target=${state.snapTarget}`);
    state.snaps = r.snapshots;
    $("#snapList").innerHTML = r.snapshots.length ? r.snapshots.map((s) => `<div class="snap" data-id="${esc(s.id)}">
      <span>${ic("history")} <b>${new Date(s.time).toLocaleString("de-DE", { weekday: "short", day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" })}</b></span>
      <span class="mono dim small">${esc(s.id)}</span></div>`).join("") : `<p class="dim">Noch keine Sicherungen vorhanden.</p>`;
  } catch (err) { $("#snapList").innerHTML = `<p class="c-red">${esc(err.message)}</p>`; }
}
$("#snapList").addEventListener("click", async (e) => {
  const row = e.target.closest("[data-id]");
  if (!row) return;
  const snap = state.snaps.find((s) => s.id === row.dataset.id);
  const key = await sheet(`Sicherung ${new Date(snap.time).toLocaleString("de-DE")}`, [
    { key: "all", icon: "refresh", label: "Alles wiederherstellen" },
    { key: "one", icon: "file", label: "Nur einen Ordner / eine Datei" },
  ]);
  if (!key) return;
  let include = "";
  if (key === "one") {
    include = await ask({ title: "Welchen Pfad?", input: snap.paths[0] + "/", ok: "weiter",
      text: `Gesicherte Ordner:\n${snap.paths.join("\n")}\n\nVollständigen Pfad eingeben, z. B. ${state.stats?.home || ""}/vaultwarden/data` });
    if (include === null) return;
  }
  const repo = state.backup.config.targets[state.snapTarget]?.repo || "";
  const defDest = repo.startsWith("/media/") ? repo.split("/").slice(0, 4).join("/") : "/DATA";
  const dest = await ask({ title: "Wohin wiederherstellen?", input: defDest, ok: "wiederherstellen",
    text: "Es wird ein NEUER Ordner „Wiederherstellung_…“ angelegt – deine aktuellen Dateien werden nicht überschrieben. Danach kannst du im Tab „Dateien“ zurückkopieren, was du brauchst." });
  if (dest === null) return;
  $("#snapModal").hidden = true;
  startJob("/api/backup/restore", { target: state.snapTarget, id: snap.id, dest, include });
});

// ------------------------------------------------------------ Sicherheit: Wiederherstellungscodes, neues Handy
$("#useRecovery").addEventListener("click", () => {
  const i = $("#loginForm [name=code]");
  i.inputMode = "text";
  i.placeholder = "XXXX-XXXX";
  i.style.letterSpacing = ".15em";
  i.value = "";
  i.focus();
});

async function load2fa() {
  try {
    const r = await api("/api/2fa");
    $("#recLeft").textContent = `${r.recovery_left} von 10 übrig`;
    $("#recLeft").className = r.recovery_left <= 3 ? "c-red" : "";
  } catch { /* egal */ }
}
$("#recNew").addEventListener("click", async () => {
  if (await ask({ title: "Neue Wiederherstellungscodes?", ok: "erzeugen", text: "Alle bisherigen Codes werden ungültig." }) === null) return;
  try {
    const r = await api("/api/2fa/recovery", { method: "POST", body: {} });
    await ask({ title: "Deine neuen Codes", ok: "ich habe sie notiert",
      text: `${r.codes.map((c, i) => (i % 2 ? c + "\n" : c + "     ")).join("")}\nAufschreiben oder ausdrucken und sicher aufbewahren – sie werden nie wieder angezeigt!` });
    load2fa();
  } catch (err) { if (!err.cancelled) toast(err.message, true); }
});
$("#totpNew").addEventListener("click", async () => {
  let r;
  try { r = await api("/api/2fa/new", { method: "POST", body: {} }); } catch (err) { if (!err.cancelled) toast(err.message, true); return; }
  $("#pvTitle").textContent = "Neues Handy einrichten";
  $("#pvDl").hidden = true;
  $("#pvBody").innerHTML = `<div class="totp-setup">
    <p>1. Diesen QR-Code mit der Authenticator-App auf dem <b>neuen</b> Handy scannen:</p>
    <div class="qr">${r.svg || ""}</div>
    <p class="small dim">Oder manuell eingeben: <b class="mono">${esc(r.secret)}</b><br>Auf dem Handy selbst: <a href="${esc(r.uri)}">hier tippen, um die App zu öffnen</a></p>
    <form id="totpConfirm" class="form"><label>2. Den 6-stelligen Code aus der neuen App eingeben:
      <input name="code" inputmode="numeric" maxlength="7" autocomplete="one-time-code" class="mono"></label>
      <button class="btn primary">Bestätigen &amp; umstellen</button><p class="error" id="totpErr"></p></form>
    <p class="small dim">Erst nach dem Bestätigen gilt die neue App – vorher bleibt alles wie es ist.</p></div>`;
  $("#preview").hidden = false;
  $("#totpConfirm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/2fa/confirm", { method: "POST", body: { code: e.target.code.value } });
      $("#preview").hidden = true;
      $("#pvDl").hidden = false;
      toast("✓ Neues Handy eingerichtet – die alte App gilt nicht mehr");
    } catch (err) { $("#totpErr").textContent = err.message; }
  });
});

// ------------------------------------------------------------ Entdecken (TMDB + Usenet-Indexer → SABnzbd)
state.find = { stack: [], status: null };
const img = (p, w = "w342") => p ? `/api/media/img?p=${encodeURIComponent(p)}&w=${w}` : "";
const findView = () => state.find.stack[state.find.stack.length - 1] || { v: "home" };
const ageTxt = (ts) => { if (!ts) return ""; const d = (Date.now() / 1000 - ts) / 86400; return d < 1 ? `${Math.max(1, Math.round(d * 24))} Std` : `${Math.round(d)} T`; };
const dateDe = (s) => s ? new Date(s + "T12:00:00").toLocaleDateString("de-DE", { day: "2-digit", month: "2-digit", year: "numeric" }) : "";

$("#dlSwitch").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-p]");
  if (!b) return;
  if (b.dataset.p === "find" && b.classList.contains("active") && !$("#findPane").hidden) return findHome();   // nochmal tippen = Startseite
  $$("#dlSwitch button").forEach((x) => x.classList.toggle("active", x === b));
  $("#dlPane").hidden = b.dataset.p !== "dl";
  $("#findPane").hidden = b.dataset.p !== "find";
  if (b.dataset.p === "find") openFind();
  try { localStorage.setItem("nma_dlpane", b.dataset.p); } catch { /* egal */ }
});

async function openFind() {
  try { state.find.status = await api("/api/media/status"); } catch (err) { return toast(err.message, true); }
  renderSetup();
  if (!state.find.stack.length) findGo({ v: "home" }, true); else renderFind();
}

function renderSetup() {
  const st = state.find.status;
  const ix = st.indexers.filter((i) => i.enabled && i.has_key);
  $("#findIdx").innerHTML = `${ic("server")} Indexer${st.indexers.length ? ` <span>${ix.length}</span>` : ""}`;
  if (st.tmdb && ix.length) { $("#findSetup").innerHTML = ""; return; }
  if (ix.length) {
    $("#findSetup").innerHTML = `<details class="find-tmdb"><summary>${ic("film")} Cover &amp; Staffel-Übersicht freischalten (optional)</summary>
      <p class="dim small">Mit einem kostenlosen TMDB-Schlüssel zeigt bob Cover, deutsche Beschreibungen, Staffeln und welche Folgen dir fehlen.
      themoviedb.org → Konto → Einstellungen → API → Schlüssel anfordern.</p>
      <form id="tmdbForm" class="find-key"><input name="key" placeholder="TMDB-API-Schlüssel" autocomplete="off" spellcheck="false"><button class="btn sm primary">Speichern</button></form></details>`;
    return;
  }
  $("#findSetup").innerHTML = `<div class="card find-setup">
    <h2 class="c-violet">Einrichten</h2>
    <div class="fs-step ${st.tmdb ? "done" : ""}">${ic(st.tmdb ? "done" : "film")}<div><b>TMDB-Schlüssel</b>
      <span class="dim small">Für Cover, deutsche Beschreibungen, Staffeln und Folgen. Kostenlos: themoviedb.org → Konto anlegen → Einstellungen → API → Schlüssel anfordern.</span>
      ${st.tmdb ? `<span class="small c-green">eingerichtet</span>` : `<form id="tmdbForm" class="find-key"><input name="key" placeholder="API-Schlüssel oder Lesezugriffs-Token" autocomplete="off" spellcheck="false"><button class="btn sm primary">Speichern</button></form>`}</div></div>
    <div class="fs-step ${ix.length ? "done" : ""}">${ic(ix.length ? "done" : "server")}<div><b>Usenet-Indexer</b>
      <span class="dim small">Einer oder mehrere Newznab-Indexer mit Adresse und API-Schlüssel. Ohne Indexer kannst du stöbern, aber nichts laden.</span>
      ${ix.length ? `<span class="small c-green">${ix.length} aktiv</span>` : `<button class="btn sm" data-open-ix>${ic("server")} Indexer hinzufügen</button>`}</div></div>
  </div>`;
}
$("#findSetup").addEventListener("submit", async (e) => {
  if (e.target.id !== "tmdbForm") return;
  e.preventDefault();
  try {
    await api("/api/media/tmdb", { method: "POST", body: { key: e.target.key.value.trim() } });
    toast("✓ TMDB-Schlüssel gespeichert");
    state.find.stack = [];
    openFind();
  } catch (err) { toast(err.message, true); }
});
document.addEventListener("click", (e) => { if (e.target.closest("[data-open-ix]")) openIndexers(); });
$("#findIdx").addEventListener("click", openIndexers);

function findGo(view, replace = false) {
  if (replace) state.find.stack = [view]; else state.find.stack.push(view);
  renderFind();
  window.scrollTo({ top: 0 });
}
$("#findBack").addEventListener("click", () => { state.find.stack.pop(); renderFind(); });
const findHome = () => { $("#findQ").value = ""; findGo({ v: "home" }, true); };
$("#findHome").addEventListener("click", findHome);
$("#findForm").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = $("#findQ").value.trim();
  if (q) findGo({ v: "search", q }, findView().v === "search");
  $("#findQ").blur();
});

async function listMore(b) {
  const v = findView();
  b.disabled = true;
  try {
    const r = await api(`/api/media/list?key=${v.key}&page=${v.page + 1}`);
    v.page = r.page;
    $("#listGrid").insertAdjacentHTML("beforeend", r.items.map(posterCard).join(""));
    b.hidden = v.page >= r.pages;
  } catch (err) { toast(err.message, true); }
  b.disabled = false;
}

async function grabMissing(b, noPack = false) {
  const v = findView(), n = Number(b.dataset.grabMissing);
  const qual = state.find.qual === "all" ? "1080p" : state.find.qual;
  if (await ask({ title: noPack ? `Kein Staffel-Paket da – ${v.missing} Folge${v.missing === 1 ? "" : "n"} einzeln laden?` : `${v.missing} Folgen laden?`, ok: "laden",
    text: `${v.data.title} – Staffel ${n}\n\nbob schickt jede fehlende Folge einzeln an SABnzbd (beste deutsche Fassung, ${qual === "2160p" ? "4K" : qual}). Was du schon hast oder was gerade lädt, wird übersprungen.` }) === null) return;
  b.disabled = true;
  b.innerHTML = `${ic("download")} lädt …`;
  try {
    const r = await api("/api/media/grab_missing", { method: "POST", body: { tmdb: v.data.id, season: n, quality: qual } });
    const parts = [`${r.grabbed.length} Folge${r.grabbed.length === 1 ? "" : "n"} an SABnzbd geschickt`];
    if (r.skipped.length) parts.push(`${r.skipped.length} übersprungen`);
    if (r.not_german.length) parts.push(`${r.not_german.length} nicht in dieser Qualität/auf Deutsch`);
    toast(`✓ ${parts.join(" · ")}`, !r.grabbed.length);
    b.innerHTML = `${ic("check")} ${r.grabbed.length} gesendet`;
    setTimeout(refreshSeason, 1500);
  } catch (err) { toast(err.message, true); b.disabled = false; b.innerHTML = `${ic("download")} nochmal versuchen`; }
}

// Abo-Karte: kleines Cover, Titel, Einstellung, kurzer Status als farbiges Schildchen
function aboShort(x) {
  const st = x.status || "noch nicht geprüft", n = x.found || (st.split(":")[1] || "").split(",").filter((t) => t.trim()).length;
  if (/^neu:/.test(st)) return ["new", x.kind === "tv" ? `${n} neue Folge${n === 1 ? "" : "n"} auf Deutsch` : "neu auf Deutsch"];
  if (/^geladen:/.test(st)) return ["ok", `${n} Folge${n === 1 ? "" : "n"} geladen`];
  if (/^(auf Deutsch da|bessere Fassung)/.test(st)) return ["new", st];
  if (/^Fehler/.test(st)) return ["bad", st];
  if (/^(aktuell|hast du)/.test(st)) return ["ok", st];
  return ["", st];
}
// Neuigkeiten zuerst, dann Fehler, dann der Rest alphabetisch
const sortSubs = (l) => [...l].sort((a, b) => ({ new: 0, bad: 1 }[aboShort(a)[0]] ?? 2) - ({ new: 0, bad: 1 }[aboShort(b)[0]] ?? 2) || a.title.localeCompare(b.title, "de"));
const aboCard = (x) => {
  const [cls, txt] = aboShort(x);
  return `<button class="abo" data-kind="${x.kind}" data-id="${x.tmdb}" title="${esc(x.status || "")}">
    <span class="abo-img">${x.poster ? `<img loading="lazy" alt="" src="${img(x.poster, "w185")}">` : ic(x.kind === "tv" ? "tv" : "film")}</span>
    <span class="abo-t"><b>${esc(x.title)}</b>
      <small>${x.kind === "tv" ? "Serie" : "Film"} · ${x.mode === "auto" ? "lädt automatisch" : "meldet sich"} · ${x.quality === "any" ? "beste Qualität" : x.quality === "2160p" ? "4K" : esc(x.quality)}</small>
      <span class="abo-st ${cls}">${ic(cls === "new" ? "bell" : cls === "ok" ? "check" : cls === "bad" ? "alert" : "clock")}<span class="abo-st-x">${esc(txt.replace(/(\d+) Folgen? noch nicht auf Deutsch/, "$1 noch nicht auf Deutsch"))}</span></span></span></button>`;
};
const posterCard = (c) => `<button class="pcard" data-kind="${c.kind}" data-id="${c.id}" title="${esc(c.title)}${c.year ? ` (${c.year})` : ""}">
  <span class="pimg">${c.poster ? `<img loading="lazy" alt="" src="${img(c.poster)}">` : ic(c.kind === "tv" ? "tv" : "film")}
    ${c.have ? `<em class="phave">${ic("check")}${c.have !== "ja" ? esc(c.have) : ""}</em>` : ""}${c.sub ? `<em class="psub">${ic("bell")}</em>` : ""}<i class="pkind">${c.kind === "tv" ? "Serie" : "Film"}</i></span>
  <b>${esc(c.title)}</b><small class="${c.sub && /^(neu|geladen|auf Deutsch|bessere)/.test(c.year) ? "c-yellow" : ""}">${esc(c.year)}${c.rating ? ` · ★ ${c.rating.toLocaleString("de-DE")}` : ""}</small></button>`;

async function renderFind() {
  const v = findView(), body = $("#findBody");
  $("#findBack").hidden = state.find.stack.length <= 1;
  $("#findHome").classList.toggle("active", v.v === "home");
  if (!state.find.status?.tmdb) {
    if (!state.find.status?.indexers.some((i) => i.enabled && i.has_key)) { body.innerHTML = ""; return; }
    return renderRaw(v);
  }
  body.innerHTML = `<div class="dl-empty">${ic("sparkle")}<div>Lade …</div></div>`;
  try {
    if (v.v === "home") {
      const [r, sb] = await Promise.all([api("/api/media/discover"), api("/api/media/subs").catch(() => ({ subs: [] }))]);
      // Abos: EINE wischbare Zeile (Neuigkeiten zuerst) – egal wie viele; alle auf eigener Seite
      const subRow = sb.subs.length ? `<div class="find-row"><div class="row-between"><h3 class="dl-sub">Meine Abos</h3>
        <button class="linkbtn small" data-subs-page>Alle (${sb.subs.length}) ›</button></div>
        <div class="abo-strip">${sortSubs(sb.subs).map(aboCard).join("")}</div></div>` : "";
      body.innerHTML = subRow + r.rows.map((row) => `<div class="find-row"><div class="row-between"><h3 class="dl-sub">${esc(row.title)}</h3>
          <button class="linkbtn small" data-list="${row.key}" data-ltitle="${esc(row.title)}">Alle anzeigen ›</button></div>
        <div class="prow">${row.items.map(posterCard).join("")}</div></div>`).join("");
    } else if (v.v === "subs") {
      const sb = await api("/api/media/subs");
      const f = v.filter || "all";
      const list = sortSubs(sb.subs).filter((x) => f === "all" || (f === "new" ? aboShort(x)[0] === "new" : x.kind === f));
      const nNew = sb.subs.filter((x) => aboShort(x)[0] === "new").length;
      body.innerHTML = `<div class="row-between raw-head"><h3 class="dl-sub">Meine Abos (${sb.subs.length})</h3>
        <div class="raw-filters"><div class="seg seg-sm" id="subFilter">${[["all", "Alle"], ["new", `Neu${nNew ? ` (${nNew})` : ""}`], ["tv", "Serien"], ["movie", "Filme"]]
          .map(([k, l]) => `<button data-f="${k}" class="${k === f ? "active" : ""}">${l}</button>`).join("")}</div>
          <button class="btn sm" id="subCheckAll">${ic("refresh")} jetzt prüfen</button></div></div>
        ${list.length ? `<div class="abo-grid">${list.map(aboCard).join("")}</div>` : emptyBox("bell", sb.subs.length ? "Keine Abos in dieser Auswahl." : "Noch keine Abos – öffne eine Serie oder einen Film und tippe auf „Abonnieren“.")}`;
    } else if (v.v === "list") {
      const r = await api(`/api/media/list?key=${v.key}&page=1`);
      v.page = 1; v.pages = r.pages;
      body.innerHTML = `<h3 class="dl-sub">${esc(r.title)}</h3><div class="pgrid" id="listGrid">${r.items.map(posterCard).join("")}</div>
        <div class="list-more"><button class="btn" id="listMore" ${r.pages > 1 ? "" : "hidden"}>Mehr laden</button></div>`;
    } else if (v.v === "search") {
      $("#findQ").value = v.q;
      const r = await api(`/api/media/search?q=${encodeURIComponent(v.q)}`);
      body.innerHTML = `<h3 class="dl-sub">Treffer für „${esc(v.q)}“</h3>` +
        (r.items.length ? `<div class="pgrid">${r.items.map(posterCard).join("")}</div>` : emptyBox("search", "Nichts gefunden."));
    } else if (v.v === "tv" || v.v === "movie") {
      const d = await api(`/api/media/${v.v}?id=${v.id}`);
      v.data = d;
      body.innerHTML = heroHtml(d) + (v.v === "tv" ? `<div class="seg seasons" id="seasonTabs">${d.seasons.map((s) =>
        `<button data-s="${s.number}" class="${s.have >= s.episodes && s.episodes ? "full" : ""}">${s.number ? `Staffel ${s.number}` : "Extras"}<small>${s.have}/${s.episodes}</small></button>`).join("")}</div>
        <div class="qual-bar">${qualSeg()}</div><div id="seasonBody"></div>` : `<div class="card rel-card"><div class="row-between"><h3 class="dl-sub">Releases</h3>${qualSeg()}</div><div id="relBox"></div></div>`);
      if (v.v === "tv") {
        const last = [...d.seasons].reverse().find((s) => s.number > 0 && s.have > 0) || d.seasons.find((s) => s.number > 0) || d.seasons[0];
        if (last) loadSeason(d, v.season ?? last.number);
      } else loadReleases($("#relBox"), { kind: "movie", id: d.id });
    }
  } catch (err) { body.innerHTML = emptyBox("alert", esc(err.message)); }
}

const heroHtml = (d) => `<div class="hero">
  ${d.backdrop ? `<div class="hero-bg" style="background-image:url('${img(d.backdrop, "w780")}')"></div>` : ""}
  <div class="hero-in">
    <span class="hero-poster">${d.poster ? `<img alt="" src="${img(d.poster)}">` : ic(d.kind === "tv" ? "tv" : "film")}</span>
    <div class="hero-txt">
      <h2 class="hero-t">${esc(d.title)} ${d.year ? `<span class="dim">(${esc(d.year)})</span>` : ""}</h2>
      ${d.original && d.original !== d.title ? `<div class="dim small">${esc(d.original)}</div>` : ""}
      <div class="hero-meta">${[d.kind === "tv" ? "Serie" : "Film", ...(d.genres || []).slice(0, 3), d.runtime ? `${d.runtime} Min` : "",
        d.rating ? `★ ${d.rating.toLocaleString("de-DE")}` : "", d.status === "Ended" ? "beendet" : d.status === "Returning Series" ? "läuft weiter" : "",
        d.next ? `nächste Folge ${dateDe(d.next)}` : ""].filter(Boolean).map((x) => `<span>${esc(x)}</span>`).join("")}</div>
      ${d.have ? `<div class="hero-have">${ic("check")} ${d.kind === "movie" ? `Hast du schon${d.have !== "ja" ? ` in ${esc(d.have)}` : ""}` : "In deiner Bibliothek"}</div>` : ""}
      <div class="hero-act"><button class="btn sm ${d.sub ? "" : "primary"}" id="subBtn">${ic(d.sub ? "check" : "bell")} ${d.sub ? `Abonniert · ${d.sub.mode === "auto" ? "lädt automatisch" : "meldet sich"}` : "Abonnieren"}</button>
        ${d.sub ? `<span class="small dim">${esc(d.sub.status || "")}${d.sub.last_check ? ` · geprüft ${ago(d.sub.last_check)}` : ""}</span>` : ""}</div>
      <p class="hero-ov">${esc(d.overview || "Keine Beschreibung vorhanden.")}</p>
    </div></div></div>`;

// Folgen-Zustand: have (da) > queue (lädt) > done (geladen, wartet aufs Einsortieren) > miss / nde / future
function seasonStates(s) {
  const de = s.german, deHas = (n) => !de || de.includes(n) || de.includes("pack");
  const pend = s.pending || {};
  s.episodes.forEach((e) => {
    const p = pend[String(e.number)] || pend.pack;
    e.state = e.have ? "have" : p === "queue" ? "queue" : p === "done" ? "done" : !e.aired ? "future" : deHas(e.number) ? "miss" : "nde";
  });
  return {
    missing: s.episodes.filter((e) => e.state === "miss").length, nde: s.episodes.filter((e) => e.state === "nde").length,
    loading: s.episodes.filter((e) => e.state === "queue" || e.state === "done").length, have: s.episodes.filter((e) => e.have).length,
  };
}
const epStatus = (e, de) => e.have ? `${ic("check")} ${esc(e.have || "da")}`
  : { queue: `${ic("download")} lädt …`, done: `${ic("inbox")} geladen · einsortieren`, miss: de ? "fehlt · auf Deutsch da" : "fehlt",
      nde: "noch nicht auf Deutsch", future: "kommt noch" }[e.state];
const seasonHead = (s, n, c) => `${esc(s.name || `Staffel ${n}`)} · ${s.episodes.length} Folgen${c.missing ? ` · <span class="c-yellow">${c.missing} ${c.missing === 1 ? "fehlt" : "fehlen"}</span>` : ""}${c.loading ? ` · <span class="c-cyan">${c.loading} in Arbeit</span>` : ""}${c.nde ? ` · <span class="dim">${c.nde} noch nicht auf Deutsch</span>` : ""}`;

async function loadSeason(d, n) {
  findView().season = n;
  $$("#seasonTabs button").forEach((b) => b.classList.toggle("active", Number(b.dataset.s) === n));
  const box = $("#seasonBody");
  box.innerHTML = `<div class="dl-empty">${ic("tv")}<div>Lade Staffel …</div></div>`;
  try {
    const s = await api(`/api/media/season?id=${d.id}&s=${n}`);
    const c = seasonStates(s);
    Object.assign(findView(), { missing: c.missing, nde: c.nde });
    box.innerHTML = `<div class="card ep-card">
      <div class="row-between"><h3 class="dl-sub" id="seasonHead">${seasonHead(s, n, c)}</h3>
        <button class="btn sm" data-pack="${n}">${ic("download")} Ganze Staffel</button></div>
      <div id="packBox"></div>
      ${s.episodes.map((e) => `<div class="ep ${e.state}" data-ep="${e.number}">
        <button class="ep-row" data-ep-open="${e.number}">
          <span class="ep-n">${e.number}</span>
          <span class="ep-t"><b>${esc(e.title)}</b><small>${e.air ? dateDe(e.air) : "Termin offen"}</small></span>
          <span class="ep-s">${epStatus(e, s.german)}</span>
        </button><div class="ep-rel" hidden></div></div>`).join("")}</div>`;
  } catch (err) { box.innerHTML = emptyBox("alert", esc(err.message)); }
}

// Offene Staffel still aktualisieren (alle 30 s + beim Zurückkehren zum Fenster): nur Status/Farben, nichts klappt zu
async function refreshSeason() {
  const v = findView();
  if (document.hidden || state.tab !== "downloads" || $("#findPane").hidden || v.v !== "tv" || v.season == null || !$("#seasonHead")) return;
  try {
    const s = await api(`/api/media/season?id=${v.data.id}&s=${v.season}`);
    if (findView() !== v || v.season !== s.number) return;
    const c = seasonStates(s);
    Object.assign(v, { missing: c.missing, nde: c.nde });
    $("#seasonHead").innerHTML = seasonHead(s, s.number, c);
    for (const e of s.episodes) {
      const el = $(`.ep[data-ep="${e.number}"]`);
      if (!el) continue;
      el.classList.remove("have", "queue", "done", "miss", "nde", "future");
      el.classList.add(e.state);
      el.querySelector(".ep-s").innerHTML = epStatus(e, s.german);
    }
    const tab = $(`#seasonTabs button[data-s="${s.number}"]`);
    if (tab) { tab.querySelector("small").textContent = `${c.have}/${s.episodes.length}`; tab.classList.toggle("full", c.have >= s.episodes.length); }
  } catch { /* nächster Versuch in 30 s */ }
}
setInterval(refreshSeason, 30000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshSeason(); });

$("#findBody").addEventListener("click", (e) => {
  if (e.target.closest("[data-subs-page]")) return findGo({ v: "subs" });
  const sf = e.target.closest("#subFilter button");
  if (sf) { findView().filter = sf.dataset.f; return renderFind(); }
  const li = e.target.closest("[data-list]");
  if (li) return findGo({ v: "list", key: li.dataset.list });
  if (e.target.closest("#listMore")) return listMore(e.target.closest("#listMore"));
  const gm = e.target.closest("[data-grab-missing]");
  if (gm) return grabMissing(gm);
  const ab = e.target.closest(".abo");
  if (ab) return findGo({ v: ab.dataset.kind, id: ab.dataset.id });
  if (e.target.closest("#subBtn")) return openSub(findView().data);
  if (e.target.closest("#subCheckAll")) {
    api("/api/media/sub/check", { method: "POST", body: {} }).then(() => toast("✓ Abos werden geprüft – Ergebnis kommt per Push")).catch((err) => toast(err.message, true));
    return;
  }
  const qb = e.target.closest("#qualSeg button");
  if (qb) {
    state.find.qual = qb.dataset.q;
    try { localStorage.setItem("nma_qual", state.find.qual); } catch { /* egal */ }
    $$("#qualSeg button").forEach((x) => x.classList.toggle("active", x === qb));
    const v = findView();
    if (v.items) renderRawList(v); else renderFind();
    return;
  }
  const rk = e.target.closest("#rawKind button");
  if (rk) { const v = findView(); v.kind = rk.dataset.k; v.all = false; return renderFind(); }
  if (e.target.closest("#rawAll")) { findView().all = true; return renderFind(); }
  const c = e.target.closest(".pcard");
  if (c) return findGo({ v: c.dataset.kind, id: c.dataset.id });
  const st = e.target.closest("#seasonTabs button");
  if (st) return loadSeason(findView().data, Number(st.dataset.s));
  const ep = e.target.closest("[data-ep-open]");
  if (ep) {
    const box = ep.nextElementSibling;
    box.hidden = !box.hidden;
    if (!box.hidden && !box.dataset.loaded) { box.dataset.loaded = 1; loadReleases(box, { kind: "tv", id: findView().data.id, s: findView().season, e: Number(ep.dataset.epOpen) }); }
    return;
  }
  const pk = e.target.closest("[data-pack]");
  if (pk) {
    // Ganze Staffel: Paket suchen – gibt es keins, direkt anbieten, alle fehlenden Folgen einzeln zu laden
    const box = $("#packBox");
    box.hidden = false;
    return loadReleases(box, { kind: "tv", id: findView().data.id, s: Number(pk.dataset.pack), packOnly: true }).then(() => {
      const gm = box.querySelector("[data-grab-missing]");
      if (gm && !box.querySelector(".rel, .rgroup")) grabMissing(gm, true);
    });
  }
  const all = e.target.closest("[data-rel-all]");
  if (all) return loadReleases(all.closest(".rel-host"), { ...JSON.parse(all.dataset.relAll), all: 1 });
  const g = e.target.closest("[data-grab]");
  if (g) return grabRelease(g);
});

// Lesbarer Titel aus dem Release-Namen: alles vor SxxEyy / Jahr / Sprache, Punkte → Leerzeichen
const relTitle = (t) => {
  // Erscheinungsjahr = Jahreszahl, auf die direkt Sprache/Auflösung/Staffel folgt (sonst wäre „Blade Runner 2049“ falsch)
  const y = t.match(/^(.+?)[._ ]((?:19|20)\d{2})[._ ](?=(?:german|deutsch|dl|ml|\d{3,4}p|s\d{1,3}|complete|uncut|extended|remastered|web|bluray|hdtv)(?:[._ -]|$))/i);
  if (y) return `${y[1].replace(/[._]/g, " ").trim()} (${y[2]})`;
  const m = t.match(/^(.*?)[._ ](?:S\d{1,3}(?:E\d{1,4})?|german|deutsch|dl|\d{3,4}p)(?=[._ -]|$)/i);
  return (m ? m[1] : t.replace(/-[^-]+$/, "")).replace(/[._]/g, " ").trim();
};
// Kurzinfo für die Rückfrage: „720p · WEB · 1,6 GiB · DE + EN“
const relMeta = (i) => [i.res === "2160p" ? "4K" : i.res || "SD", i.src, i.hdr, bytes(i.size), i.dual ? "DE + EN" : i.german ? "DE" : ""].filter(Boolean).join(" · ");
const relRow = (i) => `<div class="rel ${i.better ? "better" : ""}">
  <div class="rel-t">${esc(relTitle(i.title))}</div>
  <div class="rel-tags">${[i.res || "?", i.src, i.codec, i.hdr, i.audio].filter(Boolean).map((t, k) => `<span class="${k ? "" : "q"}">${esc(t)}</span>`).join("")}
    ${i.dual ? `<span class="de">DE + EN</span>` : i.german ? `<span class="de">DE</span>` : ""}${i.pack ? `<span>Staffel-Paket</span>` : i.season != null && i.episode != null ? `<span>S${String(i.season).padStart(2, "0")}E${String(i.episode).padStart(2, "0")}</span>` : ""}${i.better ? `<span class="up">besser als deins</span>` : ""}</div>
  <div class="rel-name" title="${esc(i.title)}">${esc(i.title)}</div>
  <div class="rel-meta"><span>${bytes(i.size)}</span>${i.date ? `<span>vor ${ageTxt(i.date)}</span>` : ""}${i.grabs ? `<span>${i.grabs}× geladen</span>` : ""}<span>${esc(i.indexer)}${i.also.length ? ` +${i.also.length}` : ""}</span></div>
  <button class="btn sm primary rel-go" data-grab="${esc(i.link)}" data-title="${esc(i.title)}" data-meta="${esc(relMeta(i))}">${ic("download")} Laden</button></div>`;

// Qualitätsstufen: Filter (gemerkt) + gleiche Titel zu einer Karte mit Qualitäts-Knöpfen zusammenfassen
const QUALS = [["all", "Alle"], ["2160p", "4K"], ["1080p", "1080p"], ["720p", "720p"], ["SD", "SD"]];
state.find.qual = (() => { try { return localStorage.getItem("nma_qual") || "all"; } catch { return "all"; } })();
const qualOk = (i) => state.find.qual === "all" || (i.res || "SD") === state.find.qual || (state.find.qual === "SD" && !i.res);
const qualSeg = () => `<div class="seg seg-sm" id="qualSeg">${QUALS.map(([k, l]) => `<button data-q="${k}" class="${k === state.find.qual ? "active" : ""}">${l}</button>`).join("")}</div>`;
const epTag = (i) => i.pack ? `Staffel ${i.season} komplett` : i.season != null && i.episode != null ? `S${String(i.season).padStart(2, "0")}E${String(i.episode).padStart(2, "0")}` : "";
function relGroups(items) {
  const groups = new Map();
  for (const i of items) {
    const key = relTitle(i.title).toLowerCase() + "|" + epTag(i);
    if (!groups.has(key)) groups.set(key, { title: relTitle(i.title), tag: epTag(i), items: [], date: 0 });
    const g = groups.get(key);
    g.items.push(i);
    g.date = Math.max(g.date, i.date || 0);
  }
  return [...groups.values()];
}
const qvBtn = (i) => `<button class="qv ${i.better ? "better" : ""}" data-grab="${esc(i.link)}" data-title="${esc(i.title)}" data-meta="${esc(relMeta(i))}" title="${esc(i.title)} · ${esc(i.indexer)}">
  <b>${esc(i.res === "2160p" ? "4K" : i.res || "SD")}</b><span>${esc([i.src, i.hdr, i.codec === "H.265" ? "H.265" : ""].filter(Boolean).join(" · "))}</span>
  <em>${bytes(i.size)}${i.dual ? " · DE+EN" : ""}</em>${ic("download")}</button>`;
// Gleiche Regel wie media.pref_key: 1080p H.265 → 720p H.265 → 1080p → 720p → 4K → SD; je Stufe kleinste Datei zuerst,
// verdächtig winzige Dateien (kaputt/Fake) ans Ende
const REL_TIER = { "1080p|1": 0, "720p|1": 1, "1080p|0": 2, "720p|0": 3, "2160p|1": 4, "2160p|0": 5 };
const relTiny = (i) => ["720p", "1080p", "2160p"].includes(i.res) && i.size && !i.pack && i.size < (i.episode != null ? 120e6 : 500e6);
const relLD = (i) => /[._ -](LD|MD)[._ -]/.test(i.title || "");   // Kino-Ton mitgeschnitten → schlechter
const relPref = (a, b) => (relTiny(a) - relTiny(b))
  || ((REL_TIER[`${a.res}|${a.codec === "H.265" ? 1 : 0}`] ?? 6) - (REL_TIER[`${b.res}|${b.codec === "H.265" ? 1 : 0}`] ?? 6))
  || (relLD(a) - relLD(b)) || ((a.size || 1e15) - (b.size || 1e15)) || (b.date - a.date);
const groupCard = (g) => {
  const v = [...g.items].sort(relPref);
  return `<div class="rgroup">
    <div class="rg-head"><b>${esc(g.title)}</b>${g.tag ? `<span class="rg-tag">${esc(g.tag)}</span>` : ""}<small>${g.date ? `vor ${ageTxt(g.date)}` : ""}</small></div>
    <div class="rg-q">${v.slice(0, 6).map(qvBtn).join("")}</div>
    ${v.length > 6 ? `<details class="rg-more"><summary>${v.length - 6} weitere Fassungen</summary><div class="rg-q">${v.slice(6).map(qvBtn).join("")}</div></details>` : ""}</div>`;
};

// Einfacher Modus ohne TMDB: direkt bei den Indexern suchen (oder neueste Releases)
async function renderRaw(v) {
  const body = $("#findBody"), kind = v.kind || "all";
  if (v.q) $("#findQ").value = v.q;
  body.innerHTML = `<div class="row-between raw-head"><h3 class="dl-sub">${v.q ? `Releases für „${esc(v.q)}“` : "Neueste Releases"}</h3>
    <div class="raw-filters"><div class="seg seg-sm" id="rawKind">${[["all", "Alle"], ["movie", "Filme"], ["tv", "Serien"]].map(([k, l]) => `<button data-k="${k}" class="${k === kind ? "active" : ""}">${l}</button>`).join("")}</div>${qualSeg()}</div></div>
    <div id="rawBox" class="raw-box"><div class="rel-load">${ic("search")} Suche bei den Indexern …</div></div>`;
  try {
    const r = await api(`/api/media/raw?q=${encodeURIComponent(v.q || "")}&kind=${kind}${v.all ? "&all=1" : ""}`);
    const errs = r.errors.length ? `<div class="small c-yellow rel-err">${ic("alert")} ${r.errors.map(esc).join(" · ")}</div>` : "";
    const more = r.hidden && !v.all ? `<button class="linkbtn small" id="rawAll">${r.hidden} nicht-deutsche Releases auch zeigen</button>` : "";
    v.items = r.items;
    v.head = errs; v.more = more;
    renderRawList(v);
  } catch (err) { $("#rawBox").innerHTML = `<div class="small c-red rel-err">${ic("alert")} ${esc(err.message)}</div>`; }
}

function renderRawList(v) {
  const groups = relGroups(v.items.filter(qualOk));
  $("#rawBox").innerHTML = v.head + (groups.length ? capList(`raw${v.q}${v.kind}${state.find.qual}`, groups.map(groupCard), "weitere Titel", 20, 0)
    : emptyBox("search", v.items.length ? "Nichts in dieser Qualität – anderen Filter wählen." : "Nichts gefunden.")) + v.more;
}

async function loadReleases(box, q) {
  box.classList.add("rel-host");
  box.innerHTML = `<div class="rel-load">${ic("search")} Suche bei den Indexern …</div>`;
  try {
    const r = await api(`/api/media/releases?kind=${q.kind}&id=${q.id}${q.s != null ? `&s=${q.s}` : ""}${q.e != null ? `&e=${q.e}` : ""}${q.all ? "&all=1" : ""}`);
    let items = r.items.filter(qualOk);
    if (q.packOnly) items = items.filter((i) => i.pack);
    const errs = r.errors.length ? `<div class="small c-yellow rel-err">${ic("alert")} ${r.errors.map(esc).join(" · ")}</div>` : "";
    const more = r.hidden && !q.all ? `<button class="linkbtn small" data-rel-all='${esc(JSON.stringify(q))}'>${r.hidden} nicht-deutsche Releases auch zeigen</button>` : "";
    const miss = q.packOnly ? findView().missing || 0 : 0;
    const single = miss ? `<div class="grab-missing"><div><b>${items.length ? "Oder" : "Kein Staffel-Paket –"} alle ${miss} fehlenden Folgen einzeln laden</b>
        <small>Je Folge die beste deutsche Fassung in ${state.find.qual === "all" ? "1080p" : esc(state.find.qual === "2160p" ? "4K" : state.find.qual)} · Vorhandenes wird übersprungen</small></div>
        <button class="btn sm primary" data-grab-missing="${q.s}">${ic("download")} ${miss} Folgen laden</button></div>` : "";
    box.innerHTML = errs + (items.length ? capList(`rel${q.kind}${q.id}${q.s}${q.e}${q.packOnly ? "p" : ""}`, items.map(relRow), "weitere Releases", 8, 0)
      : q.packOnly ? "" : emptyBox("search", "Keine passenden Releases gefunden.")) + single + (q.packOnly && !items.length && !miss ? emptyBox("search", findView().nde
        ? `Kein Staffel-Paket – und die ${findView().nde} fehlenden Folgen gibt es noch nicht auf Deutsch. bob meldet sich, wenn du die Serie abonnierst.`
        : "Kein Staffel-Paket gefunden – dir fehlt aus dieser Staffel aber auch nichts.") : "") + more;
  } catch (err) { box.innerHTML = `<div class="small c-red rel-err">${ic("alert")} ${esc(err.message)}</div>`; }
}

async function grabRelease(b) {
  const t = b.dataset.title, tag = (t.match(/S\d{1,3}E\d{1,4}/i) || [""])[0].toUpperCase();
  if (await ask({ title: "Laden?", ok: "laden",
    text: `${relTitle(t)}${tag ? ` · ${tag}` : ""}\n${b.dataset.meta || ""}\n\nSABnzbd lädt es herunter, danach erscheint es wie gewohnt zum Einsortieren.\n\n${t}` }) === null) return;
  b.disabled = true;
  try {
    const body = { link: b.dataset.grab, title: b.dataset.title };
    try {
      await api("/api/media/grab", { method: "POST", body });
    } catch (err) {
      if (err.status !== 409) throw err;
      // Schon vorhanden (Jellyfin) oder lädt schon → nachfragen
      const d = err.data.dup || {};
      const text = d.have ? `${d.message}${d.better ? `\n\nDiese Fassung ist besser als deine – beim Einsortieren wird die alte ersetzt.` : "\n\nDiese Fassung ist nicht besser als deine."}` : d.message;
      if (await ask({ title: d.better ? "Bessere Fassung laden?" : "Hast du schon", text, ok: "trotzdem laden", danger: !d.better }) === null) { b.disabled = false; return; }
      await api("/api/media/grab", { method: "POST", body: { ...body, force: true } });
    }
    b.innerHTML = `${ic("check")} Gesendet`;
    setTimeout(refreshSeason, 1500);
    b.classList.remove("primary");
    toast("✓ An SABnzbd übergeben");
  } catch (err) { b.disabled = false; toast(err.message, true); }
}

// Abo anlegen / ändern / beenden
function openSub(d) {
  const f = $("#subForm"), sub = d.sub;
  $("#subTitle").textContent = `${d.title} ${sub ? "– Abo" : "abonnieren"}`;
  f.mode.value = sub?.mode || "notify";
  f.quality.value = sub?.quality || "1080p";
  f.upgrade.checked = sub ? sub.upgrade : true;
  $("#subUpgradeRow").hidden = d.kind !== "movie";
  $("#subInfo").textContent = d.kind === "tv"
    ? "bob prüft jede Stunde, ob es fehlende Folgen auf Deutsch gibt. Was du laut Jellyfin schon hast, wird nie doppelt geladen."
    : "bob prüft jede Stunde, ob es den Film auf Deutsch gibt (oder besser als deinen). Doppelt wird nie geladen.";
  $("#subRemove").hidden = !sub;
  f.dataset.kind = d.kind; f.dataset.id = d.id; f.dataset.sid = sub?.id || "";
  $("#subModal").hidden = false;
}
$("#subClose").addEventListener("click", () => ($("#subModal").hidden = true));
$("#subForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/api/media/sub/save", { method: "POST", body: { kind: f.dataset.kind, tmdb: f.dataset.id, mode: f.mode.value, quality: f.quality.value, upgrade: f.upgrade.checked } });
    $("#subModal").hidden = true;
    toast("✓ Abonniert – bob prüft gleich das erste Mal");
    setTimeout(renderFind, 1500);
  } catch (err) { toast(err.message, true); }
});
$("#subRemove").addEventListener("click", async () => {
  const f = $("#subForm");
  if (await ask({ title: "Abo beenden?", text: "bob meldet sich für diesen Titel nicht mehr. Bereits Geladenes bleibt.", ok: "beenden", danger: true }) === null) return;
  try {
    await api("/api/media/sub/remove", { method: "POST", body: { id: f.dataset.sid } });
    $("#subModal").hidden = true;
    toast("✓ Abo beendet");
    renderFind();
  } catch (err) { toast(err.message, true); }
});

// Indexer verwalten
async function openIndexers() {
  $("#ixModal").hidden = false;
  ixFormReset();
  renderIndexers();
}
async function renderIndexers() {
  try { state.find.status = await api("/api/media/status"); } catch (err) { return toast(err.message, true); }
  const l = state.find.status.indexers;
  $("#ixList").innerHTML = l.length ? l.map((i, k) => `<div class="dl-item ix" data-ix="${i.id}">
    <div class="dl-ico">${ic(i.error ? "alert" : i.enabled ? "server" : "x")}</div>
    <div class="dl-main"><div class="dl-name">${esc(i.name)}${i.enabled ? "" : ` <span class="dim">(aus)</span>`}</div>
      <div class="dl-meta"><span>${esc(i.url.replace(/^https?:\/\//, ""))}</span><span>heute ${i.grabs || 0}${i.limit ? ` / ${i.limit}` : ""} Downloads · ${i.used} Suchen</span>${i.error ? `<span class="c-red">${esc(i.error)}</span>` : ""}</div></div>
    <div class="dl-acts"><button class="ib" data-ixa="up" title="nach oben" ${k ? "" : "disabled"}>↑</button><button class="ib" data-ixa="test" title="Testen">${ic("refresh")}</button>
      <button class="ib" data-ixa="edit" title="Bearbeiten">${ic("pencil")}</button><button class="ib danger" data-ixa="remove" title="Löschen">${ic("trash")}</button></div></div>`).join("")
    : `<p class="dim small">Noch kein Indexer eingerichtet.</p>`;
  renderSetup();
}
function ixFormReset() {
  const f = $("#ixForm");
  f.reset(); f.id.value = "";
  $("#ixFormTitle").textContent = "Indexer hinzufügen";
  $("#ixKeyHint").textContent = "im Profil des Indexers";
  $("#ixReset").hidden = true;
  $("#ixError").textContent = "";
}
$("#ixReset").addEventListener("click", ixFormReset);
$("#ixClose").addEventListener("click", () => { $("#ixModal").hidden = true; if (!$("#findPane").hidden) openFind(); });
$("#ixList").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-ixa]");
  if (!b) return;
  const id = b.closest("[data-ix]").dataset.ix, act = b.dataset.ixa;
  const ix = state.find.status.indexers.find((i) => i.id === id);
  try {
    if (act === "test") { const r = await api("/api/media/indexer/test", { method: "POST", body: { id } }); toast(r.ok ? `✓ ${r.message}` : `✗ ${r.message}`, !r.ok); }
    if (act === "up") await api("/api/media/indexer/move", { method: "POST", body: { id, up: true } });
    if (act === "remove") {
      if (await ask({ title: `${ix.name} löschen?`, text: "Der Indexer wird aus bob entfernt (dein Konto beim Indexer bleibt).", ok: "löschen", danger: true }) === null) return;
      await api("/api/media/indexer/remove", { method: "POST", body: { id } });
    }
    if (act === "edit") {
      const f = $("#ixForm");
      f.id.value = id; f.name.value = ix.name; f.url.value = ix.url; f.limit.value = ix.limit; f.enabled.checked = ix.enabled; f.apikey.value = "";
      $("#ixFormTitle").textContent = `${ix.name} bearbeiten`;
      $("#ixKeyHint").textContent = "leer lassen = alten Schlüssel behalten";
      $("#ixReset").hidden = false;
      f.scrollIntoView({ behavior: "smooth", block: "nearest" });
      return;
    }
  } catch (err) { toast(err.message, true); }
  renderIndexers();
});
$("#ixForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  $("#ixError").textContent = "";
  try {
    const r = await api("/api/media/indexer/save", { method: "POST", body: { id: f.id.value || undefined, name: f.name.value.trim(), url: f.url.value.trim(),
      apikey: f.apikey.value.trim(), limit: Number(f.limit.value) || 0, enabled: f.enabled.checked } });
    toast(r.ok ? `✓ Gespeichert – ${r.message}` : `Gespeichert, aber: ${r.message}`, !r.ok);
    ixFormReset();
    renderIndexers();
  } catch (err) { $("#ixError").textContent = err.message; }
});

// ------------------------------------------------------------ Start
async function init() {
  try {
    const me = await api("/api/me");
    setElev(me.elev);
    try { const t = localStorage.getItem("nma_tab"); if (t) setTab(t); } catch { /* egal */ }
    showApp();
  } catch {
    showLogin();
  }
}
init();
