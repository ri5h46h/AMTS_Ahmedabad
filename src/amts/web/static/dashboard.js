/* Dashboard, part 1: the map, the route view and the bus view.  (part 2 = dashboard2.js: fleet, stop board, history, API check) */
"use strict";

/* ------------------------------------------------------------------ state */
const S = {
  route: null,        // {base, data, lines: {route_id: [[lat,lon],...]}, stopsDrawn}
  bus: null,          // the last /api/bus answer
  view: "route",      // what the Buses tab shows: "route" or "bus"
  selected: "",       // number plate drawn in amber
  refreshS: 30,
  checking: null,     // {done, total, stop} while "Check these buses" runs
  stopRings: new Map(),
  trailDay: "",
};

const cssv = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

/* ------------------------------------------------------------------ map */
const map = L.map("map", { zoomControl: true, preferCanvas: false }).setView([23.03, 72.58], 12);
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19, attribution: "&copy; OpenStreetMap contributors" }).addTo(map);
const layers = {
  rings: L.layerGroup().addTo(map),   // every stop, only when zoomed in
  route: L.layerGroup().addTo(map),   // route lines and their stops
  fleet: L.layerGroup().addTo(map),   // Fleet tab dots
  trail: L.layerGroup().addTo(map),   // a bus's saved trail
  buses: L.layerGroup().addTo(map),   // buses of the open route
  pin: L.layerGroup().addTo(map),     // the chosen bus / stop
};
let routeStopMarkers = [];

function plateShort(r) { return String(r || "").replace(/^[A-Z]{2,4}-?/, "") || r; }

function busIcon(label, { dir = null, sel = false, notrip = false, old = false, away = false, heading = null, question = false } = {}) {
  const arrow = heading !== null && heading !== undefined && !question
    ? `<span class="arr" style="transform:rotate(${Math.round(heading)}deg)">\u25B2</span>` : question ? '<span class="arr">?</span>' : "";
  return L.divIcon({
    className: `busmark${dir !== null ? " d" + dir : ""}${sel ? " sel" : ""}${notrip ? " notrip" : ""}${old ? " old" : ""}${away ? " away" : ""}`,
    html: `${arrow}${esc(label)}`, iconSize: null,
  });
}

function dirColor(i) { return cssv(i === 0 ? "--dirA" : "--dirB"); }

function clearRoute() { layers.route.clearLayers(); layers.buses.clearLayers(); routeStopMarkers = []; updateLegend(); }

function updateStopLabels() {
  const big = map.getZoom() >= 16;
  for (const { m, name, label } of routeStopMarkers) {
    m.unbindTooltip();
    m.bindTooltip(esc(name), { permanent: big && label, direction: "right", offset: [6, 0], className: big && label ? "stoplbl" : "" });
  }
}

/* Draw the open route: lines, stops, buses. Keeps the lines it already has when the answer comes without them. */
function drawRoute(opts = {}) {
  const R = S.route;
  layers.route.clearLayers(); layers.buses.clearLayers(); routeStopMarkers = [];
  if (!R) { updateLegend(); return; }
  const bounds = [];
  R.data.directions.forEach((d, i) => {
    const color = dirColor(i);
    const line = R.lines[d.route_id];
    const stopPts = d.stops.filter((s) => s.lat != null && s.lon != null).map((s) => [s.lat, s.lon]);
    if (line && line.length > 1) {
      L.polyline(line, { color: cssv("--casing"), weight: i === 0 ? 9 : 6, opacity: 0.85, interactive: false }).addTo(layers.route);
      L.polyline(line, { color, weight: i === 0 ? 6 : 3, opacity: 0.95, interactive: false }).addTo(layers.route);
      bounds.push(...line);
    } else if (stopPts.length > 1) {
      L.polyline(stopPts, { color, weight: 2.5, opacity: 0.7, dashArray: "5 6", interactive: false }).addTo(layers.route);
      bounds.push(...stopPts);
    }
    d.stops.forEach((s, k) => {
      if (s.lat == null || s.lon == null) return;
      const end = k === 0 || k === d.stops.length - 1;
      const m = L.circleMarker([s.lat, s.lon], {
        radius: end ? 6 : 3.5, color: color, weight: 2, fillColor: end ? color : cssv("--surface"), fillOpacity: 1,
      }).addTo(layers.route);
      m.on("click", () => showStopBoardFor({ name: s.name, lat: s.lat, lon: s.lon }));
      routeStopMarkers.push({ m, name: `${s.name}${s.km != null ? "  \u00B7 " + s.km + " km" : ""}`, label: i === 0 || end });
    });
  });
  updateStopLabels();
  drawBuses();
  updateLegend();
  if (opts.fit && bounds.length) map.fitBounds(bounds, { padding: [30, 30], maxZoom: 15 });
}

