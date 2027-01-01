"""`uv run amts web`: start the dashboard with uvicorn."""

from __future__ import annotations

import os
from typing import Any

NEEDS = "The web dashboard needs more packages. Install them with:  uv sync"
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def run_web(args: Any) -> int:
    try:
        import fastapi  # noqa: F401
        import uvicorn
    except ImportError:
        print(NEEDS)
        return 1
    from amts.masters import default_data_dir
    from amts.web.auth import AuthStore
    from amts.web.limits import load_limits

    os.environ["AMTS_WEB_NO_REFRESH"] = "1" if args.no_refresh else ""
    host, port = args.host, args.port
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    root = default_data_dir()
    try:
        limits, _ = load_limits(root)  # a mistake in data/limits.json is reported now, not at the first request
    except ValueError as exc:
        print(f"data/limits.json problem: {exc}")
        return 1
    accounts = AuthStore(root).has_users()
    public = host not in LOOPBACK
    if args.require_login or public:
        os.environ["AMTS_REQUIRE_LOGIN"] = "1"  # read by the app when uvicorn imports it
    forced = args.require_login or public
    print(f"AMTS dashboard   http://{shown}:{port}/")
    print(f"Collector page   http://{shown}:{port}/collector   (the switch is OFF until you turn it on)")
    print(f"API documents    http://{shown}:{port}/docs")
    if accounts or forced:
        why = (
            "accounts exist"
            if accounts
            else ("--require-login" if args.require_login else "it listens on a public address")
        )
        print(
            f"Login            REQUIRED ({why})"
            + ("" if accounts else "   no account yet: `uv run amts user add NAME --role admin`")
        )
        print(
            f"Request limits   {'on, for viewer accounts only (admins and the collector are never limited)' if limits.enabled else 'OFF'}   (uv run amts limits)"
        )
    else:
        print(
            "Login            off: no account exists. Fine on your own computer; before other people can reach it, run"
        )
        print("                 uv run amts user add YOURNAME --role admin")
    print("Stop with Ctrl+C.")
    uvicorn.run("amts.web.app:app", host=host, port=port, reload=args.reload, log_level="warning")
    return 0
