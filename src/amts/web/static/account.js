/* The account button and dialog (both pages): who you are, change your password, sign out.
   Where there is no login (your own computer, no account made yet) it does nothing. Needs common.js. */
"use strict";
(async function account() {
  const root = document.documentElement;
  let me;
  try {
    const res = await fetch("/api/auth/me", { cache: "no-store" });
    me = await res.json();
  } catch (e) { return; }
  const role = me.role || "";
  if (role) root.setAttribute("data-role", role);
  try { localStorage.setItem("amts-role", me.required ? role : ""); } catch (e) { /* private mode */ }
  if (!me.required || !me.authenticated || !me.name) return;

  const panel = document.querySelector("header .hright");
  if (!panel) return;

  const cur = h("input", { type: "password", id: "pw-cur", name: "current", autocomplete: "current-password", maxlength: "400" });
  const nw = h("input", { type: "password", id: "pw-new", name: "new", autocomplete: "new-password", maxlength: "400", minlength: "12" });
  const again = h("input", { type: "password", id: "pw-again", name: "again", autocomplete: "new-password", maxlength: "400", minlength: "12" });
  const note = h("div", { class: "loginmsg", role: "status", hidden: true });
  const say = (text, good) => { note.textContent = text; note.hidden = !text; note.classList.toggle("good", !!good); };
  const save = h("button", { class: "btn primary", type: "submit" }, "Change password");

  const form = h("form", { class: "acctform", autocomplete: "on" },
    h("input", { type: "text", name: "username", value: me.name, autocomplete: "username", hidden: true, readonly: true, "aria-hidden": "true", tabindex: "-1" }),
    h("div", { class: "sec" }, "Change my password"),
    h("label", { class: "f", for: "pw-cur" }, "Current password"), cur,
    h("label", { class: "f", for: "pw-new" }, "New password (at least 12 characters)"), nw,
    h("label", { class: "f", for: "pw-again" }, "New password again"), again,
    note,
    h("p", { class: "hint" }, "Changing it signs you out on your other devices."),
    h("div", { class: "row" }, save));
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    say("");
    if (nw.value.length < 12) { say("The new password needs at least 12 characters."); return; }
    if (nw.value !== again.value) { say("The two new passwords are not the same."); return; }
    save.disabled = true;
    try {
      await api("/api/auth/password", { method: "POST", body: { current: cur.value, new: nw.value } });
      cur.value = nw.value = again.value = "";
      say("Password changed.", true);
    } catch (err) { say(err.message); }
    finally { save.disabled = false; }
  });

  async function signOut() {
    try { await fetch("/api/auth/logout", { method: "POST" }); } catch (e) { /* the server is gone: the cookie stays, nothing to do */ }
    try { localStorage.setItem("amts-role", ""); } catch (e) { /* private mode */ }
    location.href = "/login";
  }

  const dlg = h("dialog", { id: "acctdlg", "aria-label": "My account" },
    h("div", { class: "acctbox" },
      h("div", { class: "acctvery" },
        h("div", {}, h("div", { class: "acctname" }, me.name), h("span", { class: `chip ${role === "admin" ? "ok" : ""}` }, role === "admin" ? "admin" : "viewer")),
        h("button", { class: "btn sm", type: "button", "aria-label": "Close", onclick: () => dlg.close() }, "Close")),
      role === "admin"
        ? h("p", { class: "hint" }, "Admins can use the collector, the API check and the downloads, and are never limited.")
        : h("p", { class: "hint" }, "A viewer account: the map, routes, buses, stops, fleet and history. If the page says it is busy, wait a few seconds."),
      form,
      h("div", { class: "row", style: { marginTop: "14px" } }, h("button", { class: "btn", type: "button", onclick: signOut }, "Sign out"))));
  dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });   // a tap on the dark edge closes it
  dlg.addEventListener("close", () => { say(""); cur.value = nw.value = again.value = ""; });
  document.body.appendChild(dlg);

  const btn = h("button", { class: "navlink acct", type: "button", "data-tip": "My account: change password, sign out", onclick: () => {
    root.classList.remove("menu-open");
    dlg.showModal();
  } }, h("i", { class: "acctico", html: '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><circle cx="8" cy="5.5" r="2.7"/><path d="M2.6 14c.6-2.8 2.7-4.2 5.4-4.2s4.8 1.4 5.4 4.2"/></svg>' }), me.name, h("span", { class: "rolechip" }, role === "admin" ? "admin" : ""));
  panel.appendChild(btn);
})();
