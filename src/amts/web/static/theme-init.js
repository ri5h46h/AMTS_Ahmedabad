/* runs before anything is painted:
   1. the saved colour choice (system / light / dark) becomes data-theme on <html>
   2. the layout: on a phone-sized screen <html> gets the class "phone" (the CSS and phone.js do the rest).
      The choice "auto" follows the screen; "phone" and "desktop" are set in the menu (phone layout) and remembered. */
(function () {
  var root = document.documentElement;
  var pref = "system";
  try { pref = localStorage.getItem("amts-theme") || "system"; } catch (e) {}
  var dark = pref === "dark" || (pref === "system" && window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches);
  root.setAttribute("data-theme", dark ? "dark" : "light");
  root.setAttribute("data-pref", pref);

  // the role of the person who signed in (account.js sets it for real; this only avoids a flash of admin-only buttons)
  var role = "";
  try { role = localStorage.getItem("amts-role") || ""; } catch (e) {}
  if (role === "viewer" || role === "admin") root.setAttribute("data-role", role);

  var layout = "auto";
  try { layout = localStorage.getItem("amts-layout") || "auto"; } catch (e) {}
  if (layout !== "phone" && layout !== "desktop") layout = "auto";
  root.setAttribute("data-layout", layout);

  // a small screen, or a phone turned sideways (short and touch)
  var small = window.matchMedia ? matchMedia("(max-width: 820px), (max-height: 520px) and (pointer: coarse)") : null;
  function decide() {
    var phone = layout === "phone" || (layout === "auto" && !!small && small.matches);
    root.classList.toggle("phone", phone);
    return phone;
  }
  decide();
  // "desktop" on a narrow screen: ask the browser for a wide page (it can be pinched), the way a phone shows any desktop site
  if (layout === "desktop" && window.screen && Math.min(screen.width, screen.height) < 820) {
    var vp = document.querySelector('meta[name="viewport"]');
    if (vp) vp.setAttribute("content", "width=1100");
  }
  if (small && small.addEventListener) {
    small.addEventListener("change", function () {
      decide();
      window.dispatchEvent(new Event("amts-layout"));
    });
  }
})();