function drawBuses() {
  layers.buses.clearLayers();
  const R = S.route;
  if (!R) return;
  const pinned = S.view === "bus" && S.bus && S.bus.spot ? S.bus.regno : "";
  const put = (lat, lon, label, o, regno) => {
    if (lat == null || lon == null || regno === pinned) return;
    const m = L.marker([lat, lon], { icon: busIcon(label, o), zIndexOffset: o.sel ? 1000 : 0 }).addTo(layers.buses);
    m.on("click", () => openBus(regno));
    m.bindTooltip(esc(regno), { direction: "top", offset: [0, -8] });
  };
  R.data.directions.forEach((d, di) => {
    for (const b of d.buses) {
      const old = (b.age_s ?? 0) > 600;
      put(b.lat, b.lon, plateShort(b.regno), { dir: di, sel: b.regno === S.selected, old, heading: b.heading, away: b.progress && !b.progress.on_route }, b.regno);
    }
  });
  for (const m of R.data.missing) {
    const sp = m.checked && m.checked.lat != null ? { lat: m.checked.lat, lon: m.checked.lon } : m.spot;
    if (!sp) continue;
    put(sp.lat, sp.lon, plateShort(m.regno), { sel: m.regno === S.selected, notrip: true, old: (m.spot && m.spot.age_s > 600) || false, question: true }, m.regno);
  }
}

function updateLegend() {
  const lg = $("#legend");
  const R = S.route;
  if (!R || !R.data.directions.length) { lg.hidden = true; return; }
  lg.hidden = false;
  const sw = (c) => `<i style="display:inline-block;width:18px;height:4px;border-radius:2px;background:${c};vertical-align:middle;margin-right:4px"></i>`;
  lg.innerHTML = `${sw(cssv("--dirA"))}${esc(R.data.directions[0].to || "direction 1")}` +
    (R.data.directions[1] ? ` &nbsp; ${sw(cssv("--dirB"))}${esc(R.data.directions[1].to || "direction 2")}` : "") +
    `<br>solid tag = bus listed on the route &middot; dashed tag with ? = bus seen here before but not listed now &middot; yellow = chosen`;
}

window.onThemeChange = () => { drawRoute(); if (typeof redrawFleet === "function") redrawFleet(); };
map.on("zoomend", updateStopLabels);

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
        const m = L.circleMarker([s.lat, s.lon], { radius: 4, color: cssv("--muted"), weight: 1.5, fillColor: cssv("--surface"), fillOpacity: 1 }).addTo(layers.rings);
        m.bindTooltip(esc(s.name), { direction: "right", offset: [6, 0] });
        m.on("click", () => showStopBoardFor(s));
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
  $("#tab-buses").click();
  layers.pin.clearLayers(); layers.trail.clearLayers();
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

