"use strict";

const REFRESH_MS = 15000;
const JUST_LANDED_SECS = 24 * 3600;
const COLORS = { airborne: "#16a34a", ground: "#f59e0b", lost: "#64748b", not_seen: "#64748b" };
const STATUS = { airborne: "Airborne", ground: "On ground", lost: "Out of coverage", not_seen: "Not seen yet" };
const ui = { tab: null, search: "", selected: null, source: "All", mktSearch: "", showAllMarkets: false };
let state = null;
let detailCache = { tail: null, data: null };

// ---------- utils
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const $ = (id) => document.getElementById(id);
const now = () => Date.now() / 1000;
function ago(ts) {
  if (!ts) return "never";
  const s = Math.max(0, now() - ts);
  if (s < 60) return Math.round(s) + "s ago";
  if (s < 3600) return Math.round(s / 60) + "m ago";
  if (s < 86400) return Math.round(s / 3600) + "h ago";
  return Math.round(s / 86400) + "d ago";
}
const clock = (ts) => new Date(ts * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const apt = (a) => (a ? `${esc(a.code)}${a.city ? " " + esc(a.city) : ""}` : "unknown field");
const aptFull = (a) => (a ? `${esc(a.name)} (${esc(a.code)})${a.city ? ", " + esc(a.city) : ""}${a.country ? " " + esc(a.country) : ""}` : "an unknown field");
const shortType = (t) => (t || "").replace(/^(Gulfstream Aerospace( Corp)?|Iai Ltd|Bombardier Inc|Dassault( Aviation)?|Textron Aviation Inc|Cessna( Aircraft Co)?|Embraer( Sa| S A| Executive Aircraft Inc)?|Learjet Inc\.?|Honda Aircraft Co Llc|Hawker Beechcraft Corp|Canadair Ltd)\s*/i, "");
const pct = (p) => (p == null ? "–" : Math.round(p * 100) + "%");
function vol(v, unit) {
  if (v == null) return "–";
  const n = v >= 1e6 ? (v / 1e6).toFixed(1) + "M" : v >= 1e3 ? (v / 1e3).toFixed(0) + "k" : v.toFixed(0);
  return unit === "USD" ? "$" + n : n + " ct";
}
const fl = (alt) => (alt == null ? "?" : alt >= 18000 ? "FL" + Math.round(alt / 100) : alt.toLocaleString() + " ft");

// ---------- plane classification
const justLanded = (p) => p.last_event && p.last_event.type === "landing" && now() - p.last_event.ts < JUST_LANDED_SECS;
const isAway = (p) => p.away_km != null;
const TABS = [
  { id: "live", label: "Broadcasting", test: (p) => p.broadcasting,
    sort: (a, b) => (a.status === "airborne" ? 0 : 1) - (b.status === "airborne" ? 0 : 1) || b.last_seen - a.last_seen },
  { id: "landed", label: "Just landed", test: justLanded, sort: (a, b) => b.last_event.ts - a.last_event.ts },
  { id: "away", label: "Away from home", test: isAway, sort: (a, b) => b.away_km - a.away_km },
  { id: "all", label: "All", test: () => true,
    sort: (a, b) => (b.broadcasting - a.broadcasting) || ((b.last_seen || 0) - (a.last_seen || 0)) || a.company.localeCompare(b.company) || a.tail.localeCompare(b.tail) },
];

function matchesSearch(p, q) {
  if (!q) return true;
  const a = p.at_airport || {}, d = p.dest_guess || {}, o = p.origin || {}, le = (p.last_event && p.last_event.airport) || {};
  return [p.tail, p.company, p.person, p.aircraft, p.owner, p.reg_base, p.last && p.last.callsign,
    a.code, a.city, a.name, d.code, d.city, o.code, o.city, le.code, le.city]
    .some((s) => s && String(s).toLowerCase().includes(q));
}

function rowSub(p) {
  if (p.status === "airborne") {
    const route = `${p.origin ? apt(p.origin) : "picked up en route"} → ${p.dest_guess ? "<b>" + apt(p.dest_guess) + "</b>?" : "…"}`;
    return `${fl(p.last.alt)}${p.last.gs ? " · " + Math.round(p.last.gs) + " kt" : ""} · ${route}`;
  }
  if (p.status === "ground") {
    const where = `On ground at <b>${apt(p.at_airport)}</b>`;
    return isAway(p) ? `${where} · <span class="away">${p.away_km.toLocaleString()} km from HQ</span>` : where;
  }
  if (p.status === "lost") return `Out of receiver range, last at ${fl(p.last && p.last.alt)}`;
  return `${esc(shortType(p.aircraft) || "Aircraft")} · not broadcasting since tracking began`;
}

// ---------- map
const map = L.map("map", { worldCopyJump: true }).setView([39, -96], 4);
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors · positions <a href="https://adsb.lol">adsb.lol</a> (ODbL)',
  maxZoom: 19,
}).addTo(map);
const WorldControl = L.Control.extend({
  options: { position: "topleft" },
  onAdd() {
    const b = L.DomUtil.create("a", "leaflet-bar world-btn");
    b.href = "#"; b.title = "Zoom out to the whole world"; b.textContent = "World";
    L.DomEvent.on(b, "click", (e) => { L.DomEvent.stop(e); map.setView([25, 0], 2); });
    return b;
  },
});
new WorldControl().addTo(map);
const layers = { sites: L.layerGroup().addTo(map), planes: L.layerGroup().addTo(map), sel: L.layerGroup().addTo(map) };
const markers = {};
let fitted = false;

