/* Dashboard, part 1: the map, the route view and the bus view.  (part 2 = dashboard2.js: fleet, stop board, history, API check) */
"use strict";

/* ------------------------------------------------------------------ state */
const S = {
  route: null,        // {base, data, lines: {route_id: [[lat,lon],...]}}
  bus: null,          // the last /api/bus answer
  view: "route",      // what the Buses tab shows: "route" or "bus"
  selected: "",       // number plate drawn in amber
  refreshS: 30,
  checking: null,     // {done, total, stop} while the "Check" button runs
  auto: { on: true, gap: 20, next: 0, running: false, note: "" },   // automatic check of buses without a trip
  svc: {},            // number plate prefix -> "ac" | "non", learned from the route answers (for the colour of buses that have no trip)
  info: new Map(),    // plate -> {born: ms when the GPS fix was made, note}, read by the hover text
  stopRings: new Map(),
};

const cssv = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

/* On a phone the bottom sheet hides the lower part of the map. Fitting and centring use only the part that shows
   (on a wide screen covered() is 0 and these do what map.fitBounds / map.setView do). */
const covered = () => (typeof Sheet !== "undefined" ? Sheet.covered() : 0);
function fitTo(points, { pad = 30, maxZoom = 15 } = {}) {
  map.fitBounds(points, { paddingTopLeft: [pad, pad], paddingBottomRight: [pad, pad + covered()], maxZoom });
}
function centerOn(lat, lon, zoom) {
  const c = covered();
  if (!c) { map.setView([lat, lon], zoom); return; }
  const pt = map.project([lat, lon], zoom).add([0, c / 2]);      // the visible map is the upper part: put the spot in the middle of it
  map.setView(map.unproject(pt, zoom), zoom);
}
const sheetHalf = () => { if (typeof Sheet !== "undefined") Sheet.ensureHalf(); };

/* ------------------------------------------------------------------ map */
const map = L.map("map", { zoomControl: true, preferCanvas: false }).setView([23.03, 72.58], 12);
// OpenStreetMap refuses tile requests that carry no Referer (its usage policy). The pages are sent with
// "Referrer-Policy: same-origin", which hides it from other sites, so the tile images ask for the browser's
// normal policy: only the site's address (not the page or the query) goes to OSM.
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19, attribution: "&copy; OpenStreetMap contributors", referrerPolicy: "strict-origin-when-cross-origin",
}).addTo(map);
const layers = {
  rings: L.layerGroup().addTo(map),   // every stop, only when zoomed in
  lines: L.layerGroup().addTo(map),   // the two route lines
  route: L.layerGroup().addTo(map),   // stops of the open route
  fleet: L.layerGroup().addTo(map),   // Fleet tab dots
  trail: L.layerGroup().addTo(map),   // a bus's saved trail
  buses: L.layerGroup().addTo(map),   // buses of the open route
  sel: L.layerGroup().addTo(map),     // the chosen bus
  pin: L.layerGroup().addTo(map),     // the chosen stop
};
let routeStopMarkers = [];

/* phone layout: zoom buttons at the right, the map credit at the top left (the sheet covers the bottom), bubbles shrink to the number when zoomed out */
const COMPACT_ZOOM = 14;
const ATTR_PREFIX = map.attributionControl.options.prefix;
function setCompact() { map.getContainer().classList.toggle("zc", isPhone() && map.getZoom() < COMPACT_ZOOM); }
function phoneMap() {
  const ph = isPhone();
  map.zoomControl.setPosition(ph ? "topright" : "topleft");
  map.attributionControl.setPosition(ph ? "topleft" : "bottomright");
  map.attributionControl.setPrefix(ph ? "" : ATTR_PREFIX);
  setCompact();
  setTimeout(() => map.invalidateSize(), 60);
}
phoneMap();
map.on("zoomend", setCompact);
window.addEventListener("amts-layout", () => { phoneMap(); drawRoute(); if (typeof redrawFleet === "function") redrawFleet(); updateLegend(); });

/* ----- markers that glide to their new place instead of jumping ----- */
const GLIDE_MS = 1500;
function glide(entry, lat, lon) {
  const m = entry.m, from = m.getLatLng();
  if (Math.abs(from.lat - lat) < 1e-7 && Math.abs(from.lng - lon) < 1e-7) return;
  if (entry.raf) cancelAnimationFrame(entry.raf);
  if (document.hidden || map.distance(from, [lat, lon]) > 4000) { m.setLatLng([lat, lon]); return; }   // a far jump is a new fix, not a drive
  const t0 = performance.now(), a = [from.lat, from.lng];
  const step = (t) => {
    const k = Math.min(1, (t - t0) / GLIDE_MS), e = k < 0.5 ? 2 * k * k : 1 - Math.pow(-2 * k + 2, 2) / 2;
    m.setLatLng([a[0] + (lat - a[0]) * e, a[1] + (lon - a[1]) * e]);
    entry.raf = k < 1 ? requestAnimationFrame(step) : 0;
  };
  entry.raf = requestAnimationFrame(step);
}

class MarkerSet {
  constructor(layer) { this.layer = layer; this.items = new Map(); }
  /* list: [{id, lat, lon, sig, make(), update(marker)}] -> new ones appear, old ones glide, missing ones go */
  sync(list) {
    const keep = new Set();
    for (const it of list) {
      keep.add(it.id);
      const cur = this.items.get(it.id);
      if (!cur) { const m = it.make().addTo(this.layer); this.items.set(it.id, { m, sig: it.sig, raf: 0 }); continue; }
      if (cur.sig !== it.sig) { it.update(cur.m); cur.sig = it.sig; }
      glide(cur, it.lat, it.lon);
    }
    for (const [id, cur] of this.items) if (!keep.has(id)) { if (cur.raf) cancelAnimationFrame(cur.raf); this.layer.removeLayer(cur.m); this.items.delete(id); }
  }
  clear() { for (const cur of this.items.values()) if (cur.raf) cancelAnimationFrame(cur.raf); this.layer.clearLayers(); this.items.clear(); }
}
const busSet = new MarkerSet(layers.buses);
const selSet = new MarkerSet(layers.sel);

