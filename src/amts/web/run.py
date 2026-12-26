"""`uv run amts web`: start the dashboard with uvicorn."""

from __future__ import annotations

import os
from typing import Any

NEEDS = "The web dashboard needs two more packages. Add them once with:  uv add fastapi uvicorn"


def run_web(args: Any) -> int:
    try:
        import fastapi  # noqa: F401
        import uvicorn
    except ImportError:
        print(NEEDS)
        return 1
    os.environ["AMTS_WEB_NO_REFRESH"] = "1" if args.no_refresh else ""
    host, port = args.host, args.port
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    print(f"AMTS dashboard   http://{shown}:{port}/")
    print(f"Collector page   http://{shown}:{port}/collector   (the switch is OFF until you turn it on)")
    print(f"API documents    http://{shown}:{port}/docs")
    print("Stop with Ctrl+C.")
    uvicorn.run("amts.web.app:app", host=host, port=port, reload=args.reload, log_level="warning")
    return 0