function planeIcon(track, color, selected) {
  const size = selected ? 34 : 26;
  const svg = `<svg width="${size}" height="${size}" viewBox="0 0 24 24" style="transform:rotate(${track || 0}deg)">
    <path fill="${color}" stroke="#fff" stroke-width="1.2" d="M12 2c.8 0 1.3.9 1.3 2v5.2l7.7 4.6v2l-7.7-2.3v4.6l2.2 1.7V21L12 20l-3.5 1v-1.2l2.2-1.7v-4.6L3 15.8v-2l7.7-4.6V4c0-1.1.5-2 1.3-2z"/></svg>`;
  return L.divIcon({ className: "plane-icon" + (selected ? " sel" : ""), html: svg, iconSize: [size, size], iconAnchor: [size / 2, size / 2] });
}

function drawSites() {
  layers.sites.clearLayers();
  for (const w of state.watchlist) {
    for (const s of w.sites || []) {
      L.circleMarker([s.lat, s.lon], { radius: 3, color: "#2563eb", fillColor: "#2563eb", fillOpacity: 0.8, weight: 1 })
        .bindTooltip(`${esc(s.name)}`).addTo(layers.sites);
    }
  }
}

function drawPlanes() {
  layers.planes.clearLayers();
  const pts = [];
  for (const p of state.planes) {
    if (!p.last) continue;
    const color = COLORS[p.status] || COLORS.lost;
    const sel = p.tail === ui.selected;
    if (p.status === "airborne" && p.trail && p.trail.length > 1) {
      L.polyline(p.trail.map((t) => [t[0], t[1]]), { color, weight: sel ? 3 : 2, opacity: 0.85 }).addTo(layers.planes);
    }
    if (p.dest_guess) {
      L.polyline([[p.last.lat, p.last.lon], [p.dest_guess.lat, p.dest_guess.lon]], { color: "#db2777", weight: 2, dashArray: "6 6" }).addTo(layers.planes);
    }
    const m = L.marker([p.last.lat, p.last.lon], { icon: planeIcon(p.last.track, color, sel), zIndexOffset: sel ? 1000 : p.broadcasting ? 500 : 0 })
      .bindTooltip(`<b>${esc(p.tail)}</b> · ${esc(p.company)}<br>${STATUS[p.status]}${p.status === "ground" ? " · " + apt(p.at_airport) : ""}`)
      .on("click", () => select(p.tail, false))
      .addTo(layers.planes);
    markers[p.tail] = m;
    if (p.broadcasting) pts.push([p.last.lat, p.last.lon]);
  }
  if (!fitted && pts.length) { map.fitBounds(pts, { padding: [40, 40], maxZoom: 6 }); fitted = true; }
}

function drawSelectedTrail() {
  layers.sel.clearLayers();
  const d = detailCache.data;
  if (!d || d.tail !== ui.selected) return;
  const p = state.planes.find((x) => x.tail === ui.selected);
  if (p && p.status !== "airborne" && d.last_trail.length > 1) {
    L.polyline(d.last_trail.map((t) => [t[0], t[1]]), { color: "#2563eb", weight: 3, opacity: 0.7, dashArray: "5 6" })
      .bindTooltip("Last recorded flight").addTo(layers.sel);
  }
}