/* ----- what kind of bubble a bus gets ----- */
const prefixOf = (r) => String(r || "").split("-")[0].toUpperCase();
function learnService(regno, svc) {
  const t = String(svc || "");
  if (!t) return;
  S.svc[prefixOf(regno)] = /non/i.test(t) ? "non" : /ac/i.test(t) ? "ac" : S.svc[prefixOf(regno)];
}
function serviceKind(regno, svc) { learnService(regno, svc); return S.svc[prefixOf(regno)] || ""; }

/* blue = AC bus, dark = non-AC bus, violet = a bus that has no trip (assumed or only seen here before) */
function plateHtml(label) {       // "ABAC-66" -> prefix and number, so a zoomed-out phone map can show only the number
  const t = String(label), i = t.lastIndexOf("-");
  return i > 0 ? `<span class="pl"><span class="pfx">${esc(t.slice(0, i + 1))}</span><span class="pn">${esc(t.slice(i + 1))}</span></span>` : esc(t);
}
function busIcon(label, { dir = null, kind = "", sel = false, notrip = false, old = false, away = false, heading = null, mark = "" } = {}) {
  const arrow = heading !== null && heading !== undefined && !mark ? `<span class="arr" style="transform:rotate(${Math.round(heading)}deg)">\u25B2</span>` : mark ? `<span class="arr">${mark}</span>` : "";
  const dot = dir !== null ? `<i class="dd dd${dir}"></i>` : "";
  const cls = `busmark ${notrip ? "k-notrip" : kind ? "k-" + kind : "k-unk"}${sel ? " sel" : ""}${old ? " old" : ""}${away ? " away" : ""}`;
  return L.divIcon({ className: cls, html: `<span class="bm">${dot}${arrow}${plateHtml(label)}</span>`, iconSize: [0, 0] });
}

function hoverText(regno) {
  const i = S.info.get(regno);
  return () => `<b>${esc(regno)}</b>${i && i.born ? `<br>GPS ${esc(fmtAge((Date.now() - i.born) / 1000))} ago` : ""}${i && i.note ? `<br>${esc(i.note)}` : ""}`;
}

function dirColor(i) { return cssv(i === 0 ? "--dirA" : "--dirB"); }

/* A click on a stop opens its arrival board (a slow request to AMC). With a finger that is too easy to do by accident,
   so on a phone the tap first shows the stop's name with a button. */
function stopTap(stop) {
  if (!isPhone()) { showStopBoardFor(stop); return; }
  for (const g of [layers.route, layers.rings]) g.eachLayer((l) => l.closeTooltip && l.closeTooltip());      // the popup already carries the name
  const box = h("div", {}, h("div", { class: "pn-name" }, stop.name),
    h("button", { class: "btn sm primary", type: "button", onclick: () => { map.closePopup(); showStopBoardFor(stop); } }, "Arrival board"));
  L.popup({ closeButton: false, offset: [0, -4], autoPanPaddingBottomRight: [10, 10 + covered()] }).setLatLng([stop.lat, stop.lon]).setContent(box).openOn(map);
}

function clearRoute() { layers.route.clearLayers(); layers.lines.clearLayers(); busSet.clear(); routeStopMarkers = []; updateLegend(); }

function updateStopLabels() {
  const big = map.getZoom() >= 16;
  for (const { m, name, label } of routeStopMarkers) {
    m.unbindTooltip();
    m.bindTooltip(esc(name), { permanent: big && label, direction: "right", offset: [6, 0], className: big && label ? "stoplbl" : "" });
  }
}

/* the two directions run on the same road: each line is moved a few pixels to the left of its own travel direction
   (buses drive on the left), so both stay visible at the same thickness */
function offsetLine(latlngs, px) {
  const z = map.getZoom();
  const P = latlngs.map((p) => map.project(L.latLng(p[0], p[1]), z));
  const out = [];
  let last = null;
  for (let i = 0; i < P.length; i++) {
    const a = P[Math.max(0, i - 1)], b = P[Math.min(P.length - 1, i + 1)];
    let vx = b.x - a.x, vy = b.y - a.y;
    const len = Math.hypot(vx, vy);
    if (len < 1e-6) continue;
    vx /= len; vy /= len;
    const q = L.point(P[i].x + vy * px, P[i].y - vx * px);   // "left of travel" on a screen where y points down
    if (last && Math.hypot(q.x - last.x, q.y - last.y) < 1.2) continue;
    last = q;
    out.push(map.unproject(q, z));
  }
  return out;
}

function drawLines() {
  layers.lines.clearLayers();
  const R = S.route;
  if (!R) return;
  const off = map.getZoom() >= 13 ? 3.4 : 1.8;
  const made = [];
  R.data.directions.forEach((d, i) => {
    const color = dirColor(i), line = R.lines[d.route_id];
    if (line && line.length > 1) {
      const pts = offsetLine(line, off);
      const casing = L.polyline(pts, { color: cssv("--casing"), weight: 7, opacity: 0.85, interactive: false }).addTo(layers.lines);
      const main = L.polyline(pts, { color, weight: 4, opacity: 0.95, interactive: false }).addTo(layers.lines);
      made.push(casing, main);
    } else {
      // no usable route line for this direction: a thin dotted line through its stops, so there is still something to see
      const stopPts = d.stops.filter((s) => s.lat != null && s.lon != null).map((s) => [s.lat, s.lon]);
      if (stopPts.length > 1) made.push(L.polyline(stopPts, { color, weight: 3, opacity: 0.8, dashArray: "2 7", interactive: false }).addTo(layers.lines));
    }
  });
  for (let k = made.length - 1; k >= 0; k--) made[k].bringToBack();
}

