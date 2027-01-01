"""The terminal commands for accounts and limits.

    uv run amts user add NAME [--role admin|viewer]   make an account (asks for the password twice; default role: viewer)
    uv run amts user list                             every account, its role, state, last sign-in, open sessions
    uv run amts user passwd NAME                      set a new password (signs that account out everywhere)
    uv run amts user role NAME admin|viewer           change the role
    uv run amts user disable NAME / enable NAME       switch an account off / on (disabling signs it out)
    uv run amts user signout NAME                     end every session of that account
    uv run amts user remove NAME                      delete the account
    uv run amts user unlock [NAME]                    clear the login lock (after too many wrong passwords)
    uv run amts limits                                every request limit: value, meaning, where it comes from

Passwords are typed at the prompt (not shown, never given on the command line, so they stay out of the shell history).
These commands work while the dashboard runs: it looks at data/users.db on every request.
"""

from __future__ import annotations

import getpass
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from amts.api import IST
from amts.masters import default_data_dir
from amts.web.auth import MIN_PASSWORD, ROLES, AuthError, AuthStore
from amts.web.limits import LOGIN_KEYS, load_limits
from amts.web.limits import describe as describe_limits

USAGE = __doc__.split("\n\n", 1)[1].split("\n\nPasswords")[0]


def _when(ts: float | None) -> str:
    return "never" if not ts else datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d %H:%M")


def run_user(
    rest: list[str],
    role: str | None = None,
    *,
    root: Path | None = None,
    ask: Callable[[str], str] = getpass.getpass,
    confirm: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
) -> int:
    root = root or default_data_dir()
    try:
        limits, _ = load_limits(root)
    except ValueError as exc:
        out(f"limits.json problem: {exc}")
        return 1
    store = AuthStore(root, limits=limits)
    action = rest[0] if rest else ""
    name = rest[1] if len(rest) > 1 else ""
    if action not in ("add", "list", "passwd", "role", "disable", "enable", "signout", "remove", "unlock"):
        out("Accounts of the dashboard:\n\n" + USAGE)
        return 0 if not action else 2
    if action not in ("list", "unlock") and not name:
        out(f"`amts user {action}` needs a name, for example:  uv run amts user {action} rishabh")
        return 2
    try:
        if action == "list":
            users = store.list_users()
            if not users:
                out("No accounts yet, so the dashboard has no login (fine on your own computer).")
                out("Make the first one (an admin):  uv run amts user add YOURNAME --role admin")
                return 0
            out(f"{'name':<20}{'role':<8}{'state':<10}{'last sign-in':<18}{'open sessions':>13}")
            for u in users:
                out(
                    f"{u['name']:<20}{u['role']:<8}{'disabled' if u['disabled'] else 'active':<10}"
                    f"{_when(u['last_login']):<18}{u['sessions']:>13}"
                )
            return 0
        if action == "unlock":
            n = store.unlock(name or None)
            out(f"Cleared {n} lock record{'s' if n != 1 else ''}" + (f" for '{name}'." if name else " (everybody)."))
            return 0
        if action == "add":
            role = role or "viewer"
            if role not in ROLES:
                out("--role must be admin or viewer.")
                return 2
            if store.get(name) is not None:
                raise AuthError(f"There is already an account named '{name}'.")
            first = not store.list_users()
            pw1 = ask(f"Password for {name} (at least {MIN_PASSWORD} characters, not shown): ")
            if pw1 != ask("Type it again: "):
                raise AuthError("The two passwords are not the same. Nothing was saved.")
            store.add_user(name, pw1, role)
            out(f"Made the {role} account '{name}'.")
            if first:
                out("This is the first account, so the dashboard asks for a sign-in from now on (no restart needed).")
                if role != "admin":
                    out("Warning: no admin exists yet. Make one too:  uv run amts user add NAME --role admin")
            return 0
        if action == "passwd":
            pw1 = ask(f"New password for {name}: ")
            if pw1 != ask("Type it again: "):
                raise AuthError("The two passwords are not the same. Nothing was changed.")
            store.set_password(name, pw1)
            out(f"New password set for '{name}'. That account was signed out everywhere.")
            return 0
        if action == "role":
            new = rest[2] if len(rest) > 2 else (role or "")
            if new not in ROLES:
                out("Say which role:  uv run amts user role NAME admin   (or viewer)")
                return 2
            store.set_role(name, new)
            out(f"'{name}' is now {new}.")
            return 0
        if action == "disable":
            store.set_disabled(name, True)
            out(f"'{name}' is disabled and signed out.")
            return 0
        if action == "enable":
            store.set_disabled(name, False)
            out(f"'{name}' is enabled again.")
            return 0
        if action == "signout":
            n = store.revoke_by_name(name)
            out(f"Ended {n} session{'s' if n != 1 else ''} of '{name}'.")
            return 0
        if action == "remove":
            if confirm(f"This deletes the account '{name}'. Type the name again to confirm: ").strip() != name:
                out("Not the same name. Nothing was deleted.")
                return 1
            store.remove(name)
            out(f"Deleted '{name}'.")
            return 0
    except AuthError as exc:
        out(str(exc))
        return 1
    return 0


def run_limits(*, root: Path | None = None, out: Callable[[str], None] = print) -> int:
    root = root or default_data_dir()
    try:
        limits, source = load_limits(root)
    except ValueError as exc:
        out(f"limits.json problem: {exc}")
        return 1
    rows = describe_limits(limits, source)
    out("Limits of the dashboard\n")
    out(
        "Who they apply to:  viewer accounts only.  NOT to admin accounts, NOT to the collector, NOT when there is no login."
    )
    out(
        "(The 2-second gap between requests to AMC belongs to the AMC client, holds for everybody, and is not in this list.)\n"
    )
    out("REQUEST LIMITS" + ("" if limits.enabled else "   ** all switched OFF **"))
    for r in rows:
        if r["name"] in LOGIN_KEYS:
            continue
        _row(r, out)
    out("\nLOGIN LOCK (applies to everybody who signs in, admins too; `enabled` does not switch it off)")
    for r in rows:
        if r["name"] in LOGIN_KEYS:
            _row(r, out)
    out(
        f"\nChange:   edit {root / 'limits.json'}  (only the numbers you want; 0 = that limit off; restart the dashboard)"
    )
    out('Example:  {"amc_per_min": 60, "board_per_min": 0}     All request limits off:  {"enabled": false}')
    out("Or without a file:  AMTS_LIMITS=off uv run amts web")
    return 0


def _row(r: dict, out: Callable[[str], None]) -> None:
    value = (
        "on" if r["value"] is True else "off" if r["value"] is False else ("OFF (0)" if r["off"] else f"{r['value']:g}")
    )
    unit = f" {r['unit']}" if r["unit"] and not r["off"] else ""
    note = "" if r["from"] == "built in" else f"   [from {r['from']}]"
    out(f"  {r['name']:<20}{value}{unit}{note}")
    out(f"      {r['what']}")
