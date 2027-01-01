/* The collector page. The switch is OFF every time the server starts; everything here talks to /api/collector/*. */
"use strict";

const C = { data: null, chosen: [], formReady: false, busy: false, lastOn: null };

function plural(n, one, many) { return `${n} ${n === 1 ? one : many}`; }
const post = (path, params, body) => api(path, { method: "POST", params, body });

/* ---------- the route chooser ---------- */
autocomplete($("#rpick"), {
  find: (q) => api("/api/routes", { params: { q, limit: 10 } }),
  render: (r) => [h("div", {}, r.route), h("div", { class: "ac-sub" }, `${r.from || "?"} \u2192 ${r.to || "?"}`)],
  pick: (r) => { if (!C.chosen.includes(r.route)) C.chosen.push(r.route); $("#rpick").value = ""; renderChips(); },
});
function renderChips() {
  $("#rchips").replaceChildren(...C.chosen.map((r) => h("span", { class: "chip brand" }, r, h("button", { "aria-label": "remove " + r, onclick: () => { C.chosen = C.chosen.filter((x) => x !== r); renderChips(); } }, "\u00D7"))));
  $("#gohint").textContent = C.chosen.length ? `${plural(C.chosen.length, "route", "routes")} chosen` : ($("#allr").checked ? "" : "choose at least one route");
}
$("#allr").addEventListener("change", () => { $("#allwarn").hidden = !$("#allr").checked; renderChips(); });

/* ---------- start, stop, controls ---------- */
function showTopMessage(text, kind = "badbox") { $("#topmsg").replaceChildren(text ? h("div", { class: kind }, text) : ""); }

async function act(fn) {
  if (C.busy) return;
  C.busy = true; $("#sw").classList.add("busy"); showTopMessage("");
  try { C.data = await fn(); } catch (e) { showTopMessage(e.message); }
  finally { C.busy = false; $("#sw").classList.remove("busy"); }
  render();
  refreshPill();
}

function startBody() {
  return {
    routes: $("#allr").checked ? [] : C.chosen,
    all_routes: $("#allr").checked,
    gap_s: parseFloat($("#gap").value) || 4,
    every_s: parseFloat($("#every").value) || null,
    idle: $("#idle").checked,
    idle_max: parseInt($("#idlemax").value, 10) || 60,
  };
}
function startNow() {
  const b = startBody();
  if (!b.all_routes && !b.routes.length) { showTopMessage("Choose at least one route first, or tick \"all routes\"."); return; }
  act(() => post("/api/collector/start", null, b));
}
$("#go").addEventListener("click", startNow);
$("#sw").addEventListener("click", () => { if (C.data && C.data.on) act(() => post("/api/collector/stop")); else startNow(); });
$("#apply").addEventListener("click", () => act(async () => {
  const b = startBody(), s = C.data.settings || {};
  let d = C.data;
  if (b.gap_s !== s.gap_s) d = await post("/api/collector/gap", { seconds: b.gap_s });
  if (b.every_s && b.every_s !== s.every_s) d = await post("/api/collector/every", { seconds: b.every_s });
  if (b.idle !== s.idle) d = await post("/api/collector/idle", { on: b.idle });
  return d;
}));

/* ---------- drawing ---------- */
function fillForm(d) {
  if (C.formReady) return;
  C.formReady = true;
  const L = d.limits;
  $("#gap").min = L.gap_s[0]; $("#gap").max = L.gap_s[1]; $("#gap").value = L.gap_s[2];
  $("#every").min = L.every_s[0]; $("#every").max = L.every_s[1]; $("#every").value = L.every_only_s;
  $("#idlemax").max = L.idle_max > 200 ? L.idle_max : 200; $("#idlemax").value = Math.min(60, L.idle_max);
  $("#setuphint").textContent = `${d.routes_known} routes known`;
}