/* Draw the open route: lines, stops, buses. */
function drawRoute(opts = {}) {
  const R = S.route;
  layers.route.clearLayers(); routeStopMarkers = [];
  if (!R) { layers.lines.clearLayers(); busSet.clear(); updateLegend(); return; }
  const bounds = [];
  R.data.directions.forEach((d, i) => {
    const color = dirColor(i);
    const line = R.lines[d.route_id];
    const stopPts = d.stops.filter((s) => s.lat != null && s.lon != null).map((s) => [s.lat, s.lon]);
    bounds.push(...(line && line.length > 1 ? line : stopPts));
    d.stops.forEach((s, k) => {
      if (s.lat == null || s.lon == null) return;
      const end = k === 0 || k === d.stops.length - 1;
      const m = L.circleMarker([s.lat, s.lon], {
        radius: isPhone() ? (end ? 7.5 : 5) : (end ? 6 : 3.5), color: color, weight: 2, fillColor: end ? color : cssv("--surface"), fillOpacity: 1,
      }).addTo(layers.route);
      m.on("click", () => stopTap({ name: s.name, lat: s.lat, lon: s.lon }));
      routeStopMarkers.push({ m, name: `${s.name}${s.km != null ? "  \u00B7 " + s.km + " km" : ""}`, label: i === 0 || end });
    });
  });
  updateStopLabels();
  drawLines();
  drawBuses();
  updateLegend();
  if (opts.fit && bounds.length) fitTo(bounds, { pad: 30, maxZoom: 15 });
}

function drawBuses() {
  const R = S.route;
  if (!R) { busSet.clear(); return; }
  const pinned = S.view === "bus" && S.bus && S.bus.spot ? S.bus.regno : "";
  const list = [];
  const add = (regno, lat, lon, ageS, o, note) => {
    if (lat == null || lon == null || regno === pinned) return;
    S.info.set(regno, { born: ageS == null ? 0 : Date.now() - ageS * 1000, note });
    const sig = [o.kind, o.dir, o.sel, o.notrip, o.old, o.away, o.mark, o.heading == null ? "" : Math.round(o.heading / 10)].join("|");
    list.push({
      id: regno, lat, lon, sig,
      make: () => L.marker([lat, lon], { icon: busIcon(regno, o), zIndexOffset: o.sel ? 1000 : 0 }).on("click", () => openBus(regno)).bindTooltip(hoverText(regno), { direction: "top", offset: [0, -12] }),
      update: (m) => m.setIcon(busIcon(regno, o)),
    });
  };
  R.data.directions.forEach((d, di) => {
    for (const b of d.buses) {
      add(b.regno, b.lat, b.lon, b.age_s, {
        dir: di, kind: b.assumed ? "" : serviceKind(b.regno, b.service), notrip: !!b.assumed, mark: b.assumed ? "\u2248" : "", sel: b.regno === S.selected,
        old: (b.age_s ?? 0) > 600, heading: b.heading, away: !!(b.progress && !b.progress.on_route),
      }, b.assumed ? "assumed on this route (no trip at AMC)" : "");
    }
  });
  for (const m of R.data.missing) {
    // m.spot is the NEWEST position we have (a check, a bus page, the collector's file) with its age counted now;
    // a check's own gps_age_s is the age at the time of the check, so it is not used for the bubble
    const sp = m.spot || (m.checked && m.checked.lat != null ? { lat: m.checked.lat, lon: m.checked.lon, age_s: m.checked.gps_age_s } : null);
    if (!sp) continue;
    add(m.regno, sp.lat, sp.lon, sp.age_s, { notrip: true, mark: "?", sel: m.regno === S.selected, old: (sp.age_s ?? 0) > 600 }, "seen on this route before, no trip now");
  }
  busSet.sync(list);
}

function updateLegend() {
  drawLegend();
  const lb = $("#legbtn");
  if (lb) { lb.hidden = $("#legend").hidden; if (lb.hidden) $("main").classList.remove("lg-open"); }
}
function drawLegend() {
  const lg = $("#legend");
  const fleetTab = typeof activeTab !== "undefined" && activeTab === "fleet";
  const dot = (c) => `<i style="display:inline-block;width:11px;height:11px;border-radius:50%;background:${c};vertical-align:middle;margin-right:4px"></i>`;
  if (fleetTab) {
    lg.hidden = false;
    lg.innerHTML = `${dot(cssv("--ac"))}AC bus on a trip &nbsp; ${dot(cssv("--nonac"))}non-AC on a trip &nbsp; ${dot(cssv("--unk"))}on a trip, service not known<br>${dot(cssv("--notrip"))}no trip (parked, between trips, or not on a route) &nbsp; faded = GPS older than 10 min`;
    return;
  }
  const R = S.route;
  if (!R || !R.data.directions.length) { lg.hidden = true; return; }
  lg.hidden = false;
  const sw = (c) => `<i style="display:inline-block;width:18px;height:4px;border-radius:2px;background:${c};vertical-align:middle;margin-right:4px"></i>`;
  const dd = R.data.directions;
  lg.innerHTML = `${sw(cssv("--dirA"))}${esc(dd[0].to || "direction 1")}` + (dd[1] ? ` &nbsp; ${sw(cssv("--dirB"))}${esc(dd[1].to || "direction 2")}` : "") +
    `<br>${dot(cssv("--ac"))}AC bus &nbsp; ${dot(cssv("--nonac"))}non-AC &nbsp; ${dot(cssv("--notrip"))}no trip: \u2248 assumed on this route, ? seen here before` +
    (dd.some((d) => !d.leg.ok) ? `<br>dotted line = AMC gave no usable line for that direction, drawn through its stops` : "");
}

