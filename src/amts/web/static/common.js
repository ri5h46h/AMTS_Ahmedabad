/* Small helpers shared by the dashboard page and the collector page. No framework. */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
/* true when the page uses the phone layout (theme-init.js sets the class on <html> before the first paint) */
const isPhone = () => document.documentElement.classList.contains("phone");

/* h("div", {class: "x", onclick: fn, "data-tip": "..."}, "text", childNode, ...) */
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v === null || v === undefined) continue;
    if (k === "class") el.className = v;
    else if (k === "html") el.innerHTML = v;
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.appendChild(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

function esc(t) {
  return String(t).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

/* ---------- talking to the API ---------- */
class ApiProblem extends Error {
  constructor(message, status) { super(message); this.status = status; }
}

/* "busy": the server said 429 (too many requests, or the shared AMC budget is used up). Until the time it named has
   passed the automatic refresh and auto-check stay quiet, so the page does not keep asking and make it worse. */
let busyUntil = 0;
const apiBusy = () => Date.now() < busyUntil;
let leaving = false;

async function api(path, { method = "GET", params = null, body = null } = {}) {
  let url = path;
  if (params) {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) if (v !== null && v !== undefined && v !== "") q.set(k, v);
    const s = q.toString();
    if (s) url += (url.includes("?") ? "&" : "?") + s;
  }
  let res;
  try {
    res = await fetch(url, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
  } catch (e) {
    throw new ApiProblem("the dashboard server does not answer (is it still running?)", 0);
  }
  let data = null;
  try { data = await res.json(); } catch (e) { /* not JSON */ }
  if (res.status === 401 && !leaving) {   // the session ended (or was ended from the terminal): back to the sign-in page
    leaving = true;
    location.href = "/login?next=" + encodeURIComponent(location.pathname);
  }
  if (res.status === 429) {
    const wait = Number((data && data.retry_after_s) || res.headers.get("Retry-After")) || 15;
    busyUntil = Math.max(busyUntil, Date.now() + wait * 1000);
  }
  if (!res.ok) {
    let msg = data && data.detail ? data.detail : `HTTP ${res.status}`;
    if (Array.isArray(msg)) msg = msg.map((m) => m.msg).join("; ");
    throw new ApiProblem(String(msg), res.status);
  }
  return data;
}

/* ---------- text helpers ---------- */
function fmtAge(s) {
  if (s === null || s === undefined) return "?";
  s = Math.max(0, Math.round(s));
  if (s < 90) return `${s} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  const hrs = Math.floor(s / 3600), min = Math.round((s % 3600) / 60);
  return min ? `${hrs} h ${min} min` : `${hrs} h`;
}
function fmtClock(iso) { return iso ? String(iso).slice(11, 19) : ""; }
function fmtStamp(iso) { return iso ? String(iso).slice(0, 16).replace("T", " ") : ""; }
function fmtMeters(m) { return m === null || m === undefined ? "?" : m >= 1000 ? `${(m / 1000).toFixed(1)} km` : `${Math.round(m / 10) * 10} m`; }
function fmtMB(mb) {
  if (mb === null || mb === undefined) return "-";
  if (mb < 0.1) return `${Math.max(1, Math.round(mb * 1000))} KB`;
  return mb >= 100 ? `${Math.round(mb)} MB` : `${Math.round(mb * 10) / 10} MB`;
}
/* GPS age -> "fresh" (under 2 min), "mid" (under 10 min) or "old" */
function ageClass(s) { return s === null || s === undefined ? "old" : s < 120 ? "fresh" : s < 600 ? "mid" : "old"; }
const AGE_CLS = { fresh: "chip ok", mid: "chip warn", old: "chip" };

/* A chip that counts up by itself every second ("asked 12 s ago"): it remembers when the thing happened (data-born) */
function liveChip(ageS, pre, post, cls, tip) {
  const el = h("span", { class: cls, "data-tip": tip || "", "data-born": Date.now() - (ageS || 0) * 1000, "data-pre": pre, "data-post": post }, `${pre}${fmtAge(ageS || 0)}${post}`);
  return el;
}
function ageChip(s) {
  const el = h("span", { class: AGE_CLS[ageClass(s)], "data-tip": "How old the bus's last GPS fix is", "data-born": s === null || s === undefined ? "" : Date.now() - s * 1000, "data-gps": "1" }, fmtAge(s));
  return el;
}
setInterval(() => {
  const now = Date.now();
  for (const el of document.querySelectorAll("[data-born]")) {
    if (!el.dataset.born) continue;
    const s = (now - Number(el.dataset.born)) / 1000;
    el.textContent = `${el.dataset.pre || ""}${fmtAge(s)}${el.dataset.post || ""}`;
    if (el.dataset.gps) el.className = AGE_CLS[ageClass(s)];
  }
}, 1000);

/* ---------- theme switch (system / light / dark) ---------- */
const ICONS = {
  system: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="1.8" y="2.5" width="12.4" height="8.2" rx="1.2"/><path d="M5.5 13.5h5M8 10.7v2.8"/></svg>',
  light: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><circle cx="8" cy="8" r="2.8"/><path d="M8 1.5v1.6M8 12.9v1.6M1.5 8h1.6M12.9 8h1.6M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M3.4 12.6l1.1-1.1M11.5 4.5l1.1-1.1"/></svg>',
  dark: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M13.2 9.6A5.6 5.6 0 0 1 6.4 2.8a5.6 5.6 0 1 0 6.8 6.8z"/></svg>',
};
const TIPS = { system: "Follow the system (Mac) theme", light: "Light theme", dark: "Dark theme" };

function applyTheme(pref, save) {
  if (save) { try { localStorage.setItem("amts-theme", pref); } catch (e) { /* private mode */ } }
  const dark = pref === "dark" || (pref === "system" && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
  document.documentElement.setAttribute("data-pref", pref);
  $$("#themesw button").forEach((b) => b.classList.toggle("on", b.dataset.pref === pref));
  if (typeof window.onThemeChange === "function") window.onThemeChange();
}

function mountThemeSwitch(box) {
  for (const pref of ["system", "light", "dark"]) {
    box.appendChild(h("button", { type: "button", "data-pref": pref, "data-tip": TIPS[pref], "aria-label": TIPS[pref], html: ICONS[pref], onclick: () => applyTheme(pref, true) }));
  }
  applyTheme(document.documentElement.getAttribute("data-pref") || "system", false);
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (document.documentElement.getAttribute("data-pref") === "system") applyTheme("system", false);
  });
}

/* ---------- our own tooltip (instead of the browser's) ---------- */
function mountTooltips() {
  const tip = h("div", { id: "tip" });
  document.body.appendChild(tip);
  let cur = null;
  if (matchMedia("(hover: none)").matches) {
    /* a touch screen has no hover: tapping a note (a chip, a label) shows its text under it for a few seconds.
       Things that do something when tapped (buttons, links, list rows) keep doing that and show no note. */
    let hideT = 0;
    const hideTip = () => { tip.style.display = "none"; cur = null; };
    document.addEventListener("click", (e) => {
      clearTimeout(hideT);
      const t = e.target.closest ? e.target.closest("[data-tip]") : null;
      const acts = e.target.closest ? e.target.closest("button, a, input, select, label, .brow, tr.click, .ac-item, .sw") : null;
      if (!t || acts || !t.dataset.tip) { hideTip(); return; }
      if (cur === t) { hideTip(); return; }
      cur = t;
      tip.textContent = t.dataset.tip;
      tip.style.display = "block";
      const r = t.getBoundingClientRect(), w = tip.offsetWidth, hgt = tip.offsetHeight;
      const x = Math.min(Math.max(8, r.left), innerWidth - w - 8);
      const y = r.bottom + 8 + hgt > innerHeight - 8 ? Math.max(8, r.top - hgt - 8) : r.bottom + 8;
      tip.style.left = x + "px"; tip.style.top = y + "px";
      hideT = setTimeout(hideTip, 6000);
    });
    return;
  }
  const place = (e) => {
    const pad = 14;
    let x = e.clientX + pad, y = e.clientY + pad;
    const w = tip.offsetWidth, hgt = tip.offsetHeight;
    if (x + w > innerWidth - 6) x = e.clientX - w - pad;
    if (y + hgt > innerHeight - 6) y = e.clientY - hgt - pad;
    tip.style.left = Math.max(4, x) + "px";
    tip.style.top = Math.max(4, y) + "px";
  };
  document.addEventListener("mouseover", (e) => {
    const t = e.target.closest ? e.target.closest("[data-tip]") : null;
    if (t === cur) return;
    cur = t;
    if (!t) { tip.style.display = "none"; return; }
    tip.textContent = t.dataset.tip;
    tip.style.display = "block";
    place(e);
  });
  document.addEventListener("mousemove", (e) => { if (cur) place(e); });
  document.addEventListener("mouseleave", () => { tip.style.display = "none"; cur = null; });
  document.addEventListener("click", () => { tip.style.display = "none"; cur = null; });
}

/* ---------- a search box with a pick list ----------
   markup: <div class="ac"><input type="text"><div class="ac-list" hidden></div></div>
   find(text) -> Promise<items>; render(item) -> node; pick(item) is called on Enter / click */
function autocomplete(input, { find, render, pick, minChars = 1, delay = 180 }) {
  const list = input.parentElement.querySelector(".ac-list");
  let items = [], active = -1, timer = null, token = 0;
  const hide = () => { list.hidden = true; active = -1; };
  const mark = () => $$(".ac-item", list).forEach((el, i) => el.classList.toggle("act", i === active));
  const choose = (i) => { const it = items[i]; if (!it) return; hide(); pick(it); };
  async function run() {
    const text = input.value.trim();
    if (text.length < minChars) { hide(); return; }
    const mine = ++token;
    let found = [];
    try { found = await find(text); } catch (e) { found = []; }
    if (mine !== token) return;
    items = found;
    list.replaceChildren();
    if (!items.length) { list.appendChild(h("div", { class: "ac-item dim" }, "nothing found")); list.hidden = false; active = -1; return; }
    items.forEach((it, i) => list.appendChild(h("div", { class: "ac-item", onmousedown: (e) => { e.preventDefault(); choose(i); } }, render(it))));
    active = 0; mark(); list.hidden = false;
  }
  input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(run, delay); });
  input.addEventListener("focus", () => { if (input.value.trim().length >= minChars) run(); });
  input.addEventListener("blur", () => setTimeout(hide, 120));
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown" && !list.hidden) { active = Math.min(active + 1, items.length - 1); mark(); e.preventDefault(); }
    else if (e.key === "ArrowUp" && !list.hidden) { active = Math.max(active - 1, 0); mark(); e.preventDefault(); }
    else if (e.key === "Enter") { if (!list.hidden && active >= 0) { choose(active); e.preventDefault(); } else { clearTimeout(timer); run().then(() => choose(0)); } }
    else if (e.key === "Escape") hide();
  });
}

/* ---------- a number with - and + ---------- */
function stepper(box, { value, min, max, step, fmt = (v) => String(v), onChange }) {
  let v = value;
  const out = h("b", {}, fmt(v));
  const minus = h("button", { type: "button", "aria-label": "less" }, "\u2212");
  const plus = h("button", { type: "button", "aria-label": "more" }, "+");
  const set = (nv, fire) => {
    v = Math.min(max, Math.max(min, nv));
    out.textContent = fmt(v);
    minus.disabled = v <= min; plus.disabled = v >= max;
    if (fire) onChange(v);
  };
  minus.onclick = () => set(v - step, true);
  plus.onclick = () => set(v + step, true);
  box.replaceChildren(minus, out, plus);
  set(v, false);
  return { set: (nv) => set(nv, false), get: () => v };
}

/* ---------- run a function now and every few seconds, only while the page is visible ---------- */
function poll(fn, ms) {
  let timer = null, busy = false, stopped = false;
  const run = async () => {
    if (stopped || busy || document.hidden) return;
    busy = true;
    try { await fn(); } catch (e) { /* shown by the caller */ } finally { busy = false; }
  };
  timer = setInterval(run, ms);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) run(); });
  run();
  return { now: run, stop: () => { stopped = true; clearInterval(timer); } };
}

/* ---------- the header pill (both pages) ---------- */
function pillText(st) {
  const f = st.feed || {}, c = st.collector || {};
  const bits = [];
  const ch = (text, cls, tip) => h("span", { class: "chip " + (cls || ""), "data-tip": tip || "" }, text);
  if (!st.masters.ready) bits.push(ch("saved lists missing", "bad", "Open the API check tab and refresh the saved lists"));
  else if (st.masters.refreshing) bits.push(ch("updating saved lists", "warn", st.masters.note));
  if (f.exists) {
    const stopped = f.collector_seems_stopped;
    bits.push(ch(`today: ${f.buses} buses, updated ${fmtAge(f.file_age_s)} ago`, stopped ? "warn" : "ok",
      stopped ? "Today's file has not grown for a while: the collector is probably not running" : "The collector's file of today"));
  } else bits.push(ch("no file for today yet", "", "Nothing has been collected today"));
  const label = { off: "collector off", recording: "collector recording", paused: "collector paused", resting: "collector resting" }[c.state] || "collector off";
  bits.push(ch(label, c.state === "recording" ? "brand" : c.state === "off" ? "" : "warn", `${c.rows_today || 0} rows saved today`));
  return bits;
}

async function refreshPill() {
  const pill = $("#pill");
  if (!pill) return null;
  try {
    const st = await api("/api/status");
    pill.className = st.collector.state === "recording" ? "ok" : st.feed.collector_seems_stopped || !st.masters.ready ? "warm" : "";
    pill.replaceChildren(h("i"), ...pillText(st));
    const dot = $("#recdot");
    if (dot) dot.hidden = st.collector.state !== "recording";
    setHeaderDot(pill.className, st.collector.state === "recording", "Collector " + (st.collector.state || "off"));
    return st;
  } catch (e) {
    pill.className = "warm";
    pill.replaceChildren(h("i"), h("span", { class: "chip bad" }, e.message));
    setHeaderDot("warm", false, e.message);
    return null;
  }
}

/* the small status dot in the header of the phone layout (the full pill lives in the menu) */
function setHeaderDot(cls, recording, label) {
  const d = $("#hdot");
  if (!d) return;
  d.className = "hdot " + (recording ? "rec " : "") + cls;
  d.setAttribute("aria-label", label);
}