function render() {
  const d = C.data;
  if (!d) return;
  fillForm(d);
  const run = d.run, on = d.on;
  const state = on && run ? run.state : "off";
  $("#sw").classList.toggle("on", on);
  const big = $("#bigstate");
  const rec = h("span", { class: "rec " + (state === "recording" ? "on" : state === "off" ? "" : "pause") });
  const sub = !on ? "Nothing is being asked from AMC. Choose routes below and turn it on."
    : state === "paused" ? "Paused: nothing is being asked. The switch stays on."
      : state === "resting" ? `Resting for ${fmtAge(run.resting_s)} after repeated problems${run.stop_reason ? ": " + run.stop_reason : ""}.`
        : run.current ? `Asking now: ${run.current} (${fmtAge(run.current_for_s)})` : "Waiting for the next route to be due.";
  big.replaceChildren(rec, ({ off: "Collector is OFF", recording: "Recording", paused: "Paused", resting: "Resting" })[state] || state, h("small", {}, sub));
  if (d.error) showTopMessage(d.error);

  const btns = $("#btns");
  btns.replaceChildren();
  if (on) {
    btns.append(
      h("button", { class: "btn", onclick: () => act(() => post("/api/collector/pause", { paused: state !== "paused" })) }, state === "paused" ? "Resume" : "Pause"),
      h("button", { class: "btn", "data-tip": "Write the rows waiting in memory to the file now", onclick: () => act(() => post("/api/collector/flush")) }, "Save now"),
      h("button", { class: "btn primary", onclick: () => act(() => post("/api/collector/stop")) }, "Turn off"));
  }
  $$(".startonly").forEach((el) => { if (el.id !== "allwarn") el.hidden = on; });
  $("#allwarn").hidden = on || !$("#allr").checked;
  $$(".liveonly").forEach((el) => { el.hidden = !on; });
  $("#setuphint").textContent = on ? `running: ${d.settings.all_routes ? "all " + d.settings.route_count + " routes" : d.settings.routes.join(", ")}` : `${d.routes_known} routes known`;
  if (on) { for (const [id, v] of [["gap", d.settings.gap_s], ["every", d.settings.every_s], ["idlemax", d.settings.idle_max]]) if (document.activeElement.id !== id) $("#" + id).value = v; if (document.activeElement.id !== "idle") $("#idle").checked = d.settings.idle; }
  if (C.lastOn !== on) { C.lastOn = on; }
  if (d.lock && !d.lock.this_server && d.lock.alive && !on) showTopMessage(`Another collector is running (process ${d.lock.pid}, probably "uv run amts collect"). Stop that one first.`, "warnbox");

  $("#live").hidden = !(on && run);
  if (on && run) renderRun(d, run);
  renderFiles(d);
  renderEvents(d);
}

function tile(k, v, s) { return h("div", { class: "tile" }, h("div", { class: "k" }, k), h("div", { class: "v" }, v), s ? h("div", { class: "s" }, s) : null); }