window.onThemeChange = () => { drawRoute(); if (typeof redrawFleet === "function") redrawFleet(); updateLegend(); };
map.on("zoomend", () => { updateStopLabels(); drawLines(); });

/* every stop of the city, but only when zoomed in close */
let ringTimer = null;
function loadRings() {
  clearTimeout(ringTimer);
  ringTimer = setTimeout(async () => {
    if (map.getZoom() < 15) { layers.rings.clearLayers(); S.stopRings.clear(); return; }
    const b = map.getBounds();
    try {
      const rows = await api("/api/stops/in", { params: { south: b.getSouth(), north: b.getNorth(), west: b.getWest(), east: b.getEast() } });
      layers.rings.clearLayers(); S.stopRings.clear();
      for (const s of rows) {
        const m = L.circleMarker([s.lat, s.lon], { radius: isPhone() ? 6.5 : 4, color: cssv("--muted"), weight: 1.5, fillColor: cssv("--surface"), fillOpacity: 1 }).addTo(layers.rings);
        m.bindTooltip(esc(s.name), { direction: "right", offset: [6, 0] });
        m.on("click", () => stopTap(s));
      }
    } catch (e) { /* outside the city window or server busy: just no rings */ }
  }, 350);
}
map.on("moveend", loadRings);

/* ------------------------------------------------------------------ the Buses tab */
const bview = $("#bview");
const busy = (text) => bview.replaceChildren(h("div", { class: "msg" }, text));
const fail = (e) => bview.replaceChildren(h("div", { class: "badbox" }, "Problem: ", e.message));

/* ----- search boxes ----- */
autocomplete($("#rsearch"), {
  find: (q) => api("/api/routes", { params: { q, limit: 12 } }),
  render: (r) => [h("div", {}, r.route), h("div", { class: "ac-sub" }, `${r.from || "?"} \u2192 ${r.to || "?"}${r.variants > 1 ? ` \u00B7 ${r.variants} variants` : ""}`)],
  pick: (r) => { $("#rsearch").value = r.route; openRoute(r.route); },
});
autocomplete($("#vsearch"), {
  find: (q) => api("/api/buses/search", { params: { q, limit: 10 } }),
  render: (r) => [h("div", { class: "mono" }, r.regno), h("div", { class: "ac-sub" }, r.last_route ? `last route ${r.last_route}${r.in_today_file ? " \u00B7 in today's file" : ""}` : (r.in_today_file ? "in today's file" : "no saved route"))],
  pick: (r) => { $("#vsearch").value = r.regno; openBus(r.regno, { fromSearch: true }); },
});

/* ----- route ----- */
async function openRoute(base, { fit = true } = {}) {
  S.view = "route"; S.selected = ""; S.bus = null;
  if (fit) sheetHalf();
  $("#tab-buses").click();
  selSet.clear(); layers.pin.clearLayers(); layers.trail.clearLayers();
  if (!S.route || S.route.base !== base) { S.route = null; clearRoute(); busy(`Asking AMC about route ${base} ...`); }
  try {
    // 1) a quick answer without the route line, 2) the same with progress and the line (the first time it needs extra requests)
    if (!S.route) {
      const quick = await api("/api/route", { params: { route: base, shapes: 0 } });
      S.route = { base, data: quick, lines: {} };
      renderRoute(); drawRoute({ fit });
    }
    await loadRouteFull(base, fit);
  } catch (e) { if (!S.route) fail(e); else toastNote(e.message); }
}

async function loadRouteFull(base, fit, maxAge = 10) {
  const need = !S.route || !S.route.data.directions.every((d) => S.route.lines[d.route_id] || !d.leg.ok);
  const data = await api("/api/route", { params: { route: base, shapes: 1, line: need ? 1 : 0, max_age_s: maxAge } });
  if (S.route && S.route.base !== base) return;
  const lines = S.route ? S.route.lines : {};
  for (const d of data.directions) {
    if (d.line) lines[d.route_id] = d.line;
    for (const b of d.buses) learnService(b.regno, b.service);
  }
  S.route = { base, data, lines };
  if (S.view === "route") renderRoute();
  drawRoute({ fit });
}

let toastTimer = null;
function toastNote(text) {
  let t = $("#toastnote");
  if (!t) { t = h("div", { id: "toastnote", class: "warnbox", style: { position: "sticky", bottom: "8px", margin: "8px 16px" } }); $("#side").appendChild(t); }
  t.textContent = "Problem: " + text; t.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.hidden = true; }, 8000);
}

function nextText(b) {
  const p = b.progress;
  if (!p) return b.service ? b.service : "";
  if (p.state === "at start") return "at the first stop";
  if (p.state === "arrived") return "at the last stop";
  if (p.state === "off route") return `away from the line (${fmtMeters(p.off_m)})`;
  return p.next_stop ? `next: ${p.next_stop}${p.to_next_m != null ? " \u00B7 " + fmtMeters(p.to_next_m) : ""}` : "";
}