// ---------- planes panel
function drawPlaneList() {
  const q = ui.search.trim().toLowerCase();
  const pool = state.planes.filter((p) => matchesSearch(p, q));
  if (!ui.tab) ui.tab = state.planes.some((p) => p.broadcasting) ? "live" : "all";
  $("tabs").innerHTML = TABS.map((t) => `<button class="tab ${ui.tab === t.id ? "on" : ""}" data-t="${t.id}">${t.label}<b>${pool.filter(t.test).length}</b></button>`).join("");
  for (const el of $("tabs").querySelectorAll(".tab")) el.onclick = () => { ui.tab = el.dataset.t; drawPlaneList(); };

  const tab = TABS.find((t) => t.id === ui.tab);
  const rows = pool.filter(tab.test).sort(tab.sort);
  const live = state.planes.filter((p) => p.broadcasting).length;
  $("plane-count").textContent = `${state.planes.length} tracked · ${live} broadcasting`;
  $("plane-list").innerHTML = rows.map((p) => {
    const when = ui.tab === "landed" ? ago(p.last_event.ts) : p.last_seen ? ago(p.last_seen) : "";
    const st = p.broadcasting ? p.status : p.status === "not_seen" ? "not_seen" : "lost";
    return `<div class="prow ${p.tail === ui.selected ? "sel" : ""}" data-tail="${esc(p.tail)}" title="${esc(p.owner || "")}">
      <i class="dot ${st}"></i>
      <div class="top"><span class="tail">${esc(p.tail)}</span> <span class="co">${esc(p.company)}${p.person && p.person !== "Corporate fleet" ? " · " + esc(p.person) : ""}</span></div>
      <span class="when">${when}</span>
      <div class="sub">${ui.tab === "landed" ? `Landed at <b>${apt(p.last_event.airport)}</b>${p.last_event.probable ? " (probable)" : ""}${isAway(p) ? ` · <span class="away">away from HQ</span>` : ""}` : rowSub(p)}</div>
    </div>`;
  }).join("") || `<div class="empty">${emptyText()}</div>`;
  for (const el of $("plane-list").querySelectorAll(".prow")) el.onclick = () => select(el.dataset.tail, true);
}

function emptyText() {
  if (ui.search) return "No planes match that search.";
  return { live: "No tracked jet is broadcasting right now.",
    landed: "No landings recorded in the last 24 hours. Landings are recorded while the server runs.",
    away: "No tracked jet is on the ground away from its company's HQ right now.", all: "Watchlist is empty." }[ui.tab];
}

// ---------- selection + detail
const planeUrl = (tail) => "api/plane/" + encodeURIComponent(tail) + ".json";
async function select(tail, pan) {
  ui.selected = tail;
  ui.showAllMarkets = false;
  const p = state.planes.find((x) => x.tail === tail);
  if (pan && p && p.last) map.flyTo([p.last.lat, p.last.lon], Math.max(map.getZoom(), 7), { duration: 0.8 });
  drawAll();
  try {
    const r = await fetch(planeUrl(tail), { cache: "no-store" });
    detailCache = { tail, data: await r.json() };
  } catch (e) { detailCache = { tail, data: null }; }
  if (ui.selected === tail) { drawDetail(); drawSelectedTrail(); }
}

const note = (p) => (state.watchlist.find((w) => w.company === p.company) || {}).notes;