function renderRun(d, run) {
  const t = run.totals;
  $("#runinfo").textContent = `started ${run.started}, running ${fmtAge(run.running_s)}`;
  $("#tiles").replaceChildren(
    tile("Rows saved today", run.rows_today.toLocaleString(), run.waiting_rows ? `${run.waiting_rows} waiting to be written` : ""),
    tile("Requests", String(run.requests_sent), `${run.requests_5min} in the last 5 min`),
    tile("Failed", String(t.failed), t.failed ? "see the log below" : "none"),
    tile("Buses seen", String(run.buses_seen), `${t.saved} rows saved this run`),
    tile("Answer time", run.avg_seconds != null ? run.avg_seconds + " s" : "-", `${run.mb_in} MB downloaded`),
    tile("Pause / repeat", `${run.gap_s} s / ${run.every_s} s`, "after a request / for a busy route"));
  const reasons = [
    ["duplicate", t.duplicate, "same bus, same GPS time as a row already saved"],
    ["stale", t.stale, "the GPS time is too old to be a live position"],
    ["bad position", t.bad_position, "no usable latitude or longitude"],
    ["outside area", t.outside_area, "the position is outside Ahmedabad"],
    ["gps jump", t.gps_jump, "the bus seems to have moved too far too fast (the row is saved, and flagged)"],
  ];
  $("#skips").replaceChildren(...reasons.map(([k, n, why]) => h("div", { class: "skip" }, h("b", {}, String(n)), h("span", {}, k), h("span", { class: "dim" }, why))));

  $("#routesinfo").textContent = plural(d.routes.length, "route", "routes");
  const head = h("tr", {}, ...["Route", "Buses", "Asked", "Next", "Every", "Failures", "Last answer", ""].map((x, i) => h("th", { class: i && i < 7 ? "r" : "" }, x)));
  // data-label: on a phone each row becomes a small card and every value shows its name above it
  $("#routes").replaceChildren(head, ...d.routes.map((r) => h("tr", {},
    h("td", { "data-label": "Route" }, r.route, r.variants > 1 ? h("span", { class: "dim" }, ` (${r.variants})`) : null),
    h("td", { class: "r num", "data-label": "Buses" }, String(r.buses)),
    h("td", { class: "r num", "data-label": "Asked" }, r.asked_s_ago == null ? "never" : fmtAge(r.asked_s_ago) + " ago"),
    h("td", { class: "r num", "data-label": "Next" }, r.due ? "due" : fmtAge(r.next_in_s)),
    h("td", { class: "r num", "data-label": "Every" }, fmtAge(r.interval_s)),
    h("td", { class: "r num", "data-label": "Failures", style: r.failures ? { color: "var(--bad)" } : {}, "data-tip": r.error || "" }, String(r.failures)),
    h("td", { class: "r num", "data-label": "Last answer" }, r.last_seconds != null ? `${r.last_seconds} s, ${r.kb} KB` : ""),
    h("td", { "data-label": "" }, h("button", { class: "btn sm", onclick: () => act(() => post("/api/collector/fetch", { route: r.route })) }, "Ask next")))));

  const lane = d.lane;
  const card = $("#lanecard");
  card.hidden = !lane || !lane.enabled;
  if (lane && lane.enabled) {
    $("#laneinfo").textContent = `${lane.fleet} buses known, ${lane.listed} listed by a route now, asked ${lane.asked}\u00D7, ${lane.trips_found} found a trip`;
    const states = Object.entries(lane.states).map(([k, v]) => h("span", { class: "chip" }, `${k}: ${v}`));
    $("#lane").replaceChildren(h("div", { class: "chips" }, states),
      h("div", { class: "scroll" }, h("table", { class: "t cards" },
        h("tr", {}, h("th", {}, "Bus"), h("th", {}, "Route"), h("th", {}, "State"), h("th", { class: "r" }, "GPS"), h("th", { class: "r" }, "Asked"), h("th", { class: "r" }, "Next"), h("th", {}, "Note"), h("th", {}, "")),
        lane.buses.map((b) => h("tr", {}, h("td", { class: "mono", "data-label": "Bus" }, b.regno), h("td", { "data-label": "Route" }, b.route || ""), h("td", { "data-label": "State" }, h("span", { class: "state " + String(b.state).replace(/\s+/g, "-") }, b.state)),
          h("td", { class: "r num", "data-label": "GPS" }, b.gps_age_s == null ? "" : fmtAge(b.gps_age_s)), h("td", { class: "r num", "data-label": "Asked" }, b.asked_s_ago == null ? "never" : fmtAge(b.asked_s_ago) + " ago"),
          h("td", { class: "r num", "data-label": "Next" }, b.next_in_s == null ? "" : fmtAge(b.next_in_s)), h("td", { class: "dim", "data-label": "Note" }, b.note || ""),
          h("td", { "data-label": "" }, b.state === "listed" ? "" : h("button", { class: "btn sm", onclick: () => act(() => post("/api/collector/ask-bus", { regno: b.regno })) }, "Ask next")))))));
  }
}

function renderFiles(d) {
  const f = d.files;
  const row = (label, x, kind) => h("div", { class: "frow" }, h("span", {}, label),
    x ? h("span", {}, `${x.path}  \u00B7  ${fmtMB(x.mb)}  \u00B7  ${x.modified}  `, h("a", { href: `/api/history/download?kind=${kind}&day=${f.day}` }, "download")) : h("span", { class: "dim" }, "not written yet"));
  const lock = d.lock ? h("div", { class: "frow" }, h("span", {}, "Lock file"), h("span", {}, `held by process ${d.lock.pid}${d.lock.this_server ? " (this server)" : d.lock.alive ? " (another program is running)" : " (that process is gone; it will be replaced)"}`)) : null;
  $("#files2").replaceChildren(h("div", { class: "frow" }, h("span", {}, "Day"), h("span", {}, f.day)), row("Positions", f.positions, "positions"), row("Request log", f.health, "health"),
    h("div", { class: "frow" }, h("span", {}, "Rows waiting in memory"), h("span", {}, String(f.waiting_rows))), ...(lock ? [lock] : []));
}

function renderEvents(d) {
  const ev = d.events;
  $("#events").replaceChildren(...(ev.length ? ev.map((e) => h("div", { class: "ev" }, h("time", {}, e.time), h("span", {}, e.text))) : [h("div", { class: "msg" }, "Nothing yet. Events appear here once the collector is on.")]));
}

/* ---------- start ---------- */
mountThemeSwitch($("#themesw"));
mountTooltips();
renderChips();
poll(async () => {
  if (C.busy) return;
  try { C.data = await api("/api/collector"); render(); } catch (e) { showTopMessage(e.message); }
}, 2000);
poll(refreshPill, 5000);