function renderRoute() {
  const R = S.route;
  if (!R) return;
  const d = R.data;
  const srcChip = d.source === "collector" ? liveChip(d.age_s, "collector, ", " ago", "chip brand", "This answer came from the collector, so no extra request was sent")
    : liveChip(d.age_s, "asked ", " ago", "chip", "Asked the AMC server");
  const out = [h("div", { class: "head" },
    h("span", { class: "t" }, `Route ${d.route}`), srcChip,
    h("span", { class: "x row" },
      h("button", { class: "btn sm", onclick: () => openRoute(d.route, { fit: false }), "data-tip": "Ask again now" }, "Refresh"),
      h("button", { class: "btn sm", onclick: closeRoute, "data-tip": "Close this route" }, "\u2715")))];
  if (d.empty) out.push(h("div", { class: "infobox" }, "AMC lists no buses and no stops for this route right now (the server answers \"Data not found\"). The route may not be running at this hour."));
  d.directions.forEach((dir, i) => {
    const assumedN = dir.buses.filter((b) => b.assumed).length;
    out.push(h("div", { class: "dirh" }, h("i", { style: { background: dirColor(i) } }), `to ${dir.to || "?"}`,
      h("span", { class: "c" }, `${dir.buses.length} bus${dir.buses.length === 1 ? "" : "es"}${assumedN ? ` (${assumedN} assumed)` : ""} \u00B7 ${dir.stop_count} stops${dir.leg.length_m ? " \u00B7 " + (dir.leg.length_m / 1000).toFixed(1) + " km" : ""}`)));
    if (assumedN) out.push(h("div", { class: "hint phoneonly" }, "\u2248 assumed: AMC gives this bus no trip. Our code worked out from its GPS points that it is moving along this route. It is a guess, not AMC data."));
    if (!dir.leg.ok) out.push(h("div", { class: "hint" }, `No usable line for this direction${dir.leg.note ? ": " + dir.leg.note : ""}. It is drawn dotted through its stops and buses have no progress figure.`));
    if (!dir.buses.length) out.push(h("div", { class: "msg" }, "No bus listed in this direction."));
    for (const b of dir.buses) {
      const p = b.progress;
      out.push(h("div", { class: "brow" + (b.regno === S.selected ? " sel" : ""), onclick: () => openBus(b.regno) },
        h("div", {}, h("span", { class: "v" }, b.regno), " ", b.service ? h("span", { class: "dim" }, b.service) : null,
          b.assumed ? h("span", { class: "chip assumed", "data-tip": `AMC gives this bus no trip. Our code worked out from its GPS points that it is moving along this route towards ${dir.to || "the end"} (${b.assumed_basis || "movement along the line"}). This is an assumption, not AMC data.` }, "assumed") : null,
          b.via_check ? h("span", { class: "chip", "data-tip": `AMC's route list does not show this bus, but asking about this bus says it has a trip now: ${b.trip_route_no || "this route"}${b.short_trip ? ", a short trip to " + b.short_trip + " that runs along this direction" : ""}. This is AMC data, found by a check of this one bus.` }, "via check") : null,
          b.short_trip ? h("span", { class: "dim" }, ` short trip to ${b.short_trip}`) : null),
        h("div", { class: "e" }, p ? `${Math.round(p.pct)} %` : "", " ", ageChip(b.age_s)),
        h("div", { class: "m", style: { gridColumn: "1 / -1" } }, nextText(b) || "no position on the line"),
        p ? h("div", { class: "pbar" + (i ? " b" : "") + (b.assumed ? " assumed" : "") }, h("i", { style: { width: Math.max(2, Math.min(100, p.pct)) + "%" } })) : null));
    }
  });
  out.push(autoBox(d), missingSection(d));
  bview.replaceChildren(...out);
  updateSummary();
}

/* the one line that stays visible when the phone panel is folded down */
function updateSummary() {
  if (typeof Sheet === "undefined" || typeof activeTab === "undefined") return;
  let t = "";
  if (activeTab === "buses") {
    if (S.view === "bus" && S.bus) t = `${S.bus.regno} \u00B7 ${S.bus.trip && S.bus.trip.has_trip ? "on a trip" : "no active trip"}`;
    else if (S.route) {
      const n = S.route.data.directions.reduce((a, d) => a + d.buses.length, 0);
      t = `Route ${S.route.data.route} \u00B7 ${n} bus${n === 1 ? "" : "es"}`;
    } else t = "Choose a route or a bus";
  } else {
    t = { fleet: `Fleet today${typeof F !== "undefined" && F.rows ? " \u00B7 " + F.rows.length + (F.rows.length === 1 ? " bus" : " buses") : ""}`, board: "Stop board", history: "History", check: "API check" }[activeTab] || "";
  }
  Sheet.summary(t);
}

function closeRoute() {
  S.route = null; S.selected = ""; S.centered = ""; S.view = "route"; clearRoute(); selSet.clear(); layers.pin.clearLayers();
  bview.replaceChildren(h("p", { class: "hint" }, "Choose a route or a bus number above. A route shows both directions with every stop and where each bus is along the line."));
  updateSummary();
}

/* ----- buses without a trip: checked automatically, one at a time (the same idea as the explorer) ----- */
function autoBox(d) {
  if (!d.watch || !d.watch.length) return h("span");
  const A = S.auto;
  const box = h("div", { class: "autobox" });
  const gapBox = h("span", { class: "stepper" });
  const on = h("input", { type: "checkbox", checked: A.on, onchange: (e) => { A.on = e.target.checked; A.next = Date.now() + A.gap * 1000; A.note = A.on ? "" : "automatic check is off"; setAutoNote(); } });
  box.append(h("label", { class: "chk", "data-tip": "Asks AMC about ONE bus that is on this route's list of known buses but not in the live list, every few seconds. A bus found moving along the line moves up into the direction list, marked assumed." }, on, "check the other buses automatically"), " ", gapBox, h("div", { id: "autonote", class: "hint", style: { margin: "4px 0 0" } }, A.note));
  stepper(gapBox, { value: A.gap, min: 10, max: 120, step: 5, fmt: (v) => `every ${v} s`, onChange: (v) => { A.gap = v; A.next = Date.now() + v * 1000; } });
  return box;
}
function setAutoNote() { const n = $("#autonote"); if (n) n.textContent = S.auto.note; }