async function loadRouteFull(base, fit) {
  const need = !S.route || !S.route.data.directions.every((d) => S.route.lines[d.route_id]);
  const data = await api("/api/route", { params: { route: base, shapes: 1, line: need ? 1 : 0, max_age_s: 10 } });
  if (S.route && S.route.base !== base) return;
  const lines = S.route ? S.route.lines : {};
  for (const d of data.directions) if (d.line) lines[d.route_id] = d.line;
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
  const srcChip = d.source === "collector" ? h("span", { class: "chip brand", "data-tip": "This answer came from the collector, so no extra request was sent" }, `collector, ${fmtAge(d.age_s)} ago`)
    : h("span", { class: "chip", "data-tip": "Asked the AMC server" }, `asked ${fmtAge(d.age_s)} ago`);
  const out = [h("div", { class: "head" },
    h("span", { class: "t" }, `Route ${d.route}`), srcChip,
    h("span", { class: "x row" },
      h("button", { class: "btn sm", onclick: () => openRoute(d.route, { fit: false }), "data-tip": "Ask again now" }, "Refresh"),
      h("button", { class: "btn sm", onclick: closeRoute, "data-tip": "Close this route" }, "\u2715")))];
  if (d.empty) out.push(h("div", { class: "infobox" }, "AMC lists no buses and no stops for this route right now (the server answers \"Data not found\"). The route may not be running at this hour."));
  d.directions.forEach((dir, i) => {
    out.push(h("div", { class: "dirh" }, h("i", { style: { background: dirColor(i) } }), `to ${dir.to || "?"}`,
      h("span", { class: "c" }, `${dir.buses.length} bus${dir.buses.length === 1 ? "" : "es"} \u00B7 ${dir.stop_count} stops${dir.leg.length_m ? " \u00B7 " + (dir.leg.length_m / 1000).toFixed(1) + " km" : ""}`)));
    if (!dir.leg.ok && dir.leg.note) out.push(h("div", { class: "hint" }, `No progress along the line for this direction: ${dir.leg.note}`));
    if (!dir.buses.length) out.push(h("div", { class: "msg" }, "No bus listed in this direction."));
    for (const b of dir.buses) {
      const p = b.progress;
      out.push(h("div", { class: "brow" + (b.regno === S.selected ? " sel" : ""), onclick: () => openBus(b.regno) },
        h("div", {}, h("span", { class: "v" }, b.regno), " ", b.service ? h("span", { class: "dim" }, b.service) : null),
        h("div", { class: "e" }, p ? `${Math.round(p.pct)} %` : "", " ", ageChip(b.age_s)),
        h("div", { class: "m", style: { gridColumn: "1 / -1" } }, nextText(b) || "no position on the line"),
        p ? h("div", { class: "pbar" + (i ? " b" : "") }, h("i", { style: { width: Math.max(2, Math.min(100, p.pct)) + "%" } })) : null));
    }
  });
  out.push(missingSection(d));
  bview.replaceChildren(...out);
}

function closeRoute() {
  S.route = null; S.selected = ""; S.centered = ""; S.view = "route"; clearRoute(); layers.pin.clearLayers();
  bview.replaceChildren(h("p", { class: "hint" }, "Choose a route or a bus number above. A route shows both directions with every stop and where each bus is along the line."));
}

/* ----- buses seen on this route before, not listed now ----- */
function missingSection(d) {
  const box = h("div", { id: "missing" });
  const total = d.missing_total;
  if (!total) return box;
  const shown = d.missing;
  box.appendChild(h("div", { class: "sec" }, "Seen on this route before, not listed now", h("span", { class: "n" }, String(total))));
  box.appendChild(h("p", { class: "hint", style: { marginTop: 0 } }, "These buses were on this route earlier (saved in the registry). The route list does not show them now: they may be parked, running without a trip, or on another route."));
  const ck = S.checking;
  const checkable = shown.filter((m) => !m.checked && m.vehicle_id).slice(0, d.check_limit);
  box.appendChild(h("div", { class: "row", style: { margin: "6px 0 8px" } },
    ck ? h("button", { class: "btn sm", onclick: () => { ck.stop = true; } }, `Stop checking (${ck.done}/${ck.total})`)
      : h("button", { class: "btn primary sm", disabled: !checkable.length, onclick: () => checkAll(d.route), "data-tip": "Asks AMC about these buses one at a time, at least 2 s apart" }, `Check ${checkable.length} bus${checkable.length === 1 ? "" : "es"}`),
    total > shown.length ? h("span", { class: "dim" }, `showing the newest ${shown.length}`) : null));
  for (const m of shown) box.appendChild(missingRow(d.route, m));
  return box;
}

