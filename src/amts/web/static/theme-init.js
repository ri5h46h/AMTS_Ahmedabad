/* runs before anything is painted: the saved choice (system / light / dark) becomes data-theme on <html> */
(function () {
  var pref = "system";
  try { pref = localStorage.getItem("amts-theme") || "system"; } catch (e) {}
  var dark = pref === "dark" || (pref === "system" && window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
  document.documentElement.setAttribute("data-pref", pref);
})();