function pickDue(d) {
  const now = Date.now();
  let best = null;
  for (const w of d.watch) {
    const t = w.checked_at ? Date.parse(w.checked_at) : 0;
    if (t && now - t < (w.assumed ? 60000 : 120000)) continue;   // checked lately: assumed buses are looked at again after 1 min, the others after 2 min
    const score = (w.assumed ? 0 : 1e15) + t;                     // assumed buses first, then whoever was checked longest ago
    if (!best || score < best.score) best = { w, score };
  }
  return best && best.w;
}

async function runCheck(route, regno) {
  const r = await api("/api/route/check", { method: "POST", params: { route, regno } });
  await loadRouteFull(route, false, 300);   // the route answer is kept for a while: this only re-sorts, it asks nobody
  return r;
}

setInterval(async () => {
  const A = S.auto;
  if (!A.on || A.running || document.hidden || S.checking || apiBusy() || Date.now() < A.next) return;
  if (S.view !== "route" || !S.route || !$("#pane-buses").classList.contains("active")) return;
  const base = S.route.base, w = pickDue(S.route.data);
  if (!w) { A.next = Date.now() + 3000; return; }
  A.running = true; A.note = `checking ${w.regno} ...`; setAutoNote();
  try {
    const r = await runCheck(base, w.regno);
    A.note = r.error ? `${w.regno}: ${r.error}` : `checked ${w.regno}: ${r.assessment ? r.assessment.state : r.has_trip ? "has a trip" : "no trip"}`;
  } catch (e) { A.note = `check of ${w.regno} failed: ${e.message}`; }
  finally { A.running = false; A.next = Date.now() + A.gap * 1000; setAutoNote(); }
}, 1000);

/* ----- buses seen on this route before, not listed now ----- */
function missingSection(d) {
  const box = h("div", { id: "missing" });
  const total = d.missing_total;
  if (!total) return box;
  const shown = d.missing;
  box.appendChild(h("div", { class: "sec" }, "Seen on this route before, not listed now", h("span", { class: "n" }, String(total))));
  box.appendChild(h("p", { class: "hint", style: { marginTop: 0 } }, "These buses were on this route earlier (saved in the registry) and have no trip now. A bus found moving along the line moves up into its direction list. These stay here: buses moving away from the line, parked buses, and buses waiting at a route end for their next trip."));
  const ck = S.checking;
  const checkable = d.watch.filter((w) => !w.checked_at);
  box.appendChild(h("div", { class: "row", style: { margin: "6px 0 8px" } },
    ck ? h("button", { class: "btn sm", onclick: () => { ck.stop = true; } }, `Stop checking (${ck.done}/${ck.total})`)
      : h("button", { class: "btn primary sm", disabled: !checkable.length, onclick: () => checkAll(d.route), "data-tip": "Asks AMC about the buses never checked yet, one at a time, at least 2 s apart" }, `Check ${checkable.length} now`),
    total > shown.length ? h("span", { class: "dim" }, `showing the newest ${shown.length}`) : null));
  for (const m of shown) box.appendChild(missingRow(d.route, m));
  return box;
}

function missingRow(route, m) {
  const lines = [];
  const c = m.checked;
  if (c) {
    if (c.error) lines.push(h("span", { class: "chip bad" }, "check failed"), ` ${c.error}`);
    else if (c.assessment) {
      lines.push(h("span", { class: "state " + c.assessment.state.replace(/\s+/g, "-") }, c.assessment.state), ` ${c.assessment.text}`);
      if (c.assessment.state !== "on trip" && c.assessment.state !== "no gps") lines.push(h("div", { class: "dim" }, "our guess from GPS, not AMC data"));   // "has a trip" is AMC's own statement
    }
    else lines.push(h("span", { class: "state " + (c.has_trip ? "has-trip" : "") }, c.has_trip ? "has a trip now" : "no trip"), ` ${c.note || ""}`);
  } else if (m.assumed) {
    lines.push(h("span", { class: "dim" }, `our guess: ${m.assumed.state}${m.assumed.pct != null ? ", " + Math.round(m.assumed.pct) + " %" : ""} to ${m.assumed.to || "?"}`));
  } else if (m.last_trip) {
    lines.push(h("span", { class: "dim" }, `last trip on ${m.last_trip.route} to ${m.last_trip.to || "?"}, ${fmtStamp(m.last_trip.gps_time)}`));
  } else lines.push(h("span", { class: "dim" }, `seen ${m.times_seen}\u00D7, last ${fmtStamp(m.last_seen)}`));
  const spot = m.spot;
  return h("div", { class: "brow" + (m.regno === S.selected ? " sel" : ""), onclick: () => openBus(m.regno) },
    h("div", {}, h("span", { class: "v" }, m.regno)),
    h("div", { class: "e" }, spot && spot.age_s != null ? ageChip(spot.age_s) : h("span", { class: "chip" }, "no position")),
    h("div", { class: "m", style: { gridColumn: "1 / -1" } }, lines));
}

async function checkAll(route) {
  const d = S.route && S.route.data;
  if (!d || d.route !== route) return;
  const todo = d.watch.filter((w) => !w.checked_at);
  S.checking = { done: 0, total: todo.length, stop: false };
  renderRoute();
  for (const w of todo) {
    if (S.checking.stop || !S.route || S.route.base !== route) break;
    try { await runCheck(route, w.regno); } catch (e) { S.auto.note = `check of ${w.regno} failed: ${e.message}`; }
    S.checking.done += 1;
    if (S.view === "route") renderRoute();
  }
  S.checking = null;
  if (S.view === "route") renderRoute();
}

