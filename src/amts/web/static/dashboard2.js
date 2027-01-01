/* Dashboard, part 2: tabs, Fleet today, Stop board, History, API check, header. */
"use strict";

/* ------------------------------------------------------------------ tabs */
let activeTab = "buses";
function showTab(name) {
  activeTab = name;
  $$(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $$(".pane").forEach((p) => p.classList.toggle("active", p.id === "pane-" + name));
  const fleetMode = name === "fleet";
  for (const k of ["lines", "route", "buses", "sel", "pin"]) { if (fleetMode) map.removeLayer(layers[k]); else if (!map.hasLayer(layers[k])) layers[k].addTo(map); }
  if (!fleetMode) fleetSet.clear();
  updateLegend();
  sheetHalf();
  updateSummary();
  if (name === "fleet") { F.fit = true; loadFleet(); }
  if (name === "history") loadHistoryDays();
  if (name === "check") loadChecks();
}
$$(".tabs button").forEach((b) => b.addEventListener("click", () => { if (activeTab !== b.dataset.tab) showTab(b.dataset.tab); }));

/* ------------------------------------------------------------------ Fleet today (reads the collector's file, asks nobody) */
const F = { fit: false, age: 600, q: "", sort: "age", rows: [], feed: null, onMap: true, timer: null };
const fview = $("#fview");

const fleetSet = new MarkerSet(layers.fleet);
function redrawFleet() {
  if (activeTab !== "fleet" || !F.onMap) { fleetSet.clear(); return; }
  const pts = F.rows.filter((b) => b.lat != null && b.lon != null).map((b) => [b.lat, b.lon]);
  if (F.fit && pts.length) { fitTo(pts, { pad: 40, maxZoom: 14 }); F.fit = false; }
  // blue = AC on a trip, dark = non-AC on a trip, violet = no trip; faded = GPS older than 10 min
  const style = (b) => {
    const kind = b.has_trip ? serviceKind(b.regno, b.service) || "unk" : "notrip";
    const fill = { ac: "--ac", non: "--nonac", unk: "--unk", notrip: "--notrip" }[kind];
    const old = b.age_s >= 600;
    return { radius: isPhone() ? 8 : 6, weight: 1.5, color: cssv("--casing"), fillColor: cssv(fill), fillOpacity: old ? 0.35 : 0.95, opacity: old ? 0.5 : 1, kind, old };
  };
  fleetSet.sync(F.rows.filter((b) => b.lat != null && b.lon != null).map((b) => {
    const st = style(b);
    S.info.set(b.regno, { born: Date.now() - b.age_s * 1000, note: `${b.route || b.last_route || "no route"}${b.has_trip ? "" : " (no trip)"}` });
    return {
      id: b.regno, lat: b.lat, lon: b.lon, sig: `${st.kind}|${st.old}|${isPhone()}|${document.documentElement.getAttribute("data-theme")}`,
      make: () => L.circleMarker([b.lat, b.lon], st).on("click", () => openBus(b.regno)).bindTooltip(hoverText(b.regno), { direction: "top", offset: [0, -6] }),
      update: (m) => m.setStyle(style(b)),
    };
  }));
}

async function loadFleet() {
  if (activeTab !== "fleet") return;
  try {
    const d = await api("/api/fleet", { params: { max_age_s: F.age || "", q: F.q } });
    F.rows = d.buses; F.feed = d.feed; F.total = d.total_in_file;
    renderFleet(); redrawFleet(); updateSummary();
  } catch (e) { fview.replaceChildren(h("div", { class: "badbox" }, "Problem: ", e.message)); }
}

function renderFleet() {
  const f = F.feed;
  const out = [];
  out.push(h("div", { class: "head" }, h("span", { class: "t" }, "Fleet today"),
    h("span", { class: "chip" }, `${F.rows.length} of ${F.total || 0} buses`),
    h("span", { class: "x" }, h("button", { class: "btn sm", onclick: loadFleet }, "Refresh"))));
  out.push(h("p", { class: "hint", style: { marginTop: 0 } }, "Every bus the collector has saved today. This reads today's file and asks nobody; AMC has no call that lists the whole fleet."));
  if (!f || !f.exists) {
    out.push(h("div", { class: "infobox" }, "There is no file for today yet. Turn the collector on (Collector link, top right) and it will appear here."));
    fview.replaceChildren(...out); return;
  }
  if (f.collector_seems_stopped) out.push(h("div", { class: "warnbox" }, `Today's file has not grown for ${fmtAge(f.file_age_s)}: the collector is probably not running, so these positions get older.`));
  if (f.error) out.push(h("div", { class: "badbox" }, "Problem reading the file: ", f.error));
  const age = h("div", { class: "seg" }, ...[[600, "last 10 min"], [3600, "last hour"], [0, "whole day"]].map(([v, label]) =>
    h("button", { class: F.age === v ? "on" : "", onclick: () => { F.age = v; loadFleet(); } }, label)));
  const sort = h("div", { class: "seg" }, ...[["age", "newest"], ["route", "route"], ["regno", "plate"]].map(([v, label]) =>
    h("button", { class: F.sort === v ? "on" : "", onclick: () => { F.sort = v; renderFleet(); redrawFleet(); } }, label)));
  const q = h("input", { type: "search", placeholder: "Filter by plate, e.g. ABAC-66 or 66", value: F.q });
  q.addEventListener("change", () => { F.q = q.value.trim(); loadFleet(); });
  out.push(h("div", { class: "row", style: { flexWrap: "wrap", margin: "8px 0 6px" } }, age, sort));
  out.push(h("div", { style: { margin: "0 0 8px" } }, q));
  out.push(h("label", { class: "chk" }, h("input", { type: "checkbox", checked: F.onMap, onchange: (e) => { F.onMap = e.target.checked; redrawFleet(); } }), "show on the map (colours are explained in the key on the map)"));
  const rows = F.rows.slice();
  const key = F.sort;
  rows.sort((a, b) => key === "age" ? a.age_s - b.age_s : key === "route" ? String(a.route || a.last_route).localeCompare(String(b.route || b.last_route)) || a.age_s - b.age_s : a.regno.localeCompare(b.regno));
  const shown = rows.slice(0, 400);
  out.push(h("table", { class: "t" },
    h("tr", {}, h("th", {}, "Bus"), h("th", {}, "Route"), h("th", {}, "State"), h("th", { class: "r" }, "GPS age")),
    shown.map((b) => h("tr", { class: "click", onclick: () => openBus(b.regno) },
      h("td", { class: "mono" }, b.regno),
      h("td", {}, b.route || (b.last_route ? h("span", { class: "dim" }, b.last_route) : "")),
      h("td", {}, b.has_trip ? h("span", { class: "state has-trip" }, "trip") : h("span", { class: "state no-gps" }, "no trip"), b.flag ? h("span", { class: "chip warn", style: { marginLeft: "4px" }, "data-tip": "A check made by the collector on this row" }, b.flag) : null),
      h("td", { class: "r" }, ageChip(b.age_s))))));
  if (rows.length > shown.length) out.push(h("p", { class: "hint" }, `Showing ${shown.length} of ${rows.length}. Use the filter to narrow it.`));
  fview.replaceChildren(...out);
}
setInterval(() => { if (activeTab === "fleet" && !document.hidden && !apiBusy()) loadFleet(); }, 15000);

/* ------------------------------------------------------------------ Stop board */
const sview = $("#sview");
function showStopBoardFor(stop) {
  showTab("board");
  if (stop.lat != null && stop.lon != null) {
    layers.pin.clearLayers();
    L.circleMarker([stop.lat, stop.lon], { radius: 9, color: cssv("--brand"), weight: 3, fillColor: cssv("--sel"), fillOpacity: 0.9 }).addTo(layers.pin).bindTooltip(esc(stop.name));
    centerOn(stop.lat, stop.lon, Math.max(map.getZoom(), 16));
  }
  $("#bstop").value = stop.name;
  if (stop.station_id) loadBoard(stop);
  else api("/api/stops", { params: { q: stop.name, limit: 5 } }).then((r) => { const hit = r.find((x) => x.name === stop.name) || r[0]; if (hit) loadBoard(hit); else sview.replaceChildren(h("div", { class: "msg" }, "This stop has no board.")); }).catch((e) => sview.replaceChildren(h("div", { class: "badbox" }, e.message)));
}
autocomplete($("#bstop"), {
  minChars: 2,
  find: (q) => api("/api/stops", { params: { q, limit: 10 } }),
  render: (s) => [h("div", {}, s.name), h("div", { class: "ac-sub" }, s.code ? `code ${s.code}` : "")],
  pick: (s) => { $("#bstop").value = s.name; if (s.lat != null) showStopBoardFor(s); else loadBoard(s); },
});
async function loadBoard(stop) {
  sview.replaceChildren(h("div", { class: "msg" }, `Asking AMC for the board of ${stop.name} ... (this one can take up to a minute)`));
  try {
    const b = await api("/api/stops/board", { params: { station_id: stop.station_id } });
    const rows = b.rows;
    const out = [h("div", { class: "head" }, h("span", { class: "t" }, b.stop || stop.name), h("span", { class: "chip" }, `asked ${fmtClock(b.fetched_at)}`),
      h("span", { class: "x" }, h("button", { class: "btn sm", onclick: () => loadBoard(stop) }, "Refresh")))];
    if (!rows.length) out.push(h("div", { class: "infobox" }, "AMC shows no coming bus at this stop right now."));
    else out.push(h("table", { class: "t" }, h("tr", {}, h("th", {}, "Route"), h("th", {}, "Towards"), h("th", {}, "Bus"), h("th", { class: "r" }, "Comes in")),
      rows.map((r) => h("tr", {}, h("td", { class: "click", onclick: () => openRoute(r.route), style: { cursor: "pointer", color: "var(--btext)", fontWeight: "650" } }, r.route),
        h("td", {}, r.towards), h("td", { class: "mono", style: { cursor: r.bus ? "pointer" : "default" }, onclick: () => r.bus && openBus(r.bus) }, r.bus || ""),
        h("td", { class: "r" }, r.minutes != null ? `${r.minutes} min` : (r.estimate || ""))))));
    out.push(h("p", { class: "hint" }, "These are AMC's own estimates. Click a route or a bus number to open it."));
    sview.replaceChildren(...out);
  } catch (e) { sview.replaceChildren(h("div", { class: "badbox" }, "Problem: ", e.message)); }
}

/* ------------------------------------------------------------------ History */
const hview = $("#hview");
async function loadHistoryDays() {
  hview.replaceChildren(h("div", { class: "msg" }, "Reading the saved days ..."));
  try {
    const days = await api("/api/history/days");
    const out = [h("div", { class: "head" }, h("span", { class: "t" }, "Saved days"), h("span", { class: "chip" }, String(days.length)))];
    if (!days.length) out.push(h("div", { class: "infobox" }, "No day is saved yet. Files appear in data/positions/ once the collector has run."));
    else out.push(h("table", { class: "t" }, h("tr", {}, h("th", {}, "Day"), h("th", { class: "r" }, "Rows"), h("th", { class: "r" }, "Buses"), h("th", { class: "r" }, "Routes"), h("th", { class: "r" }, "Size")),
      days.map((d) => h("tr", { class: "click", onclick: () => loadHistoryDay(d.day) }, h("td", {}, d.day), h("td", { class: "r num" }, String(d.rows)), h("td", { class: "r num" }, String(d.buses)), h("td", { class: "r num" }, String(d.routes)), h("td", { class: "r num" }, fmtMB(d.size_bytes / 1e6))))));
    out.push(h("div", { id: "hday" }));
    hview.replaceChildren(...out);
    if (days.length) loadHistoryDay(days[0].day);
  } catch (e) { hview.replaceChildren(h("div", { class: "badbox" }, "Problem: ", e.message)); }
}

async function loadHistoryDay(day) {
  const box = $("#hday");
  if (!box) return;
  box.replaceChildren(h("div", { class: "msg" }, `Reading ${day} ...`));
  try {
    const d = await api("/api/history/day", { params: { day } });
    const out = [h("div", { class: "sec" }, day, d.cut ? h("span", { class: "chip warn" }, "file ends in a cut block") : null)];
    out.push(h("div", { class: "tiles" },
      h("div", { class: "tile" }, h("div", { class: "k" }, "Rows"), h("div", { class: "v" }, d.rows.toLocaleString())),
      h("div", { class: "tile" }, h("div", { class: "k" }, "Different buses"), h("div", { class: "v" }, String(d.buses))),
      h("div", { class: "tile" }, h("div", { class: "k" }, "File size"), h("div", { class: "v" }, fmtMB(d.size_bytes / 1e6)))));
    const top = Math.max(1, ...d.hours.map((x) => x.rows));
    out.push(h("div", { class: "sec" }, "Rows by hour (Indian time)"));
    out.push(h("div", { class: "hchart" }, d.hours.map((x) => h("div", { class: x.rows ? "" : "zero", style: { height: Math.max(2, Math.round((x.rows / top) * 100)) + "%" }, "data-tip": `${String(x.hour).padStart(2, "0")}:00  ${x.rows} rows, ${x.buses} buses` }))));
    out.push(h("div", { class: "haxis" }, h("span", {}, "00"), h("span", {}, "06"), h("span", {}, "12"), h("span", {}, "18"), h("span", {}, "23")));
    out.push(h("div", { class: "sec" }, "By route", h("span", { class: "n" }, String(d.routes.length))));
    out.push(h("div", { class: "scroll" }, h("table", { class: "t" }, h("tr", {}, h("th", {}, "Route"), h("th", { class: "r" }, "Rows"), h("th", { class: "r" }, "Buses"), h("th", { class: "r" }, "Last")),
      d.routes.slice(0, 120).map((r) => h("tr", { class: r.route.startsWith("(") ? "" : "click", onclick: () => !r.route.startsWith("(") && openRoute(r.route) }, h("td", {}, r.route), h("td", { class: "r num" }, String(r.rows)), h("td", { class: "r num" }, String(r.buses)), h("td", { class: "r num" }, r.last))))));
    const chips = (obj, tip) => Object.entries(obj).map(([k, v]) => h("span", { class: "chip", "data-tip": tip }, `${k}: ${v}`));
    if (Object.keys(d.flags).length) out.push(h("div", { class: "sec" }, "Rows the collector flagged"), h("div", { class: "chips" }, chips(d.flags, "Flags are checks, not errors: rows are kept")));
    out.push(h("div", { class: "sec" }, "Where the rows came from"), h("div", { class: "chips" }, chips(d.sources, "route = from a route answer, idle = asked about one bus")));
    const hl = d.health;
    if (hl) {
      out.push(h("div", { class: "sec" }, "Requests the collector sent"));
      out.push(h("div", { class: "tiles" },
        h("div", { class: "tile" }, h("div", { class: "k" }, "Requests"), h("div", { class: "v" }, String(hl.requests)), h("div", { class: "s" }, Object.entries(hl.results).map(([k, v]) => `${k} ${v}`).join(", "))),
        h("div", { class: "tile" }, h("div", { class: "k" }, "Answer time"), h("div", { class: "v" }, hl.avg_seconds != null ? hl.avg_seconds + " s" : "-"), h("div", { class: "s" }, hl.max_seconds != null ? `slowest ${hl.max_seconds} s` : "")),
        h("div", { class: "tile" }, h("div", { class: "k" }, "Downloaded"), h("div", { class: "v" }, hl.megabytes + " MB"))));
    }
    const dl = (kind, label) => h("a", { class: "btn sm adminonly", href: `/api/history/download?kind=${kind}&day=${day}`, style: { textDecoration: "none", display: "inline-block" } }, label);
    out.push(h("div", { class: "row", style: { marginTop: "12px" } }, dl("positions", "Download positions (.csv.gz)"), hl ? dl("health", "Download request log (.csv.gz)") : null));
    const bus = h("input", { type: "text", placeholder: "Bus plate, e.g. ABAC-66", style: { flex: "1" } });
    const go = () => bus.value.trim() && drawTrail(bus.value.trim(), day);
    bus.addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
    out.push(h("div", { class: "sec" }, "Draw one bus's trail on the map"), h("div", { class: "row" }, bus, h("button", { class: "btn", onclick: go }, "Draw")));
    box.replaceChildren(...out);
  } catch (e) { box.replaceChildren(h("div", { class: e.status === 404 ? "msg" : "badbox" }, e.message)); }
}

/* ------------------------------------------------------------------ API check */
const cview = $("#cview");
let checkTimer = null;
async function loadChecks() {
  clearTimeout(checkTimer);
  if (activeTab !== "check") return;
  let lists, chk;
  try { [lists, chk] = await Promise.all([api("/api/lists"), api("/api/check")]); } catch (e) { cview.replaceChildren(h("div", { class: "badbox" }, "Problem: ", e.message)); return; }
  const out = [h("div", { class: "head" }, h("span", { class: "t" }, "Saved lists"), h("span", { class: "chip " + (lists.refreshing ? "warn" : "") }, lists.refreshing ? "updating" : "ready"))];
  out.push(h("p", { class: "hint", style: { marginTop: 0 } }, `Routes, stops and vehicles are saved on this computer and reloaded when older than ${lists.max_age_h} h.`));
  out.push(h("table", { class: "t" }, h("tr", {}, h("th", {}, "List"), h("th", { class: "r" }, "Rows"), h("th", { class: "r" }, "Age"), h("th", {}, "Problem")),
    Object.entries(lists.lists).map(([name, v]) => h("tr", {}, h("td", {}, name), h("td", { class: "r num" }, String(v.rows)), h("td", { class: "r" }, v.age), h("td", { style: { color: "var(--bad)" } }, v.last_error || "")))));
  if (lists.note) out.push(h("p", { class: "hint" }, lists.note));
  out.push(h("div", { class: "row", style: { marginTop: "10px" } },
    h("button", { class: "btn", disabled: lists.refreshing, onclick: async () => { try { await api("/api/lists/refresh", { method: "POST", params: { force: 1 } }); } catch (e) { toastNote(e.message); } loadChecks(); } }, "Refresh the lists now")));

  out.push(h("div", { class: "sec" }, "Is the AMC server answering?", chk.running ? h("span", { class: "chip warn" }, "checking ...") : chk.note ? h("span", { class: "chip " + (chk.note === "all answering" ? "ok" : "warn") }, chk.note) : null));
  out.push(h("p", { class: "hint", style: { marginTop: 0 } }, "Sends about 15 small requests, one at a time. It cannot run while the collector is on."));
  out.push(h("button", { class: "btn primary", disabled: chk.running, id: "runcheck", onclick: async () => { try { await api("/api/check/start", { method: "POST" }); } catch (e) { toastNote(e.message); } loadChecks(); } }, chk.running ? "Checking ..." : "Run the check"));
  if (chk.results.length) out.push(h("table", { class: "t" }, h("tr", {}, h("th", {}, "Call"), h("th", {}, "State"), h("th", { class: "r" }, "Time"), h("th", {}, "Note")),
    chk.results.map((r) => h("tr", {}, h("td", {}, r.name), h("td", {}, h("span", { class: "state " + (r.state === "OK" ? "has-trip" : r.state === "FAIL" ? "error" : "no-gps") }, r.state)), h("td", { class: "r num" }, r.seconds + " s"), h("td", { class: "dim" }, r.note)))));
  out.push(h("p", { class: "hint" }, h("a", { href: "/docs", target: "_blank", rel: "noopener" }, "All endpoints with a Try it out button"), " (OpenAPI docs)."));
  cview.replaceChildren(...out);
  if (lists.refreshing || chk.running) checkTimer = setTimeout(loadChecks, 2000);
}

/* ------------------------------------------------------------------ header and start */
mountThemeSwitch($("#themesw"));
mountTooltips();
async function pillTick() { const st = await refreshPill(); if (st) S.feedDay = st.feed.day; }
poll(pillTick, 5000);
closeRoute();
loadRings();