function drawDetail() {
  const p = state.planes.find((x) => x.tail === ui.selected);
  if (!p) {
    $("detail").innerHTML = `<h2>Plane details</h2><div class="empty">Click a plane on the map or in the list to see its details, flight history and its company's prediction markets.</div>`;
    return;
  }
  const d = detailCache.tail === p.tail ? detailCache.data : null;
  const hist = d ? d.history : null;
  const flights = hist && hist.length
    ? `<table class="hist">${hist.slice(0, 50).map((e) => `<tr><td class="meta">${clock(e.ts)}</td>
        <td>${e.type === "takeoff" ? "🛫 Departed" : "🛬 Landed" + (e.probable ? " (probable)" : "")}</td><td>${aptFull(e.airport)}</td></tr>`).join("")}</table>`
    : `<div class="empty">${hist ? "No takeoffs or landings recorded yet. History builds while the server runs." : "Loading…"}</div>`;
  const live = p.last ? `${STATUS[p.status]}${p.status === "airborne" ? ` · ${fl(p.last.alt)} · ${Math.round(p.last.gs || 0)} kt` : ""} · seen ${ago(p.last_seen)}` : "Not seen since tracking began";
  $("detail").innerHTML = `
    <div class="panel-head"><h2>${esc(p.tail)} <span class="hint">${esc(p.company)}</span></h2><span class="badge ${p.status}">${STATUS[p.status]}</span></div>
    <dl class="kv">
      <dt>Company</dt><dd>${esc(p.company)}${p.ticker ? ` <span class="tag">${esc(p.ticker)}${p.rank ? ` · #${p.rank} US by revenue` : ""}</span>` : ""}</dd>
      <dt>Person</dt><dd>${esc(p.person || "–")}</dd>
      <dt>Aircraft</dt><dd>${esc(p.aircraft || (p.last && p.last.type) || "–")}</dd>
      <dt>Registered to</dt><dd>${esc(p.owner || "–")}${p.reg_base ? " · " + esc(p.reg_base) : ""}${p.registry ? ` <span class="tag">(${esc(p.registry)})</span>` : ""}</dd>
      <dt>Now</dt><dd>${live}</dd>
      ${p.status === "airborne" ? `<dt>Route</dt><dd>${p.origin ? aptFull(p.origin) : "picked up en route"} → ${p.dest_guess ? aptFull(p.dest_guess) + " (guess from descent)" : "unknown until it descends"}</dd>` : ""}
      ${p.status === "ground" ? `<dt>At</dt><dd>${aptFull(p.at_airport)}${isAway(p) ? ` · <span class="away">${p.away_km.toLocaleString()} km from HQ</span>` : " · home area"}</dd>` : ""}
      ${p.home_airport ? `<dt>Usual base</dt><dd>${esc(p.home_airport)} (most landings)</dd>` : ""}
      ${p.last && p.last.callsign ? `<dt>Callsign</dt><dd>${esc(p.last.callsign)}</dd>` : ""}
      ${note(p) ? `<dt>Why tracked</dt><dd class="meta">${esc(note(p))}</dd>` : ""}
    </dl>
    <h3>Flight history</h3>${flights}`;
}

// ---------- markets
function marketCompanies() {
  if (ui.showAllMarkets) return null;
  if (ui.selected) {
    const p = state.planes.find((x) => x.tail === ui.selected);
    return p ? [p.company] : null;
  }
  const live = [...new Set(state.planes.filter((p) => p.broadcasting).map((p) => p.company))];
  return live.length ? live : null;
}

function drawMarkets() {
  const cos = marketCompanies();
  const q = ui.mktSearch.toLowerCase();
  const rows = state.markets.markets.filter((m) =>
    (!cos || m.companies.some((c) => cos.includes(c))) &&
    (ui.source === "All" || m.source === ui.source) &&
    (!q || (m.question + " " + m.event).toLowerCase().includes(q)));
  const sel = ui.selected && state.planes.find((x) => x.tail === ui.selected);
  $("mkt-title").textContent = ui.showAllMarkets || !cos ? "Prediction markets · all tracked companies"
    : sel ? `Prediction markets · ${sel.company}` : "Prediction markets · companies with jets broadcasting now";
  $("mkt-clear").hidden = !cos;
  const k = state.status.kalshi;
  $("mkt-meta").textContent = `${rows.length} markets · updated ${ago(state.markets.ts)}` +
    (k.status !== "ready" ? " · Kalshi index building (about 2 min on first run)" : "") +
    (!cos ? "" : sel ? " · click Show all to see every company" : ` · ${cos.length} companies`);
  $("src-chips").innerHTML = ["All", "Polymarket", "Kalshi"].map((s) => `<span class="chip ${ui.source === s ? "on" : ""}" data-s="${s}">${s}</span>`).join("");
  for (const el of $("src-chips").querySelectorAll(".chip")) el.onclick = () => { ui.source = el.dataset.s; drawMarkets(); };
  $("markets").innerHTML = rows.slice(0, 300).map((m) => `<tr>
      <td><span class="src ${m.source}">${m.source}</span></td>
      <td><a href="${esc(m.url)}" target="_blank" rel="noopener">${esc(m.question)}</a>
        ${m.event && m.event !== m.question ? `<div class="ev-title">${esc(m.event)}</div>` : ""}</td>
      <td class="num">${pct(m.yes)}<div class="bar"><i style="width:${m.yes == null ? 0 : Math.round(m.yes * 100)}%"></i></div></td>
      <td class="num">${vol(m.volume, m.volume_unit)}</td>
      <td>${m.end ? new Date(m.end).toLocaleDateString([], { month: "short", day: "numeric", year: "2-digit" }) : "–"}</td></tr>`).join("")
    || `<tr><td colspan="5" class="empty">${state.markets.ts ? (sel ? `No open Polymarket or Kalshi markets mention ${esc(sel.company)}.` : "No markets match.") : "Loading markets…"}</td></tr>`;
}

