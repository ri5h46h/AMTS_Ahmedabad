/* The phone layout, part of the same pages (there is no separate phone site).
   theme.css does the looks (everything under "html.phone"); this file moves a few controls into the header menu and
   drives the bottom sheet that carries the side panel over the map. On a wide screen none of it does anything. */
"use strict";

/* ------------------------------------------------------------------ header menu (both pages) */
(function headerMenu() {
  const root = document.documentElement;
  const btn = $("#menubtn"), panel = document.querySelector("header .hright");
  if (!btn || !panel) return;
  const close = () => { root.classList.remove("menu-open"); btn.setAttribute("aria-expanded", "false"); };
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = !root.classList.contains("menu-open");
    root.classList.toggle("menu-open", open);
    btn.setAttribute("aria-expanded", String(open));
  });
  document.addEventListener("click", (e) => { if (root.classList.contains("menu-open") && !panel.contains(e.target) && e.target !== btn) close(); });
  panel.addEventListener("click", (e) => { if (e.target.closest("a")) close(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
  window.addEventListener("amts-layout", close);

  // the menu lists the controls that sit on the map on a wide screen: theme, refresh time; and the layout choice
  const main = document.querySelector("main");
  const th = $("#themesw"), rf = $("#refsw"), legend = $("#legend");
  const onDashboard = !!(main && main.querySelector("#map") && th && rf);
  const item = (label, ...kids) => h("div", { class: "mitem" }, h("span", { class: "ml" }, label), ...kids);
  const boxTheme = onDashboard ? item("Theme") : null, boxRefresh = onDashboard ? item("Refresh every") : null;
  const current = root.getAttribute("data-layout") || "auto";
  const seg = h("div", { class: "seg", role: "group", "aria-label": "Page layout" },
    ...[["auto", "Auto"], ["phone", "Phone"], ["desktop", "Desktop"]].map(([v, label]) =>
      h("button", { type: "button", class: current === v ? "on" : "", onclick: () => { try { localStorage.setItem("amts-layout", v); } catch (e) { /* private mode */ } location.reload(); } }, label)));
  const boxLayout = h("div", { class: "mitem layout" }, h("span", { class: "ml" }, "Layout"), seg);
  panel.append(...[boxTheme, boxRefresh, boxLayout].filter(Boolean));

  function place() {
    if (!onDashboard) return;
    if (isPhone()) { boxTheme.appendChild(th); boxRefresh.appendChild(rf); }
    else { main.insertBefore(th, legend); main.insertBefore(rf, legend); }   // back on the map
  }
  place();
  window.addEventListener("amts-layout", place);
})();

/* ------------------------------------------------------------------ the bottom sheet (dashboard page) */
const Sheet = (() => {
  const aside = $("#side"), grab = $("#grab"), main = document.querySelector("main");
  const idle = { covered: () => 0, ensureHalf() {}, set() {}, summary() {}, state: () => "half", on: () => false };
  if (!aside || !grab || !main) return idle;

  const landscapePanel = () => isPhone() && matchMedia("(orientation: landscape) and (min-width: 600px)").matches;   // a phone turned sideways: a panel at the left, no sheet
  const on = () => isPhone() && !landscapePanel();
  const sizes = () => {
    const H = main.clientHeight;
    return { peek: Math.max(grab.offsetHeight, 58), half: Math.max(190, Math.round(H * 0.5)), full: Math.max(250, H - 12) };
  };
  let state = "half", target = 0;

  function set(name, animate = true) {
    if (!on()) { aside.style.height = ""; aside.style.transition = ""; aside.removeAttribute("data-sheet"); target = 0; return; }
    state = name; aside.dataset.sheet = name;
    target = sizes()[name];
    aside.style.transition = animate ? "" : "none";
    aside.style.height = target + "px";
  }
  /* a user action that needs the list and the map together (picking a route or a bus, opening a tab) */
  function ensureHalf() { if (on() && state !== "half") set("half"); }

  let drag = null;
  grab.addEventListener("pointerdown", (e) => {
    if (!on()) return;
    drag = { y0: e.clientY, h0: aside.offsetHeight, y: e.clientY, t: e.timeStamp, v: 0, moved: false, s0: state };
    try { grab.setPointerCapture(e.pointerId); } catch (err) { /* a synthetic pointer */ }
    aside.style.transition = "none";
  });
  grab.addEventListener("pointermove", (e) => {
    if (!drag) return;
    const dy = drag.y0 - e.clientY;
    if (Math.abs(dy) > 5) drag.moved = true;
    if (!drag.moved) return;
    const s = sizes();
    aside.style.height = Math.min(s.full, Math.max(s.peek, drag.h0 + dy)) + "px";
    const dt = Math.max(1, e.timeStamp - drag.t);
    drag.v = (drag.y - e.clientY) / dt;     // px per ms, upwards is positive
    drag.y = e.clientY; drag.t = e.timeStamp;
  });
  grab.addEventListener("pointerup", () => {
    if (!drag) return;
    const d = drag; drag = null;
    if (!d.moved) { set(state === "peek" ? "half" : state === "half" ? "full" : "half"); return; }   // a tap
    const s = sizes(), cur = aside.offsetHeight, order = ["peek", "half", "full"];
    let pick = order.reduce((best, k) => (Math.abs(s[k] - cur) < Math.abs(s[best] - cur) ? k : best), "half");
    if (Math.abs(d.v) > 0.6) {            // a quick flick goes one step further in its direction
      const bigger = order.find((k) => s[k] > cur + 8), smaller = [...order].reverse().find((k) => s[k] < cur - 8);
      pick = d.v > 0 ? bigger || "full" : smaller || "peek";
    }
    // even a slow drag of a finger's width or more leaves the state it started from, one step in its direction
    const moved = cur - d.h0;
    if (pick === d.s0 && Math.abs(moved) > 48) {
      const i = order.indexOf(d.s0) + (moved > 0 ? 1 : -1);
      pick = order[Math.min(order.length - 1, Math.max(0, i))];
    }
    set(pick);
  });
  grab.addEventListener("pointercancel", () => { if (drag) { drag = null; set(state); } });
  grab.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); set(state === "peek" ? "half" : state === "half" ? "full" : "half"); } });

  // typing in a search box: give it the whole panel, so the list under it is not hidden behind the keyboard
  aside.addEventListener("focusin", (e) => { if (on() && e.target.matches && e.target.matches("input[type=text], input[type=search]") && state !== "full") set("full"); });

  // tapping the tab that is already open folds the panel down to see the map, or back up
  // (only a real tap: the page itself also calls .click() on the Buses tab when it opens a route, and that must not move the sheet)
  $$(".tabs button").forEach((b) => b.addEventListener("click", (e) => { if (e.isTrusted && on() && b.classList.contains("active")) set(state === "half" ? "peek" : "half"); }));

  const legbtn = $("#legbtn");
  if (legbtn) legbtn.addEventListener("click", () => main.classList.toggle("lg-open"));

  const relayout = () => set(state, false);
  window.addEventListener("resize", relayout);
  window.addEventListener("orientationchange", () => setTimeout(relayout, 250));
  window.addEventListener("amts-layout", relayout);
  set("half", false);

  return {
    covered: () => (on() ? target : 0),     // how many pixels at the bottom of the map the sheet hides
    ensureHalf, set, on,
    state: () => state,
    summary(text) { const el = $("#gsum"); if (el) el.textContent = text; },
  };
})();
