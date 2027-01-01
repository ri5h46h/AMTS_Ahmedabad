/* The sign-in page. Loads nothing else (no common.js): only this file, the theme and the theme script are open to
   people who are not signed in. */
"use strict";
(function () {
  const $ = (s) => document.querySelector(s);
  const form = $("#loginform"), msg = $("#lmsg"), go = $("#lgo");

  /* where to go after signing in: only a path on this server */
  function nextUrl() {
    const n = new URLSearchParams(location.search).get("next") || "/";
    return /^\/(?!\/)[^\\:]*$/.test(n.split("?")[0]) ? n : "/";
  }
  function say(text) { msg.textContent = text; msg.hidden = !text; }
  function saveRole(role) { try { localStorage.setItem("amts-role", role || ""); } catch (e) { /* private mode */ } }

  fetch("/api/auth/me", { cache: "no-store" }).then((r) => r.json()).then((me) => {
    if (!me.required || me.authenticated) { location.replace(nextUrl()); return; }
    $("#lnone").hidden = !me.no_accounts;
  }).catch(() => say("The dashboard server does not answer. Is it still running?"));

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    say("");
    go.disabled = true;
    try {
      const res = await fetch("/api/auth/login", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: $("#lname").value.trim(), password: $("#lpass").value }),
      });
      let data = {};
      try { data = await res.json(); } catch (err) { /* not JSON */ }
      if (res.ok) { saveRole(data.role); location.replace(nextUrl()); return; }
      $("#lpass").value = "";
      $("#lpass").focus();
      say(data.detail || `Could not sign in (HTTP ${res.status}).`);
    } catch (err) {
      say("The dashboard server does not answer. Is it still running?");
    } finally {
      go.disabled = false;
    }
  });
})();