// ---------- signals + activity
const mktLi = (m) => `<li><span class="src ${m.source}">${m.source}</span> <a href="${esc(m.url)}" target="_blank" rel="noopener">${esc(m.question)}</a> · <b>${pct(m.yes)}</b></li>`;
function drawSignals() {
  const sigs = state.signals.filter((s) => s.nearby.length);
  $("signals").innerHTML = sigs.length ? sigs.map((s) => {
    const e = s.event;
    const near = s.nearby.map((n) => `<b>${esc(n.company)}</b> (${esc(n.site)}, ${n.km} km)`).join(", ");
    return `<div class="card signal"><div class="headline">${esc(e.tail)} · ${esc(e.company)} ${e.probable ? "probably " : ""}landed at ${aptFull(e.airport)}</div>
      <div class="meta">${clock(e.ts)} · near ${near}</div>
      ${s.joint_markets.length ? `<div class="tag" style="margin-top:6px">Markets mentioning both</div><ul>${s.joint_markets.map(mktLi).join("")}</ul>` : ""}
      ${s.related_markets.length ? `<div class="tag" style="margin-top:6px">Related markets</div><ul>${s.related_markets.slice(0, 5).map(mktLi).join("")}</ul>` : ""}</div>`;
  }).join("") : `<div class="empty">No signals yet. One appears when a tracked jet lands within 60 km of another tracked company's HQ,
    for example a Walmart jet landing near JPMorgan in New York. Markets that mention both companies are listed first.</div>`;

  $("events").innerHTML = state.events.length ? state.events.slice(0, 150).map((e) => `<div class="ev" data-tail="${esc(e.tail)}"><span class="t">${clock(e.ts)}</span>
      <span>${e.type === "takeoff" ? "🛫" : "🛬"} <b>${esc(e.tail)}</b> ${esc(e.company)} ${e.type === "takeoff" ? "departed" : e.probable ? "probably landed at" : "landed at"} ${apt(e.airport)}</span></div>`).join("")
    : `<div class="empty">No takeoffs or landings yet. They're recorded from when the server starts and kept across restarts.</div>`;
  for (const el of $("events").querySelectorAll(".ev")) el.onclick = () => select(el.dataset.tail, true);
}

// ---------- status
function drawStatus() {
  const s = state.status;
  const adsbOk = s.adsb_last_poll && now() - s.adsb_last_poll < s.poll_secs * 4 && !Object.keys(s.adsb_errors).length;
  const err = Object.keys(s.market_errors);
  $("status").innerHTML = [
    `<span class="pill ${adsbOk ? "ok" : "warn"}">adsb.lol · ${s.adsb_last_poll ? "polled " + ago(s.adsb_last_poll) : "starting"}</span>`,
    `<span class="pill ${err.includes("polymarket") ? "warn" : "ok"}">Polymarket</span>`,
    `<span class="pill ${s.kalshi.status === "ready" && !err.includes("kalshi") ? "ok" : "warn"}">Kalshi · ${s.kalshi.status === "ready" ? s.kalshi.events_indexed.toLocaleString() + " events" : "indexing"}</span>`,
  ].join("");
}

function drawAll() {
  drawStatus(); drawPlanes(); drawPlaneList(); drawDetail(); drawMarkets(); drawSignals(); drawSelectedTrail();
}

async function refresh() {
  try {
    const r = await fetch("api/state.json", { cache: "no-store" });
    const first = !state;
    state = await r.json();
    if (first) drawSites();
    drawAll();
    if (ui.selected) {  // keep the selected plane's history fresh
      const r2 = await fetch(planeUrl(ui.selected), { cache: "no-store" });
      detailCache = { tail: ui.selected, data: await r2.json() };
      drawDetail(); drawSelectedTrail();
    }
  } catch (e) {
    $("status").innerHTML = `<span class="pill warn">server unreachable</span>`;
  }
}

$("plane-search").addEventListener("input", (e) => { ui.search = e.target.value; if (state) drawPlaneList(); });
$("mkt-search").addEventListener("input", (e) => { ui.mktSearch = e.target.value; if (state) drawMarkets(); });
$("mkt-clear").onclick = () => { ui.showAllMarkets = true; drawMarkets(); };
refresh();
setInterval(refresh, REFRESH_MS);