function missingRow(route, m) {
  const lines = [];
  const c = m.checked;
  if (c) {
    if (c.error) lines.push(h("span", { class: "chip bad" }, "check failed"), ` ${c.error}`);
    else if (c.assessment) lines.push(h("span", { class: "state " + c.assessment.state.replace(/\s+/g, "-") }, c.assessment.state), ` ${c.assessment.text}`, h("div", { class: "dim" }, "our guess from GPS, not AMC data"));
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
  const todo = d.missing.filter((m) => !m.checked && m.vehicle_id).slice(0, d.check_limit);
  S.checking = { done: 0, total: todo.length, stop: false };
  renderRoute();
  for (const m of todo) {
    if (S.checking.stop || !S.route || S.route.base !== route) break;
    try {
      m.checked = await api("/api/route/check", { method: "POST", params: { route, regno: m.regno } });
    } catch (e) { m.checked = { error: e.message, regno: m.regno }; }
    S.checking.done += 1;
    if (S.view === "route") renderRoute();
    drawBuses();
  }
  S.checking = null;
  if (S.view === "route") renderRoute();
}

/* ----- one bus ----- */
async function openBus(regno, { fromSearch = false, quiet = false } = {}) {
  S.view = "bus"; S.selected = regno;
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
  layers.pin.clearLayers();
  const b = S.bus;
  if (!b || !b.spot) return;
  const sp = b.spot;
  const m = L.marker([sp.lat, sp.lon], { icon: busIcon(plateShort(b.regno), { sel: true, notrip: !(b.trip && b.trip.has_trip), heading: b.trip && b.trip.heading }), zIndexOffset: 2000 }).addTo(layers.pin);
  m.bindTooltip(`${esc(b.regno)}<br>${esc(sp.source)}${sp.age_s != null ? ", " + fmtAge(sp.age_s) + " ago" : ""}`, { direction: "top", offset: [0, -10] });
  if (center) map.setView([sp.lat, sp.lon], Math.max(map.getZoom(), 15));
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
      S.route ? h("button", { class: "btn sm", onclick: () => { S.view = "route"; S.selected = ""; layers.pin.clearLayers(); renderRoute(); drawRoute(); }, "data-tip": "Back to the route list" }, `\u2190 ${S.route.base}`) : null,
      h("button", { class: "btn sm", onclick: () => openBus(b.regno, { quiet: true }), "data-tip": "Ask again now" }, "Refresh"),
      h("button", { class: "btn sm", onclick: () => { S.selected = ""; S.bus = null; S.centered = ""; layers.pin.clearLayers(); if (S.route) { S.view = "route"; renderRoute(); drawRoute(); } else closeRoute(); }, "data-tip": "Close" }, "\u2715")))];
  if (b.problem) out.push(h("div", { class: "badbox" }, "Problem asking AMC: ", b.problem));

  if (t) {
    if (t.has_trip) {
      out.push(kv([
        ["Route", `${t.route_no}${t.route_name ? " \u00B7 " + t.route_name : ""}`],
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
    map.fitBounds(pts, { padding: [40, 40], maxZoom: 16 });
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
  if (document.hidden || Date.now() - lastAuto < S.refreshS * 1000) return;
  if (!$("#pane-buses").classList.contains("active")) return;
  lastAuto = Date.now();
  if (S.checking) return;
  try {
    if (S.view === "bus" && S.selected) await openBus(S.selected, { quiet: true });
    else if (S.view === "route" && S.route) await loadRouteFull(S.route.base, false);
  } catch (e) { /* the next tick tries again */ }
}, 1000);