/* ----- one bus ----- */
async function openBus(regno, { fromSearch = false, quiet = false } = {}) {
  S.view = "bus"; S.selected = regno;
  if (!quiet) sheetHalf();
  $("#tab-buses").click();
  if (!quiet) busy(`Asking AMC about ${regno} ...`);
  let bus;
  try { bus = await api("/api/bus", { params: { regno, ask: 1 } }); } catch (e) { fail(e); return; }
  if (S.selected !== bus.regno && S.selected !== regno) return;
  const first = S.centered !== bus.regno;
  S.bus = bus; S.selected = bus.regno; S.centered = bus.regno;
  renderBus();
  drawPin(first);
  // draw the route of this bus behind it (its own route, or the one it was last seen on)
  const base = bus.route && bus.route.route;
  if (base) {
    const same = S.route && S.route.base === base;
    try {
      if (!same) { S.route = null; clearRoute(); }
      await loadRouteFull(base, false);
      if (S.view === "bus") { renderBus(); drawBuses(); }
    } catch (e) { /* the bus page still works without the line */ }
  } else { S.route = null; clearRoute(); }
  drawPin(false);
}

function drawPin(center) {
  const b = S.bus;
  if (!b || !b.spot) { selSet.clear(); return; }
  const sp = b.spot, hasTrip = !!(b.trip && b.trip.has_trip);
  S.info.set(b.regno, { born: sp.age_s == null ? 0 : Date.now() - sp.age_s * 1000, note: sp.source });
  const o = { sel: true, notrip: !hasTrip, kind: serviceKind(b.regno, b.trip && b.trip.service), heading: b.trip && b.trip.heading, old: (sp.age_s ?? 0) > 600 };
  selSet.sync([{
    id: b.regno, lat: sp.lat, lon: sp.lon, sig: [o.notrip, o.kind, o.old, o.heading == null ? "" : Math.round(o.heading / 10)].join("|"),
    make: () => L.marker([sp.lat, sp.lon], { icon: busIcon(b.regno, o), zIndexOffset: 2000 }).bindTooltip(hoverText(b.regno), { direction: "top", offset: [0, -12] }),
    update: (m) => m.setIcon(busIcon(b.regno, o)),
  }]);
  if (center) centerOn(sp.lat, sp.lon, Math.max(map.getZoom(), 15));
}

function kv(rows) {
  const dl = h("dl", { class: "kv" });
  for (const [k, v] of rows) if (v !== null && v !== undefined && v !== "") dl.append(h("dt", {}, k), h("dd", {}, v));
  return dl;
}

function renderBus() {
  const b = S.bus;
  if (!b) return;
  const t = b.trip, saved = b.saved;
  const out = [h("div", { class: "head" },
    h("span", { class: "t mono" }, b.regno),
    t ? h("span", { class: "chip " + (t.has_trip ? "ok" : "warn") }, t.has_trip ? "has a trip" : "no active trip") : null,
    h("span", { class: "x row" },
      S.route ? h("button", { class: "btn sm", onclick: () => { S.view = "route"; S.selected = ""; S.centered = ""; selSet.clear(); renderRoute(); drawRoute(); }, "data-tip": "Back to the route list" }, `\u2190 ${S.route.base}`) : null,
      h("button", { class: "btn sm", onclick: () => openBus(b.regno, { quiet: true }), "data-tip": "Ask again now" }, "Refresh"),
      h("button", { class: "btn sm", onclick: () => { S.selected = ""; S.bus = null; S.centered = ""; selSet.clear(); if (S.route) { S.view = "route"; renderRoute(); drawRoute(); } else closeRoute(); }, "data-tip": "Close" }, "\u2715")))];
  if (b.problem) out.push(h("div", { class: "badbox" }, "Problem asking AMC: ", b.problem));

  if (t) {
    if (t.has_trip) {
      out.push(kv([
        ["Route", `${t.route_no}${t.route_name ? " \u00B7 AMC names this trip: " + t.route_name : ""}`],
        ["Trip ends at", t.stops.length ? t.stops[t.stops.length - 1].name : ""],
        ["Status", t.status], ["Service", t.service],
        ["GPS updated", t.updated ? h("span", {}, fmtClock(t.updated), " ", ageChip(t.age_s)) : ""],
        ["Where", t.location], ["Last stop", t.prev_stop], ["Next stop", t.next_stop],
      ]));
      if (t.stale) out.push(h("div", { class: "warnbox" }, "The GPS of this bus is old: it may not be sending positions."));
      if (t.stops.length) {
        const rows = t.stops.map((s) => h("tr", {}, h("td", {}, s.name), h("td", { class: "num" }, s.scheduled || ""), h("td", { class: "num" }, s.eta || ""), h("td", { class: "num" }, s.actual || "")));
        out.push(h("div", { class: "sec" }, "Stops of this trip", h("span", { class: "n" }, String(t.stops.length))),
          h("table", { class: "t" }, h("tr", {}, h("th", {}, "Stop"), h("th", {}, "Scheduled"), h("th", {}, "ETA"), h("th", {}, "Actual")), rows));
      }
    } else {
      out.push(h("div", { class: "infobox" }, "AMC has no active trip for this bus right now. It can still send GPS positions; that is the position shown on the map."));
      out.push(kv([["GPS updated", t.updated ? h("span", {}, fmtClock(t.updated), " ", ageChip(t.age_s)) : ""], ["Where", t.location]]));
    }
  }
  if (b.spot) {
    out.push(h("div", { class: "sec" }, "Position on the map"));
    out.push(kv([
      ["Lat, lon", `${b.spot.lat.toFixed(5)}, ${b.spot.lon.toFixed(5)}`],
      ["From", b.spot.source], ["Age", b.spot.age_s != null ? `${fmtAge(b.spot.age_s)} (${fmtStamp(b.spot.when)})` : ""],
    ]));
  } else out.push(h("div", { class: "msg" }, "No position known for this bus, now or saved."));

  if (b.route) {
    const r = b.route;
    out.push(h("div", { class: "sec" }, `Route ${r.route}`));
    out.push(h("p", { class: "hint", style: { marginTop: 0 } }, `Shown because of ${r.why}.`));
    if (r.along) {
      out.push(kv([
        ["Direction", r.direction_to ? `to ${r.direction_to}` : ""],
        ["Direction from", r.direction_basis || ""],
        ["Along the line", `${Math.round(r.along.pct)} %  (${r.along.state})`],
        ["Next stop", r.along.next_stop ? `${r.along.next_stop}${r.along.to_next_m != null ? " \u00B7 " + fmtMeters(r.along.to_next_m) : ""}` : ""],
        ["From the line", r.along.on_route ? "on the line" : `${fmtMeters(r.along.off_m)} away`],
      ]));
    }
    if (r.note) out.push(h("div", { class: "hint" }, r.note));
  }
  if (b.assessment) {
    const a = b.assessment;
    out.push(h("div", { class: "warnbox" }, h("b", {}, `Our guess: ${a.state}. `), a.text, a.detail ? h("div", {}, a.detail) : null, h("div", { class: "dim" }, a.note)));
  }
  out.push(savedBlock(b.regno, saved));
  bview.replaceChildren(...out);
  updateSummary();
}

function savedBlock(regno, s) {
  const box = h("div", {}, h("div", { class: "sec" }, "Saved about this bus"));
  box.appendChild(h("p", { class: "hint", style: { marginTop: 0 } }, "Read from files and the registry on this computer. Nothing here was asked from AMC just now."));
  const rows = [];
  if (s.last_trip) rows.push(["Last trip", `${s.last_trip.route} to ${s.last_trip.to || "?"}, ${fmtStamp(s.last_trip.gps_time)}`]);
  if (s.our_guess) rows.push(["Our guess", `${s.our_guess.state} on ${s.our_guess.route} to ${s.our_guess.to || "?"}${s.our_guess.pct != null ? ", " + Math.round(s.our_guess.pct) + " %" : ""} (guess made ${fmtStamp(s.our_guess.made)})`]);
  if (s.today) rows.push(["In today's file", `${s.today.route || s.today.last_route || "no route"}${s.today.has_trip ? "" : " (no trip)"}, ${fmtAge(s.today.age_s)} ago${s.today.flag ? ", flag: " + s.today.flag : ""}`]);
  if (rows.length) box.appendChild(kv(rows));
  if (s.seen_on.length) {
    box.appendChild(h("table", { class: "t" }, h("tr", {}, h("th", {}, "Seen on route"), h("th", {}, "Last"), h("th", { class: "r" }, "Times")),
      s.seen_on.map((x) => h("tr", { class: "click", onclick: () => openRoute(x.route) }, h("td", {}, x.route), h("td", {}, fmtStamp(x.last_seen)), h("td", { class: "r num" }, String(x.times_seen))))));
  } else if (!rows.length) box.appendChild(h("div", { class: "msg" }, "Nothing saved yet."));
  const day = (S.feedDay || "");
  box.appendChild(h("div", { class: "row", style: { marginTop: "10px" } },
    h("button", { class: "btn sm", disabled: !day, onclick: () => drawTrail(regno, day), "data-tip": "Draw every saved GPS fix of this bus today" }, "Show today's trail on the map")));
  return box;
}

/* a bus's saved fixes of one day, drawn as a path */
async function drawTrail(regno, day) {
  layers.trail.clearLayers();
  try {
    const t = await api("/api/history/trail", { params: { regno, day } });
    if (!t.points.length) { toastNote(`no saved positions of ${regno} on ${day}`); return; }
    const pts = t.points.map((p) => [p.lat, p.lon]);
    L.polyline(pts, { color: cssv("--sel"), weight: 3, opacity: 0.9, dashArray: "2 6", interactive: false }).addTo(layers.trail);
    t.points.forEach((p, i) => {
      const m = L.circleMarker([p.lat, p.lon], { radius: i === t.points.length - 1 ? 5 : 3, color: cssv("--on-sel"), weight: 1, fillColor: cssv("--sel"), fillOpacity: 1 }).addTo(layers.trail);
      m.bindTooltip(`${esc(fmtClock(p.gps_time))} \u00B7 ${esc(p.route || "no trip")}${p.speed_kmh != null ? " \u00B7 " + Math.round(p.speed_kmh) + " km/h" : ""}${p.flag ? " \u00B7 " + esc(p.flag) : ""}`);
    });
    fitTo(pts, { pad: 40, maxZoom: 16 });
    toastNote(`${t.total} saved positions of ${regno} on ${day}${t.cut ? " (newest " + t.points.length + " shown)" : ""}`);
  } catch (e) { toastNote(e.message); }
}

/* ------------------------------------------------------------------ automatic refresh of whatever is open */
stepper($("#refsw"), {
  value: S.refreshS, min: 10, max: 300, step: 10, fmt: (v) => `${v} s`,
  onChange: (v) => { S.refreshS = v; },
});
let lastAuto = Date.now();
setInterval(async () => {
  if (document.hidden || apiBusy() || Date.now() - lastAuto < S.refreshS * 1000) return;
  if (!$("#pane-buses").classList.contains("active")) return;
  lastAuto = Date.now();
  if (S.checking) return;
  try {
    if (S.view === "bus" && S.selected) await openBus(S.selected, { quiet: true });
    else if (S.view === "route" && S.route) await loadRouteFull(S.route.base, false);
  } catch (e) { /* the next tick tries again */ }
}, 1000);
